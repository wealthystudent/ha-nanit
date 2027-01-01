"""Tests for local streaming: mode routing, failure handling, repairs, setup."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Camera imports pull in turbojpeg; stub it like test_entities.py does.
_ = sys.modules.setdefault("turbojpeg", MagicMock(TurboJPEG=MagicMock()))

from homeassistant.components.camera import Camera, StreamType
from homeassistant.components.stream import Stream
from homeassistant.components.stream.worker import StreamWorkerError
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from aionanit.camera import STREAM_LIMIT_STATUS
from aionanit.exceptions import (
    NanitCameraUnavailable,
    NanitRequestTimeout,
    NanitTransportError,
)
from aionanit.local_stream import StreamChannel
from aionanit.models import ConnectionState
from custom_components.nanit import camera as camera_module
from custom_components.nanit import const as const_module
from custom_components.nanit import local_stream as ls
from custom_components.nanit.camera import NanitCameraEntity
from custom_components.nanit.const import (
    CONF_LOCAL_STREAM,
    CONF_LOCAL_STREAM_HOST,
    CONF_LOCAL_STREAM_PORT,
    DOMAIN,
)
from custom_components.nanit.log_redaction import redact_stream_token
from custom_components.nanit.repairs import LocalStreamRepairFlow, async_create_fix_flow

from .conftest import MOCK_EMAIL, mock_entry_data_v2
from .test_entities import _camera_state, _push_coordinator

FLV_URL = "http://127.0.0.1:40000/nanit/cam_1.flv?k=secret"
HOST = "192.168.1.10"


class _FakeServer:
    """Stands in for LocalStreamServer without binding anything."""

    def __init__(self) -> None:
        self.rtmp_port = 1935
        self.tls = True
        self.connection_attempts = 0
        self.rejected_connections = 0
        self.protocol_failures = 0
        self.attempts_by_peer: dict[str, int] = {}
        self.failures_by_peer: dict[str, int] = {}
        self.channels: dict[str, StreamChannel] = {}

    def register(self, camera_uid: str, key: str) -> StreamChannel:
        channel = StreamChannel(camera_uid, key)
        self.channels[camera_uid] = channel
        return channel

    def unregister(self, camera_uid: str) -> None:
        self.channels.pop(camera_uid, None)

    def channel(self, camera_uid: str) -> StreamChannel | None:
        return None

    def flv_url(self, camera_uid: str) -> str:
        return FLV_URL

    def publish_url(self, host: str, camera_uid: str) -> str:
        return f"rtmps://{host}:{self.rtmp_port}/nanit/{self.channels[camera_uid].stream_key}"


def _entry(hass: HomeAssistant, options: dict[str, Any] | None = None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=mock_entry_data_v2(),
        options=options or {},
        version=2,
        unique_id=MOCK_EMAIL,
    )
    entry.add_to_hass(hass)
    return entry


@pytest.fixture
def source_ip() -> Any:
    with (
        patch(
            "custom_components.nanit.local_stream.async_get_source_ip",
            AsyncMock(return_value=HOST),
        ) as mock,
        patch("custom_components.nanit.local_stream.async_get_routed_ip", return_value=HOST),
    ):
        yield mock


def _local_entry(hass: HomeAssistant, entry: MockConfigEntry) -> ls.LocalStreamEntry:
    return ls.LocalStreamEntry(hass, entry, _FakeServer())


_ENTITIES: list[NanitCameraEntity] = []


@pytest.fixture(autouse=True)
def _cancel_pause_timers(monkeypatch: pytest.MonkeyPatch) -> Any:
    owners: list[ls.LocalStreamEntry] = []
    original = ls.LocalStreamEntry.schedule_pause_end

    def tracking(self: ls.LocalStreamEntry) -> None:
        owners.append(self)
        original(self)

    monkeypatch.setattr(ls.LocalStreamEntry, "schedule_pause_end", tracking)
    yield
    for owner in owners:
        owner.cancel_timers()


@pytest.fixture(autouse=True)
def _cancel_entity_timers() -> Any:
    yield
    while _ENTITIES:
        entity = _ENTITIES.pop()
        entity._cancel_stream_timers()
        entity._cancel_local_idle_stop()
        if entity._cancel_local_cooldown_timer is not None:
            entity._cancel_local_cooldown_timer()
            entity._cancel_local_cooldown_timer = None


def _entity(hass: HomeAssistant, local: ls.LocalStreamCamera, *, on: bool = True) -> tuple:
    coordinator = _push_coordinator(_camera_state(sleep_mode=not on))
    camera = MagicMock(uid="cam_1", connected=True)
    camera.async_get_stream_rtmps_url = AsyncMock(return_value="rtmps://cloud/url")
    camera.async_start_streaming = AsyncMock()
    camera.async_stop_streaming = AsyncMock()
    entity = NanitCameraEntity(coordinator, camera, local=local)
    entity.hass = hass
    _ENTITIES.append(entity)
    return entity, camera


# ----------------------------------------------------------------------
# Mode routing
# ----------------------------------------------------------------------


async def test_stream_source_is_the_flv_url_with_no_side_effects(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    local.channel.accepting = False

    assert await entity.stream_source() == FLV_URL
    camera.async_start_streaming.assert_not_awaited()
    camera.async_get_stream_rtmps_url.assert_not_awaited()
    assert local.channel.accepting is True
    assert entity._cancel_stream_expiry_timer is None


async def test_stream_source_is_none_when_camera_asleep(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local, on=False)
    assert await entity.stream_source() is None


async def test_stream_source_uses_cloud_during_cooldown(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    local.start_cooldown("test")
    entity, camera = _entity(hass, local)

    assert await entity.stream_source() == "rtmps://cloud/url"
    camera.async_start_streaming.assert_awaited_once()


async def test_stream_source_uses_cloud_while_paused(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    owner.paused_at = time.time()
    entity, _camera = _entity(hass, owner.camera("cam_1"))
    assert await entity.stream_source() == "rtmps://cloud/url"


async def test_pause_expires_after_a_day(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    owner.paused_at = time.time() - ls.PAUSE_RETRY_AFTER - 1
    assert not owner.paused
    assert owner.camera("cam_1").active


async def test_stream_keys_persist_in_entry_data(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    first = _local_entry(hass, entry).camera("cam_1").channel.stream_key
    second = _local_entry(hass, entry).camera("cam_1").channel.stream_key
    assert first == second
    assert entry.data[ls.ENTRY_DATA_KEY]["keys"] == {"cam_1": first}
    assert CONF_LOCAL_STREAM not in entry.options


# ----------------------------------------------------------------------
# Starting the camera
# ----------------------------------------------------------------------


async def test_local_start_success_clears_strikes(hass: HomeAssistant, source_ip: Any) -> None:
    owner = _local_entry(hass, _entry(hass))
    owner.strikes = 1
    local = owner.camera("cam_1")
    entity, camera = _entity(hass, local)

    async def publishes(_timeout: float) -> bool:
        local.channel.publish_started(1, "192.168.1.107", lambda: None)
        return True

    waits: list[float] = []

    async def publishes_and_records(timeout: float) -> bool:
        waits.append(timeout)
        return await publishes(timeout)

    local.channel.wait_for_publish = publishes_and_records

    assert await entity._async_local_start() is True
    assert waits == [ls.PUBLISH_WAIT]
    url = camera.async_start_streaming.await_args.kwargs["rtmps_url"]
    assert url.startswith(f"rtmps://{HOST}:1935/nanit/")
    assert camera.async_start_streaming.await_args.kwargs["reconnect_on_failure"] is False
    assert owner.strikes == 0


async def test_stream_limit_is_never_a_strike(hass: HomeAssistant, source_ip: Any) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, camera = _entity(hass, local)
    camera.async_start_streaming = AsyncMock(return_value=STREAM_LIMIT_STATUS)
    waits: list[float] = []

    async def nobody_comes(timeout: float) -> bool:
        waits.append(timeout)
        return False

    local.channel.wait_for_publish = nobody_comes
    cooldowns = []
    for _ in range(ls.STRIKES_TO_PAUSE + 1):
        local.end_cooldown()
        assert await entity._async_local_start() is False
        cooldowns.append(local.cooldown_until - time.monotonic())
    assert waits == [ls.BUSY_PUBLISH_WAIT] * (ls.STRIKES_TO_PAUSE + 1)
    assert owner.strikes == 0
    assert not owner.paused
    assert not local.channel.accepting
    assert local.last_fallback == "the camera is already streaming to as many apps as it allows"
    # Never a strike, but the backoff grows so a slot held for hours (our own
    # cloud push, other apps overnight) doesn't stall a viewer every cooldown.
    assert local.misses == ls.STRIKES_TO_PAUSE + 1
    assert cooldowns[0] <= ls.COOLDOWN < cooldowns[1] < cooldowns[2]


async def test_stream_limit_still_takes_a_push_that_arrives(
    hass: HomeAssistant, source_ip: Any
) -> None:
    # After an HA restart the camera is still pushing to the persisted URL,
    # so it answers the new request with the limit and then reconnects.
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, camera = _entity(hass, local)
    camera.async_start_streaming = AsyncMock(return_value=STREAM_LIMIT_STATUS)

    async def reconnects(_timeout: float) -> bool:
        local.channel.publish_started(1, "192.168.1.107", lambda: None)
        return True

    local.channel.wait_for_publish = reconnects
    assert await entity._async_local_start() is True
    assert owner.strikes == 0


async def test_other_declined_status_falls_back_without_waiting(
    hass: HomeAssistant, source_ip: Any
) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, camera = _entity(hass, local)
    camera.async_start_streaming = AsyncMock(return_value=500)
    local.channel.wait_for_publish = AsyncMock(return_value=True)
    assert await entity._async_local_start() is False
    local.channel.wait_for_publish.assert_not_awaited()
    assert owner.strikes == 0
    assert local.misses == 1
    assert local.last_fallback == "camera declined the local stream request (500)"


async def test_local_start_not_on_does_nothing(hass: HomeAssistant, source_ip: Any) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local, on=False)
    with patch.object(entity, "_async_release_cloud_push", AsyncMock()) as release:
        assert await entity._async_local_start() is False
    release.assert_not_awaited()
    camera.async_start_streaming.assert_not_awaited()


async def test_failed_command_is_a_cooldown_not_a_strike(
    hass: HomeAssistant, source_ip: Any
) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, camera = _entity(hass, local)
    camera.async_start_streaming = AsyncMock(side_effect=TimeoutError)

    assert await entity._async_local_start() is False
    assert owner.strikes == 0
    assert not local.active
    assert local.channel.accepting is False
    camera.async_start_streaming = AsyncMock()
    assert await entity.stream_source() == "rtmps://cloud/url"


async def test_two_clean_misses_pause_with_a_fixable_issue(
    hass: HomeAssistant, source_ip: Any
) -> None:
    entry = _entry(hass)
    owner = _local_entry(hass, entry)
    local = owner.camera("cam_1")
    entity, _camera = _entity(hass, local)
    local.channel.wait_for_publish = AsyncMock(return_value=False)

    assert await entity._async_local_start() is False
    assert owner.strikes == 1
    assert not owner.paused
    local.end_cooldown()
    assert await entity._async_local_start() is False
    assert owner.paused

    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"{ls.ISSUE_UNREACHABLE}_{entry.entry_id}")
    assert issue is not None
    assert issue.is_fixable
    assert issue.severity is ir.IssueSeverity.WARNING
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["address"] == f"{HOST}:1935"
    state = entry.data[ls.ENTRY_DATA_KEY]
    assert state["strikes"] == 2
    assert state["paused_at"] is not None
    assert entry.options == {}


async def test_connection_without_publish_is_not_a_strike(
    hass: HomeAssistant, source_ip: Any
) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, _camera = _entity(hass, local)
    server = owner.server

    async def wait(_timeout: float) -> bool:
        server.connection_attempts += 1
        server.protocol_failures += 1
        return False

    local.channel.wait_for_publish = wait
    for _ in range(ls.PROTOCOL_FAILURES_TO_PAUSE):
        local.end_cooldown()
        assert await entity._async_local_start() is False
    assert owner.strikes == 0
    assert owner.paused
    assert owner.paused_reason == ls.ISSUE_PROTOCOL


async def test_miss_moves_a_running_hls_stream_to_the_cloud(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    stream = MagicMock()
    stream.outputs.return_value = {"hls": object()}
    entity.stream = stream
    local.channel.wait_for_publish = AsyncMock(return_value=False)

    await entity._async_local_start()
    stream.update_source.assert_called_once_with("rtmps://cloud/url")
    assert entity._cached_stream_source == "rtmps://cloud/url"


async def test_reset_stream_closes_local_subscribers(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    sub = local.channel.subscribe()
    await entity.async_reset_stream()
    assert sub.closed


async def test_camera_asleep_turns_consumers_away(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    entity.async_write_ha_state = MagicMock()
    sub = local.channel.subscribe()
    entity.coordinator.data = _camera_state(sleep_mode=True)
    entity._handle_coordinator_update()
    assert local.channel.accepting is False
    assert sub.closed


async def test_keepalive_resends_the_local_url_while_consumed(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    sub = local.channel.subscribe()  # schedules the keepalive
    assert entity._cancel_stream_keepalive_timer is not None
    entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    url = camera.async_start_streaming.await_args.kwargs["rtmps_url"]
    assert url.startswith(f"rtmps://{HOST}")
    sub.close()
    entity._cancel_stream_timers()


async def test_keepalive_waits_while_reconnecting(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity.coordinator.data = _camera_state(connection_state=ConnectionState.RECONNECTING)
    sub = local.channel.subscribe()
    entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    camera.async_start_streaming.assert_not_awaited()
    sub.close()
    entity._cancel_stream_timers()


# ----------------------------------------------------------------------
# Options
# ----------------------------------------------------------------------


async def test_options_step_saves_local_stream_settings(hass: HomeAssistant) -> None:
    entry = _entry(hass, {"speaker_ips": {"spk": "192.168.1.25"}})
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert "local_stream" in result["menu_options"]
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "local_stream"}
    )
    assert result["step_id"] == "local_stream"
    bad = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_LOCAL_STREAM: True, CONF_LOCAL_STREAM_PORT: 1936, CONF_LOCAL_STREAM_HOST: "nope"},
    )
    assert bad["errors"] == {CONF_LOCAL_STREAM_HOST: "invalid_ip"}
    with patch.object(hass.config_entries, "async_reload"):
        done = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {CONF_LOCAL_STREAM: False, CONF_LOCAL_STREAM_PORT: 1936, CONF_LOCAL_STREAM_HOST: ""},
        )
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {
        "speaker_ips": {"spk": "192.168.1.25"},
        CONF_LOCAL_STREAM: False,
        CONF_LOCAL_STREAM_PORT: 1936,
    }


# ----------------------------------------------------------------------
# Repairs
# ----------------------------------------------------------------------


async def test_repair_retry_clears_the_pause_without_reload(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    owner = _local_entry(hass, entry)
    local = owner.camera("cam_1")
    owner.strikes = 2
    owner.paused_at = time.time()
    local.start_cooldown("x")
    entry.runtime_data = SimpleNamespace(local_stream=owner)

    flow = await async_create_fix_flow(
        hass, f"{ls.ISSUE_UNREACHABLE}_{entry.entry_id}", {"entry_id": entry.entry_id}
    )
    assert isinstance(flow, LocalStreamRepairFlow)
    flow.hass = hass
    flow.issue_id = f"{ls.ISSUE_UNREACHABLE}_{entry.entry_id}"  # set by HA's manager
    menu = await flow.async_step_init()
    assert menu["type"] is FlowResultType.MENU
    with patch.object(hass.config_entries, "async_reload") as reload:
        result = await flow.async_step_retry()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    reload.assert_not_called()
    assert not owner.paused
    assert owner.strikes == 0
    assert local.active


async def test_repair_disable_turns_the_option_off(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    flow = LocalStreamRepairFlow(entry.entry_id)
    flow.hass = hass
    with patch.object(hass.config_entries, "async_reload"):
        await flow.async_step_disable()
    assert entry.options[CONF_LOCAL_STREAM] is False


async def test_unknown_issue_has_no_fix_flow(hass: HomeAssistant) -> None:
    with pytest.raises(ValueError, match="Unknown"):
        await async_create_fix_flow(hass, "something_else", None)


# ----------------------------------------------------------------------
# Real receiver
# ----------------------------------------------------------------------


@pytest.fixture
def _sockets(request: pytest.FixtureRequest) -> None:
    with contextlib.suppress(pytest.FixtureLookupError):
        request.getfixturevalue("socket_enabled")


@pytest.mark.local_stream_receiver
@pytest.mark.usefixtures("_sockets")
async def test_setup_starts_one_shared_receiver(hass: HomeAssistant) -> None:
    first = _entry(hass, {CONF_LOCAL_STREAM_PORT: 0})
    second = MockConfigEntry(domain=DOMAIN, data=mock_entry_data_v2(), version=2, unique_id="b")
    second.add_to_hass(hass)

    local_a = await ls.async_setup_local_stream(hass, first)
    local_b = await ls.async_setup_local_stream(hass, second)
    assert local_a is not None
    assert local_b is not None
    assert local_a.server is local_b.server
    assert local_a.server.tls
    cert_dir = Path(hass.config.path(".storage", "nanit_local_stream"))
    assert (cert_dir / "key.pem").stat().st_mode & 0o777 == 0o600

    await ls.async_unload_local_stream(hass, local_a)
    assert ls.DATA_KEY in hass.data
    await ls.async_unload_local_stream(hass, local_b)
    assert ls.DATA_KEY not in hass.data


@pytest.mark.local_stream_receiver
@pytest.mark.usefixtures("_sockets")
async def test_port_in_use_raises_an_issue_and_falls_back(hass: HomeAssistant) -> None:
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("0.0.0.0", 0))
    blocker.listen()
    port = blocker.getsockname()[1]
    try:
        entry = _entry(hass, {CONF_LOCAL_STREAM_PORT: port, CONF_LOCAL_STREAM_HOST: "192.168.1.10"})
        assert await ls.async_setup_local_stream(hass, entry) is None
        issue = ir.async_get(hass).async_get_issue(
            DOMAIN, f"{ls.ISSUE_PORT_IN_USE}_{entry.entry_id}"
        )
        assert issue is not None
        assert not issue.is_fixable
    finally:
        blocker.close()


async def test_disabled_option_skips_the_receiver(hass: HomeAssistant) -> None:
    entry = _entry(hass, {CONF_LOCAL_STREAM: False})
    assert await ls.async_setup_local_stream(hass, entry) is None


def test_tls_material_is_created_once(tmp_path: Path) -> None:
    ls._load_or_create_tls(tmp_path)
    cert = (tmp_path / "cert.pem").read_bytes()
    ls._load_or_create_tls(tmp_path)
    assert (tmp_path / "cert.pem").read_bytes() == cert
    assert (tmp_path / "key.pem").stat().st_mode & 0o777 == 0o600


# ----------------------------------------------------------------------
# Redaction and diagnostics
# ----------------------------------------------------------------------


def test_redaction_masks_local_secrets() -> None:
    line = (
        "Error opening stream (http://127.0.0.1:41234/nanit/cam_1.flv?k=AbC-123_x) "
        "push rtmps://192.168.1.10:1935/nanit/Key-456_y and "
        "rtmps://media-secured.nanit.com/nanit/baby1.eyJhbGciOi.payload.sig"
    )
    redacted = redact_stream_token(line)
    assert "AbC-123_x" not in redacted
    assert "Key-456_y" not in redacted
    assert "eyJhbGciOi" not in redacted
    assert "/nanit/cam_1.flv?k=***" in redacted
    assert "rtmps://192.168.1.10:1935/nanit/***" in redacted
    assert "media-secured.nanit.com/nanit/baby1.***" in redacted


async def test_diagnostics_redact_keys_and_addresses(hass: HomeAssistant) -> None:
    from homeassistant.components.diagnostics import async_redact_data

    from custom_components.nanit.diagnostics import TO_REDACT

    entry = _entry(hass)
    owner = _local_entry(hass, entry)
    owner.camera("cam_1")
    owner.last_host = HOST
    diag = async_redact_data(owner.diagnostics(), TO_REDACT)
    assert diag["advertised_host"] == "**REDACTED**"
    assert diag["cameras"][0]["mode"] == "local"
    data = async_redact_data(dict(entry.data), TO_REDACT)
    assert data[ls.ENTRY_DATA_KEY] == "**REDACTED**"


# ----------------------------------------------------------------------
# Review fixes: keepalive routing, cloud hold, background fallback, pause
# ----------------------------------------------------------------------


async def test_watched_cloud_stream_moves_back_to_local_in_place(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    stream = MagicMock()
    stream.outputs.return_value = {"hls": object()}
    entity.stream = stream
    local.channel.wait_for_publish = AsyncMock(return_value=False)
    await entity._async_local_start()
    await hass.async_block_till_done()
    stream.update_source.assert_called_once_with("rtmps://cloud/url")
    stream.update_source.reset_mock()
    _publish_on_request(local)

    local.end_cooldown()  # cooldown over while the viewer keeps watching

    # Local is tried first, and the stream moves only once it plays.
    stream.update_source.assert_not_called()
    assert not local.active
    await hass.async_block_till_done()
    stream.update_source.assert_called_once_with(FLV_URL)
    assert entity._cached_stream_source is None
    assert entity._cancel_stream_keepalive_timer is None
    assert entity._cancel_stream_expiry_timer is None
    assert local.channel.accepting is True
    assert local.active


async def test_preloaded_stream_does_not_pin_the_cloud(hass: HomeAssistant) -> None:
    """A stream whose outputs never idle out still goes back to local."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    stream = MagicMock()
    stream.outputs.return_value = {"hls": object()}  # forever, like preload
    entity.stream = stream
    entity._cached_stream_source = "rtmps://cloud/url"
    local.start_cooldown("x")
    local.cooldown_until = 0.0
    _publish_on_request(local)
    entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    assert local.active
    stream.update_source.assert_called_once_with(FLV_URL)
    assert entity._cancel_local_cooldown_timer is None


async def test_cloud_cache_without_a_stream_is_dropped_at_cooldown_end(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    entity._cached_stream_source = "rtmps://cloud/url"
    entity._stream_source_started_at = time.monotonic()
    entity._schedule_stream_expiry_timer()
    local.cooldown_until = 0.0
    sub = local.channel.subscribe()
    entity._handle_local_cooldown_end()
    assert entity._cached_stream_source is None
    assert entity._cancel_stream_expiry_timer is None
    assert not sub.closed  # nothing later expires the old cloud URL onto them
    sub.close()


async def test_pause_end_hands_cameras_back_to_local(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, _camera = _entity(hass, local)
    stream = _watched_stream()
    # The pause timer fires again below, and must find the stream moved.
    stream.update_source.side_effect = lambda url: setattr(stream, "source", url)
    entity.stream = stream
    entity._cached_stream_source = "rtmps://cloud/url"
    owner.paused_at = time.time() - ls.PAUSE_RETRY_AFTER - 1  # already lapsed
    owner.schedule_pause_end()
    assert owner._cancel_pause_timer is not None
    _publish_on_request(local)
    owner._pause_ended()
    await hass.async_block_till_done()
    stream.update_source.assert_called_once_with(FLV_URL)
    owner.cancel_timers()


async def test_still_paused_cooldown_end_stays_on_cloud(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    owner.paused_at = time.time()
    local = owner.camera("cam_1")
    entity, _camera = _entity(hass, local)
    stream = MagicMock()
    stream.outputs.return_value = {"hls": object()}
    entity.stream = stream
    entity._cached_stream_source = "rtmps://cloud/url"
    entity._handle_local_cooldown_end()
    stream.update_source.assert_not_called()
    assert entity._cached_stream_source == "rtmps://cloud/url"
    assert local.channel.accepting is False


async def test_cooldown_end_drops_an_idle_cloud_stream(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    stream = MagicMock()
    stream.outputs.return_value = {}
    stream.stop = AsyncMock()
    entity.stream = stream
    entity._cached_stream_source = "rtmps://cloud/url"
    local.cooldown_until = 0.0
    entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    assert entity.stream is None
    assert local.channel.accepting is True


async def test_fallback_does_not_hold_the_start_open(hass: HomeAssistant, source_ip: Any) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    stream = MagicMock()
    stream.outputs.return_value = {"hls": object()}
    entity.stream = stream
    local.channel.wait_for_publish = AsyncMock(return_value=False)
    release = asyncio.Event()

    async def slow_url() -> str:
        await release.wait()
        return "rtmps://cloud/url"

    camera.async_get_stream_rtmps_url = slow_url
    assert await entity._async_local_start() is False  # returns before the cloud start
    stream.update_source.assert_not_called()
    release.set()
    await hass.async_block_till_done()
    stream.update_source.assert_called_once_with("rtmps://cloud/url")


async def test_scanner_connection_does_not_hide_a_clean_miss(
    hass: HomeAssistant, source_ip: Any
) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    local.channel.publisher_peer = "192.168.1.107"  # learned from an earlier push
    entity, _camera = _entity(hass, local)
    server = owner.server
    server.attempts_by_peer = {}
    server.failures_by_peer = {}

    async def scanner(_timeout: float) -> bool:
        server.connection_attempts += 1
        server.attempts_by_peer["192.168.1.50"] = 1
        return False

    local.channel.wait_for_publish = scanner
    assert await entity._async_local_start() is False
    assert owner.strikes == 1


async def test_no_advertisable_address_is_a_cooldown(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, camera = _entity(hass, local)
    with patch(
        "custom_components.nanit.local_stream.async_get_source_ip",
        AsyncMock(side_effect=OSError("no IPv4")),
    ):
        assert await entity._async_local_start() is False
    camera.async_start_streaming.assert_not_awaited()
    assert owner.strikes == 0
    assert local.last_fallback == "no local address to advertise"


async def test_paused_entry_turns_consumers_away_from_the_start(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    owner.paused_at = time.time()
    local = owner.camera("cam_1")
    _entity(hass, local)
    assert local.channel.accepting is False


async def test_retry_now_refreshes_the_camera(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    _entity(hass, local)
    local.start_cooldown("x")
    local.channel.accepting = False
    owner.async_retry_now()
    assert local.channel.accepting is True


async def test_pause_keeps_the_host_for_the_repair_after_restart(
    hass: HomeAssistant, source_ip: Any
) -> None:
    entry = _entry(hass)
    owner = _local_entry(hass, entry)
    owner.record_strike(HOST)
    owner.record_strike(HOST)
    assert entry.data[ls.ENTRY_DATA_KEY]["host"] == HOST
    restored = _local_entry(hass, entry)
    assert restored.paused
    restored.async_raise_issue(ls.ISSUE_UNREACHABLE, restored.last_host or "")
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"{ls.ISSUE_UNREACHABLE}_{entry.entry_id}")
    assert issue is not None
    assert issue.translation_placeholders is not None
    assert issue.translation_placeholders["address"] == f"{HOST}:1935"


async def test_options_change_clears_the_pause_on_the_next_setup(
    hass: HomeAssistant,
) -> None:
    entry = _entry(hass)
    with patch.object(ls, "_async_acquire_server", AsyncMock(return_value=_FakeServer())):
        first = await ls.async_setup_local_stream(hass, entry)
        assert first is not None
        first.record_strike(HOST)
        first.record_strike(HOST)
        assert first.paused
        # Same options and no unload first, as after a restart: still paused.
        again = await ls.async_setup_local_stream(hass, entry)
        assert again is not None
        assert again.paused
        # Any steering option changes (here the advertised address): retried at once.
        hass.config_entries.async_update_entry(
            entry, options={CONF_LOCAL_STREAM_HOST: "192.168.1.5"}
        )
        changed = await ls.async_setup_local_stream(hass, entry)
    assert changed is not None
    assert not changed.paused
    assert changed.strikes == 0
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, f"{ls.ISSUE_UNREACHABLE}_{entry.entry_id}")
        is None
    )
    for local in (first, again, changed):
        local.cancel_timers()


async def test_prune_forgets_departed_cameras(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    owner = _local_entry(hass, entry)
    owner.camera("cam_1")
    owner.camera("gone")
    owner.prune_keys({"cam_1"})
    assert set(entry.data[ls.ENTRY_DATA_KEY]["keys"]) == {"cam_1"}


# ----------------------------------------------------------------------
# Second adversarial round: lifecycle wiring and the surviving mutations
# ----------------------------------------------------------------------


@pytest.mark.local_stream_receiver
@pytest.mark.usefixtures("_sockets")
async def test_entry_setup_wires_the_receiver_end_to_end(
    hass: HomeAssistant, mock_nanit_client: Any
) -> None:
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    from custom_components.nanit import async_setup_entry
    from custom_components.nanit.camera import async_setup_entry as camera_setup

    entry = _entry(hass, {CONF_LOCAL_STREAM_PORT: 0})
    with patch.object(
        hass.config_entries, "async_forward_entry_setups", AsyncMock(return_value=True)
    ):
        assert await async_setup_entry(hass, entry)
    local = entry.runtime_data.local_stream
    assert local is not None
    assert ls.DATA_KEY in hass.data

    added: list[NanitCameraEntity] = []
    await camera_setup(hass, entry, lambda entities: added.extend(entities))
    assert added
    assert added[0]._local is not None
    assert added[0]._local.channel.start_callback is not None
    _ENTITIES.extend(added)

    hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
    await hass.async_block_till_done()
    assert ls.DATA_KEY not in hass.data
    await entry._async_process_on_unload(hass)  # unload after stop stays harmless
    assert ls.DATA_KEY not in hass.data


@pytest.mark.local_stream_receiver
@pytest.mark.usefixtures("_sockets")
async def test_home_assistant_stop_stops_the_push_before_closing(
    hass: HomeAssistant, mock_nanit_client: Any
) -> None:
    """The stop goes out while the camera socket is still up (#279)."""
    from homeassistant.const import EVENT_HOMEASSISTANT_STOP

    from custom_components.nanit import async_setup_entry
    from custom_components.nanit.camera import async_setup_entry as camera_setup

    entry = _entry(hass, {CONF_LOCAL_STREAM_PORT: 0})
    with patch.object(
        hass.config_entries, "async_forward_entry_setups", AsyncMock(return_value=True)
    ):
        assert await async_setup_entry(hass, entry)
    added: list[NanitCameraEntity] = []
    await camera_setup(hass, entry, lambda entities: added.extend(entities))
    _ENTITIES.extend(added)
    assert len(entry.runtime_data.push_stoppers) == len(added)
    entity = added[0]
    entity.hass = hass
    entity.entity_id = "camera.nursery"
    entity._local_push_url = "rtmps://192.168.1.10:1935/nanit/key"
    order: list[str] = []

    async def stop(**_kwargs: Any) -> int:
        order.append("stop")
        return 200

    mock_nanit_client.async_close.side_effect = lambda: order.append("close")
    with (
        patch.object(entity._camera, "async_stop_streaming", AsyncMock(side_effect=stop)),
        patch.object(type(entity._local.channel), "publishing", new=True),
    ):
        hass.bus.async_fire(EVENT_HOMEASSISTANT_STOP)
        await hass.async_block_till_done()
    assert order == ["stop", "close"]
    await entry._async_process_on_unload(hass)


@pytest.mark.local_stream_receiver
@pytest.mark.usefixtures("_sockets")
async def test_unload_releases_the_receiver(hass: HomeAssistant) -> None:
    entry = _entry(hass, {CONF_LOCAL_STREAM_PORT: 0})
    local = await ls.async_setup_local_stream(hass, entry)
    assert local is not None
    local.camera("cam_1")
    server = local.server
    await ls.async_unload_local_stream(hass, local)
    assert server.channel("cam_1") is None
    assert ls.DATA_KEY not in hass.data


async def test_success_clears_the_issues(hass: HomeAssistant, source_ip: Any) -> None:
    entry = _entry(hass)
    owner = _local_entry(hass, entry)
    owner.record_strike(HOST)
    owner.record_strike(HOST)
    issue_id = f"{ls.ISSUE_UNREACHABLE}_{entry.entry_id}"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
    owner.record_success()
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None


async def test_strike_resets_the_protocol_count(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    owner.record_protocol_failure()
    owner.record_protocol_failure()
    owner.record_strike(HOST)
    owner.record_protocol_failure()
    assert not owner.paused


async def test_setup_re_raises_the_issue_while_paused(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            ls.ENTRY_DATA_KEY: {
                "keys": {},
                "strikes": 2,
                "paused_at": time.time(),
                "paused_reason": ls.ISSUE_UNREACHABLE,
                "host": HOST,
            },
        },
    )
    with patch.object(ls, "_async_acquire_server", AsyncMock(return_value=_FakeServer())):
        local = await ls.async_setup_local_stream(hass, entry)
    assert local is not None
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"{ls.ISSUE_UNREACHABLE}_{entry.entry_id}")
    assert issue is not None


async def test_turning_local_off_clears_its_issues(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    for issue in (ls.ISSUE_PORT_IN_USE, ls.ISSUE_UNREACHABLE, ls.ISSUE_PROTOCOL):
        ir.async_create_issue(
            hass,
            DOMAIN,
            f"{issue}_{entry.entry_id}",
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=issue,
        )
    hass.config_entries.async_update_entry(entry, options={CONF_LOCAL_STREAM: False})
    assert await ls.async_setup_local_stream(hass, entry) is None
    for issue in (ls.ISSUE_PORT_IN_USE, ls.ISSUE_UNREACHABLE, ls.ISSUE_PROTOCOL):
        assert ir.async_get(hass).async_get_issue(DOMAIN, f"{issue}_{entry.entry_id}") is None


async def test_miss_schedules_the_cooldown_end(hass: HomeAssistant, source_ip: Any) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    local.channel.wait_for_publish = AsyncMock(return_value=False)
    await entity._async_local_start()
    assert entity._cancel_local_cooldown_timer is not None


async def test_miss_drops_an_idle_hls_stream_on_the_flv_url(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    stream = MagicMock()
    stream.outputs.return_value = {}
    stream.stop = AsyncMock()
    entity.stream = stream
    local.channel.wait_for_publish = AsyncMock(return_value=False)
    await entity._async_local_start()
    await hass.async_block_till_done()
    assert entity.stream is None


async def test_slow_ack_is_a_cooldown(hass: HomeAssistant, source_ip: Any) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, camera = _entity(hass, local)

    async def never(**_kwargs: Any) -> None:
        await asyncio.sleep(3600)

    camera.async_start_streaming = never
    with (
        patch.object(ls, "ACK_TIMEOUT", 0.05),
        patch("custom_components.nanit.camera.ACK_TIMEOUT", 0.05),
    ):
        assert await entity._async_local_start() is False
    assert owner.strikes == 0
    assert not local.active


async def test_sleep_during_the_wait_is_not_a_strike(hass: HomeAssistant, source_ip: Any) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, _camera = _entity(hass, local)

    async def sleepy(_timeout: float) -> bool:
        entity.coordinator.data = _camera_state(sleep_mode=True)
        return False

    local.channel.wait_for_publish = sleepy
    assert await entity._async_local_start() is False
    assert owner.strikes == 0


async def test_sleep_while_waiting_for_the_address_sends_no_request(
    hass: HomeAssistant, source_ip: Any
) -> None:
    """A start that finds the camera asleep after a wait sends it nothing (#277)."""
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, camera = _entity(hass, local)
    publish_url = local.async_publish_url

    async def address() -> tuple[str, str]:
        entity.coordinator.data = _camera_state(sleep_mode=True)
        return await publish_url()

    with patch.object(local, "async_publish_url", side_effect=address):
        assert await entity._async_local_start() is False
    camera.async_start_streaming.assert_not_awaited()
    assert owner.strikes == 0
    # Nothing failed, so the camera stays on the local route.
    assert local.active


async def test_sleep_while_releasing_the_cloud_push_sends_no_request(
    hass: HomeAssistant, source_ip: Any
) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, camera = _entity(hass, local)

    async def release() -> None:
        entity.coordinator.data = _camera_state(sleep_mode=True)

    with patch.object(entity, "_async_release_cloud_push", side_effect=release):
        assert await entity._async_local_start() is False
    camera.async_start_streaming.assert_not_awaited()
    assert owner.strikes == 0
    # Nothing failed, so the camera stays on the local route.
    assert local.active


async def test_sleep_during_the_settle_delay_sends_no_second_request(
    hass: HomeAssistant, source_ip: Any
) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._push_stopped_at = time.monotonic()

    async def busy(**_kwargs: Any) -> int:
        entity.coordinator.data = _camera_state(sleep_mode=True)
        return STREAM_LIMIT_STATUS

    camera.async_start_streaming = AsyncMock(side_effect=busy)
    with patch("custom_components.nanit.camera._STOP_SETTLE_DELAY", 0):
        assert await entity._async_local_start() is False
    camera.async_start_streaming.assert_awaited_once()
    assert owner.strikes == 0
    # Nothing failed, so the camera stays on the local route.
    assert local.active


async def test_turn_off_cancels_a_local_start_in_flight(
    hass: HomeAssistant, source_ip: Any
) -> None:
    """The start would otherwise resume after the STOPPED and send a request to a sleeping camera."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._attach_local()
    camera.async_set_settings = AsyncMock()
    entered = asyncio.Event()
    publish_url = local.async_publish_url

    async def address() -> tuple[str, str]:
        entered.set()
        await asyncio.sleep(3600)
        return await publish_url()

    with patch.object(local, "async_publish_url", side_effect=address):
        reader = hass.async_create_task(local.channel.ensure_publishing())
        await entered.wait()
        await entity.async_turn_off()
        async with asyncio.timeout(5):
            assert await reader is False
    camera.async_start_streaming.assert_not_awaited()


async def test_turn_off_turns_readers_away_before_its_requests(hass: HomeAssistant) -> None:
    """The camera reports itself asleep only after turn_off's own requests.

    Until then a new reader could start a push, so the receiver turns readers
    away from the start of turn_off.
    """
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    local.channel.accepting = True
    camera.async_set_settings = AsyncMock()
    seen: list[bool] = []

    async def stopping(**_kwargs: Any) -> int:
        seen.append(local.channel.accepting)
        return 200

    camera.async_stop_streaming = AsyncMock(side_effect=stopping)
    await entity.async_turn_off()
    assert seen == [False]


async def test_failed_turn_off_lets_readers_back_in(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    local.channel.accepting = True
    camera.async_set_settings = AsyncMock(side_effect=RuntimeError("offline"))
    with pytest.raises(RuntimeError):
        await entity.async_turn_off()
    assert local.channel.accepting is True
    assert entity._sleep_requested is False


async def test_failed_turn_off_after_shutdown_keeps_readers_away(hass: HomeAssistant) -> None:
    """Once Home Assistant stops, a turn_off that ends doesn't let readers back in (#279)."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    await entity.async_stop_pushes_on_shutdown()
    camera.async_set_settings = AsyncMock(side_effect=RuntimeError("offline"))
    with pytest.raises(RuntimeError):
        await entity.async_turn_off()
    assert local.channel.accepting is False
    assert entity._sleep_requested is False


async def test_failed_turn_off_during_a_cooldown_keeps_readers_away(hass: HomeAssistant) -> None:
    """The camera's own state decides, not a blanket reopen."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    local.start_cooldown("x")
    camera.async_set_settings = AsyncMock(side_effect=RuntimeError("offline"))
    with pytest.raises(RuntimeError):
        await entity.async_turn_off()
    assert local.channel.accepting is False


async def test_reconnecting_reader_during_turn_off_stays_away(
    hass: HomeAssistant, source_ip: Any
) -> None:
    """go2rtc re-reads the source after the stream reset, and state updates still say awake."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    camera.async_set_settings = AsyncMock()
    seen: list[bool] = []

    async def stopping(**_kwargs: Any) -> int:
        await entity.stream_source()
        seen.append(local.channel.accepting)
        entity._update_local_accepting()
        seen.append(local.channel.accepting)
        assert await entity._async_local_start() is False
        return 200

    camera.async_stop_streaming = AsyncMock(side_effect=stopping)
    async with asyncio.timeout(10):
        await entity.async_turn_off()
    assert seen == [False, False]
    camera.async_start_streaming.assert_not_awaited()


async def test_cancelled_turn_off_lets_readers_back_in(hass: HomeAssistant) -> None:
    """An automation restarting or a script timeout cancels turn_off mid way."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    local.channel.accepting = True
    entered = asyncio.Event()

    async def hang(**_kwargs: Any) -> int:
        entered.set()
        await asyncio.sleep(3600)
        return 200

    camera.async_stop_streaming = AsyncMock(side_effect=hang)
    camera.async_set_settings = AsyncMock()
    turn_off = hass.async_create_task(entity.async_turn_off())
    await entered.wait()
    turn_off.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn_off
    assert entity._sleep_requested is False
    assert local.channel.accepting is True


async def test_cloud_request_while_sleep_is_pending_sends_nothing(hass: HomeAssistant) -> None:
    """A snapshot on the cloud route during turn_off, before the camera reports sleep."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    local.start_cooldown("x")
    entity, camera = _entity(hass, local)
    camera.async_start_streaming = AsyncMock(return_value=200)
    sources: list[object] = []

    async def settings(**_kwargs: Any) -> None:
        sources.append(await entity.stream_source())

    camera.async_set_settings = AsyncMock(side_effect=settings)
    async with asyncio.timeout(10):
        await entity.async_turn_off()
    assert sources == [None]
    camera.async_start_streaming.assert_not_awaited()


async def test_overlapping_turn_offs_keep_readers_away_until_both_end(
    hass: HomeAssistant,
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    gate = asyncio.Event()
    waiting = asyncio.Event()
    calls = 0

    async def settings(**_kwargs: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            waiting.set()
            await gate.wait()
            return
        raise RuntimeError("offline")

    camera.async_set_settings = AsyncMock(side_effect=settings)
    camera.async_stop_streaming = AsyncMock(return_value=200)
    first = hass.async_create_task(entity.async_turn_off())
    async with asyncio.timeout(10):
        await waiting.wait()
        # The second waits for the first's power lock (#292), and readers stay
        # away while either is pending.
        second = hass.async_create_task(entity.async_turn_off())
        await asyncio.sleep(0)
        assert entity._sleep_requested is True
        assert local.channel.accepting is False
        gate.set()
        await first
        with pytest.raises(RuntimeError):
            await second
    assert entity._sleep_requested is False


async def test_still_during_a_pending_sleep_is_no_failure(hass: HomeAssistant) -> None:
    """While turn_off waits, a still read isn't counted as a failure and none is started."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    local.start_cooldown("x")
    entity, camera = _entity(hass, local)
    entity._stream_stills = True
    camera.async_start_streaming = AsyncMock(return_value=200)

    async def settings(**_kwargs: Any) -> None:
        with patch.object(entity, "_async_ffmpeg_found", AsyncMock(return_value=True)):
            await entity._async_grab_stream_still()
        entity._maybe_start_stream_still()
        assert entity._stream_still_task is None

    camera.async_set_settings = AsyncMock(side_effect=settings)
    async with asyncio.timeout(10):
        await entity.async_turn_off()
    assert entity._stream_still_failures == 0
    camera.async_start_streaming.assert_not_awaited()


async def test_cloud_start_sends_a_camera_asleep_by_then_nothing(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    local.start_cooldown("x")
    entity, camera = _entity(hass, local)
    camera.async_start_streaming = AsyncMock(return_value=200)

    async def url() -> str:
        entity.coordinator.data = _camera_state(sleep_mode=True)
        return "rtmps://cloud/url"

    camera.async_get_stream_rtmps_url = AsyncMock(side_effect=url)
    async with asyncio.timeout(10):
        await entity.stream_source()
    camera.async_start_streaming.assert_not_awaited()
    assert entity._cloud_push_url is None


async def test_keepalive_sends_a_sleeping_camera_nothing(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    publish_url = local.async_publish_url

    async def address() -> tuple[str, str]:
        entity.coordinator.data = _camera_state(sleep_mode=True)
        return await publish_url()

    with patch.object(local, "async_publish_url", side_effect=address):
        assert await entity._async_local_keepalive() is False
    camera.async_start_streaming.assert_not_awaited()


async def test_retry_sends_a_sleeping_camera_nothing(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)

    async def lost(**_kwargs: Any) -> int:
        entity.coordinator.data = _camera_state(sleep_mode=True)
        raise NanitRequestTimeout("late")

    camera.async_start_streaming = AsyncMock(side_effect=lost)
    with patch("custom_components.nanit.camera._STREAM_RETRY_DELAY", 0):
        assert await entity._async_start_streaming_safe("rtmps://cloud/url") is False
    camera.async_start_streaming.assert_awaited_once()


async def test_removal_clears_callbacks(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    entity.entity_id = "camera.nursery"
    await entity.async_will_remove_from_hass()
    assert local.channel.start_callback is None
    assert local.channel.on_consumers_changed is None
    assert local.on_mode_changed is None


async def test_keepalive_skips_without_local_consumers(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    camera.async_start_streaming.assert_not_awaited()


async def test_invalidate_closes_local_subscribers(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    sub = local.channel.subscribe()
    entity._invalidate_stream("test")
    assert sub.closed


async def test_learned_publisher_peer_targets_the_route(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    cam = owner.camera("cam_1")
    cam.channel.publisher_peer = "10.30.0.9"
    with patch.object(ls, "async_get_routed_ip", return_value="10.30.0.2") as routed:
        assert await owner.async_advertised_host() == "10.30.0.2"
    routed.assert_called_once_with("10.30.0.9")


async def test_shared_camera_stays_on_cloud_for_the_second_account(hass: HomeAssistant) -> None:
    server = _FakeServer()
    server.channel = lambda uid: server.channels.get(uid)
    first = ls.LocalStreamEntry(hass, _entry(hass), server)
    other = MockConfigEntry(domain=DOMAIN, data=mock_entry_data_v2(), version=2, unique_id="b")
    other.add_to_hass(hass)
    second = ls.LocalStreamEntry(hass, other, server)
    assert first.camera("cam_1") is not None
    assert second.camera("cam_1") is None


async def test_diagnostics_redact_the_peer_and_host_option(hass: HomeAssistant) -> None:
    from homeassistant.components.diagnostics import async_redact_data

    from custom_components.nanit.diagnostics import TO_REDACT

    owner = _local_entry(hass, _entry(hass))
    cam = owner.camera("cam_1")
    cam.channel.publisher_peer = "192.168.1.107"
    diag = async_redact_data(owner.diagnostics(), TO_REDACT)
    assert diag["cameras"][0]["publisher_peer"] == "**REDACTED**"
    options = async_redact_data({CONF_LOCAL_STREAM_HOST: HOST}, TO_REDACT)
    assert options[CONF_LOCAL_STREAM_HOST] == "**REDACTED**"


def test_redaction_covers_encoded_and_later_params() -> None:
    encoded = "src=http%3A%2F%2F127.0.0.1%3A4%2Fnanit%2Fcam_1.flv%3Fk%3DSECRET2&x"
    assert "SECRET2" not in redact_stream_token(encoded)
    later = "http://127.0.0.1:4/nanit/cam_1.flv?x=1&k=SECRET3"
    assert "SECRET3" not in redact_stream_token(later)


# ----------------------------------------------------------------------
# Round-2 survivors (integration)
# ----------------------------------------------------------------------


async def test_retry_cancels_the_pending_cooldown_timer(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    local.channel.wait_for_publish = AsyncMock(return_value=False)
    await entity._async_local_start()
    timer = entity._cancel_local_cooldown_timer
    assert timer is not None
    with patch.object(entity, "_cancel_local_cooldown_timer", MagicMock()) as cancel:
        local.end_cooldown()
    cancel.assert_called_once()


async def test_learned_publisher_peer_scopes_the_counts(
    hass: HomeAssistant, source_ip: Any
) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    local.channel.publisher_peer = "192.168.1.107"
    entity, _camera = _entity(hass, local)
    server = owner.server

    async def scanner(_timeout: float) -> bool:
        server.connection_attempts += 1
        server.attempts_by_peer["192.168.1.50"] = 1
        return False

    local.channel.wait_for_publish = scanner
    await entity._async_local_start()
    assert owner.strikes == 1


async def test_unparsable_learned_peer_is_skipped_for_routing(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    owner.camera("cam_1").channel.publisher_peer = "not-an-ip"
    owner.camera("cam_2").channel.publisher_peer = "FD00:0:0::9"
    with patch.object(ls, "async_get_routed_ip", return_value="fd00::2") as routed:
        assert await owner.async_advertised_host() == "fd00::2"
    routed.assert_called_once_with("fd00::9")


async def test_publisher_peer_is_compared_in_canonical_form(
    hass: HomeAssistant, source_ip: Any
) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    local.channel.publisher_peer = "FD00:0:0::7"
    entity, _camera = _entity(hass, local)
    server = owner.server

    async def camera_tried(_timeout: float) -> bool:
        server.attempts_by_peer["fd00::7"] = 1
        server.failures_by_peer["fd00::7"] = 1
        return False

    local.channel.wait_for_publish = camera_tried
    await entity._async_local_start()
    assert owner.strikes == 0
    assert owner.protocol_failures == 1


async def test_removal_cancels_the_start_and_the_fallback(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    entity.entity_id = "camera.nursery"
    fallback = MagicMock()
    fallback.done.return_value = False
    entity._local_fallback_task = fallback
    with patch.object(local.channel, "cancel_start") as cancel_start:
        await entity.async_will_remove_from_hass()
    cancel_start.assert_called_once()
    fallback.cancel.assert_called_once()


async def test_one_hls_move_at_a_time(hass: HomeAssistant, source_ip: Any) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    stream = MagicMock()
    stream.outputs.return_value = {"hls": object()}
    entity.stream = stream
    release = asyncio.Event()

    async def slow_url() -> str:
        await release.wait()
        return "rtmps://cloud/url"

    camera.async_get_stream_rtmps_url = slow_url
    entity._fall_back_to_cloud("a")
    first = entity._local_fallback_task
    entity._fall_back_to_cloud("b")
    assert entity._local_fallback_task is first
    release.set()
    await hass.async_block_till_done()
    stream.update_source.assert_called_once()


async def test_camera_platform_prunes_departed_keys(
    hass: HomeAssistant,
) -> None:
    from custom_components.nanit.camera import async_setup_entry as camera_setup

    entry = _entry(hass)
    owner = _local_entry(hass, entry)
    owner.camera("gone")
    entry.runtime_data = SimpleNamespace(local_stream=owner, cameras={})
    await camera_setup(hass, entry, lambda entities: None)
    assert "gone" not in entry.data[ls.ENTRY_DATA_KEY]["keys"]


async def test_same_entry_re_registers_its_own_camera(hass: HomeAssistant) -> None:
    server = _FakeServer()
    server.channel = lambda uid: server.channels.get(uid)
    owner = ls.LocalStreamEntry(hass, _entry(hass), server)
    assert owner.camera("cam_1") is not None
    assert owner.camera("cam_1") is not None


async def test_docker_variant_only_off_home_assistant_os(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    owner = _local_entry(hass, entry)
    issue_id = f"{ls.ISSUE_UNREACHABLE}_{entry.entry_id}"
    for hassio, expected in ((True, ls.ISSUE_UNREACHABLE), (False, ls.ISSUE_UNREACHABLE_DOCKER)):
        with (
            patch.object(ls, "is_docker_env", return_value=True),
            patch.object(ls, "is_hassio", return_value=hassio),
        ):
            owner.async_raise_issue(ls.ISSUE_UNREACHABLE, "172.30.32.1")
        issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
        assert issue is not None
        assert issue.translation_key == expected


async def test_protocol_pause_is_persisted(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    owner = _local_entry(hass, entry)
    for _ in range(ls.PROTOCOL_FAILURES_TO_PAUSE):
        owner.record_protocol_failure()
    assert entry.data[ls.ENTRY_DATA_KEY]["paused_reason"] == ls.ISSUE_PROTOCOL


def test_redaction_handles_case_and_encoded_ampersand() -> None:
    line = "SRC=HTTP%3A%2F%2F127.0.0.1%3A4%2FNANIT%2Fcam_1.FLV%3Fx%3D1%26K%3DSECRET9"
    assert "SECRET9" not in redact_stream_token(line)
    first = "http://127.0.0.1:4/nanit/cam_1.flv?k=REAL1%26k=OTHER"
    assert "REAL1" not in redact_stream_token(first)


# ----------------------------------------------------------------------
# Round 3
# ----------------------------------------------------------------------


def _watched_stream(source: str = "rtmps://cloud/url") -> MagicMock:
    stream = MagicMock()
    stream.outputs.return_value = {"hls": object()}
    stream.source = source
    stream.stop = AsyncMock()
    return stream


def _publish_on_request(local: ls.LocalStreamCamera) -> None:
    """Make the next local start's wait end with the camera publishing."""

    async def publish(_timeout: float) -> bool:
        local.channel.publish_started(1, "192.168.1.107", lambda: None)
        return True

    local.channel.wait_for_publish = AsyncMock(side_effect=publish)


async def test_pause_timer_that_fires_early_tries_again(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, _camera = _entity(hass, local)
    entity.stream = _watched_stream()
    owner.paused_at = time.time()  # still paused by the wall clock
    owner._pause_ended()
    entity.stream.update_source.assert_not_called()
    assert owner._cancel_pause_timer is not None


async def test_strike_pause_schedules_the_end_and_it_hands_back(
    hass: HomeAssistant,
) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, _camera = _entity(hass, local)
    owner.record_strike(HOST)
    owner.record_strike(HOST)
    assert owner._cancel_pause_timer is not None
    owner.cancel_timers()  # fire it by hand instead
    entity.stream = _watched_stream()
    owner.paused_at = time.time() - ls.PAUSE_RETRY_AFTER - 1
    _publish_on_request(local)
    owner._pause_ended()
    await hass.async_block_till_done()
    entity.stream.update_source.assert_called_once_with(FLV_URL)


async def test_setup_while_paused_schedules_the_end(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            ls.ENTRY_DATA_KEY: {
                "strikes": 2,
                "paused_at": time.time(),
                "paused_reason": ls.ISSUE_UNREACHABLE,
            },
        },
    )
    with patch.object(ls, "_async_acquire_server", AsyncMock(return_value=_FakeServer())):
        local = await ls.async_setup_local_stream(hass, entry)
    assert local is not None
    assert local._cancel_pause_timer is not None


async def test_unload_cancels_the_pause_timer_for_good(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    owner.record_strike(HOST)
    owner.record_strike(HOST)
    with patch.object(ls, "_async_release_server", AsyncMock()):
        await ls.async_unload_local_stream(hass, owner)
    assert owner._cancel_pause_timer is None
    owner.record_strike(HOST)  # a late miss after unload
    assert owner._cancel_pause_timer is None


async def test_retry_cancels_the_pause_timer(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    owner.record_strike(HOST)
    owner.record_strike(HOST)
    owner.async_retry_now()
    assert owner._cancel_pause_timer is None


async def test_cooldown_end_cancels_a_cloud_task_in_flight(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    task = MagicMock()
    task.done.return_value = False
    refresh = MagicMock()
    refresh.done.return_value = False
    entity._local_fallback_task = task
    entity._stream_refresh_task = refresh
    entity._handle_local_cooldown_end()
    task.cancel.assert_called_once()
    refresh.cancel.assert_called_once()


async def test_hls_move_aborts_once_local_took_over(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    stream = _watched_stream(FLV_URL)
    entity.stream = stream
    await entity._async_move_hls_to_cloud()  # local is active
    stream.update_source.assert_not_called()
    assert entity._cached_stream_source is None


async def test_rotation_aborts_once_local_took_over(hass: HomeAssistant, source_ip: Any) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    stream = _watched_stream()
    stream.update_source.side_effect = lambda url: setattr(stream, "source", url)
    entity.stream = stream
    entity._cached_stream_source = "rtmps://cloud/url"
    _publish_on_request(local)
    await entity._async_refresh_stream_source("test")
    await hass.async_block_till_done()
    # Finished as a move to local instead of left half switched.
    assert stream.source == FLV_URL
    assert entity._cached_stream_source is None


async def test_cooldown_end_follows_what_the_stream_plays(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    stream = _watched_stream("rtmps://old-cloud/url")
    entity.stream = stream
    entity._cached_stream_source = None  # a failed renewal dropped it
    _publish_on_request(local)
    entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    stream.update_source.assert_called_once_with(FLV_URL)


async def test_stream_already_local_is_not_restarted(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    stream = _watched_stream(FLV_URL)
    entity.stream = stream
    entity._handle_local_cooldown_end()
    stream.update_source.assert_not_called()
    assert entity.stream is stream


async def test_sleeping_camera_drops_the_stream_at_cooldown_end(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local, on=False)
    stream = _watched_stream()
    entity.stream = stream
    entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    stream.update_source.assert_not_called()
    assert entity.stream is None


async def test_turning_local_off_clears_the_stored_pause(hass: HomeAssistant) -> None:
    entry = _entry(hass, {CONF_LOCAL_STREAM: False})
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, ls.ENTRY_DATA_KEY: {"strikes": 2, "paused_at": time.time()}},
    )
    assert await ls.async_setup_local_stream(hass, entry) is None
    state = entry.data[ls.ENTRY_DATA_KEY]
    assert state["paused_at"] is None
    assert state["strikes"] == 0


async def test_misses_back_off_and_a_publish_resets(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    durations = []
    for _ in range(8):
        local.start_cooldown("x")
        durations.append(local.cooldown_seconds())
    assert durations[:3] == [ls.COOLDOWN, ls.COOLDOWN * 2, ls.COOLDOWN * 4]
    assert durations[-1] == ls.MAX_COOLDOWN
    local.record_publish()
    local.start_cooldown("x")
    assert local.cooldown_seconds() == ls.COOLDOWN


async def test_fallback_timer_uses_the_backoff(hass: HomeAssistant, source_ip: Any) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    local.misses = 3
    with patch.object(entity, "_schedule_local_cooldown_end") as schedule:
        entity._fall_back_to_cloud("x")
    (delay,) = schedule.call_args.args
    assert delay == pytest.approx(ls.COOLDOWN * 8, abs=1)


@pytest.mark.parametrize(
    "options",
    [{CONF_LOCAL_STREAM_PORT: 1940}, {CONF_LOCAL_STREAM_HOST: "192.168.1.20"}],
)
async def test_port_or_host_change_counts_as_an_options_change(
    hass: HomeAssistant, options: dict[str, Any]
) -> None:
    entry = _entry(hass)
    owner = _local_entry(hass, entry)
    owner._persist()
    hass.config_entries.async_update_entry(entry, options=options)
    assert _local_entry(hass, entry).options_changed()


async def test_first_setup_records_the_fingerprint(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    with patch.object(ls, "_async_acquire_server", AsyncMock(return_value=_FakeServer())):
        await ls.async_setup_local_stream(hass, entry)
    assert entry.data[ls.ENTRY_DATA_KEY]["options_fp"]


async def test_clear_pause_resets_everything_and_persists(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    owner = _local_entry(hass, entry)
    owner.record_protocol_failure()
    owner.record_strike(HOST)
    owner.record_strike(HOST)
    owner.clear_pause()
    assert owner.protocol_failures == 0
    assert entry.data[ls.ENTRY_DATA_KEY]["strikes"] == 0
    assert entry.data[ls.ENTRY_DATA_KEY]["paused_at"] is None


async def test_unparsable_publisher_peer_falls_back_to_global_counts(
    hass: HomeAssistant, source_ip: Any
) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    local.channel.publisher_peer = "not-an-ip"
    entity, _camera = _entity(hass, local)
    server = owner.server

    async def someone_connected(_timeout: float) -> bool:
        server.connection_attempts += 1
        return False

    local.channel.wait_for_publish = someone_connected
    await entity._async_local_start()
    assert owner.strikes == 0  # the global count saw a connection


def test_redaction_masks_the_first_secret() -> None:
    line = "http://127.0.0.1:4/nanit/cam_1.flv?a=1&k=REAL&k=X"
    assert "REAL" not in redact_stream_token(line)


# ----------------------------------------------------------------------
# Round 4
# ----------------------------------------------------------------------


async def test_mode_notify_keeps_a_local_streams_keepalive(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    sub = local.channel.subscribe()  # arms the keepalive
    entity.stream = _watched_stream(FLV_URL)
    local.notify_mode_changed()
    assert entity._cancel_stream_keepalive_timer is not None
    sub.close()


async def test_cloud_cache_dropped_but_local_keepalive_rearmed(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    sub = local.channel.subscribe()
    entity._cached_stream_source = "rtmps://cloud/url"
    entity._handle_local_cooldown_end()
    assert entity._cached_stream_source is None
    assert entity._cancel_stream_keepalive_timer is not None
    sub.close()


async def test_publish_resets_the_backoff(hass: HomeAssistant, source_ip: Any) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    local.misses = 3

    async def publishes(_timeout: float) -> bool:
        local.channel.publish_started(1, None, lambda: None)
        return True

    local.channel.wait_for_publish = publishes
    assert await entity._async_local_start() is True
    assert local.misses == 0


async def test_retry_resets_the_backoff(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    local.misses = 7
    owner.async_retry_now()
    assert local.misses == 0


async def test_sleep_does_not_grow_the_backoff(hass: HomeAssistant, source_ip: Any) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, _camera = _entity(hass, local)

    async def sleepy(_timeout: float) -> bool:
        entity.coordinator.data = _camera_state(sleep_mode=True)
        return False

    local.channel.wait_for_publish = sleepy
    await entity._async_local_start()
    assert local.misses == 0
    assert not local.active


@pytest.mark.parametrize(
    "state",
    [
        {"strikes": 0, "paused_at": 1.0, "paused_reason": "local_stream_protocol_error"},
        {"strikes": 1, "paused_at": None},
    ],
)
async def test_turning_local_off_clears_any_stored_pause(
    hass: HomeAssistant, state: dict[str, Any]
) -> None:
    entry = _entry(hass, {CONF_LOCAL_STREAM: False})
    hass.config_entries.async_update_entry(entry, data={**entry.data, ls.ENTRY_DATA_KEY: state})
    await ls.async_setup_local_stream(hass, entry)
    stored = entry.data[ls.ENTRY_DATA_KEY]
    assert stored["paused_at"] is None
    assert stored["strikes"] == 0


async def test_early_pause_end_does_not_notify(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    local.on_mode_changed = MagicMock()
    owner.paused_at = time.time()
    owner._pause_ended()
    local.on_mode_changed.assert_not_called()


# ----------------------------------------------------------------------
# Fable gate
# ----------------------------------------------------------------------


async def test_repair_menu_shows_the_address(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    owner = _local_entry(hass, entry)
    owner.async_raise_issue(ls.ISSUE_UNREACHABLE, HOST)
    issue_id = f"{ls.ISSUE_UNREACHABLE}_{entry.entry_id}"
    flow = await async_create_fix_flow(hass, issue_id, {"entry_id": entry.entry_id})
    flow.hass = hass
    flow.issue_id = issue_id
    menu = await flow.async_step_init()
    assert menu["description_placeholders"]["address"] == f"{HOST}:1935"


async def test_no_start_while_the_relay_reconnects(hass: HomeAssistant, source_ip: Any) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, camera = _entity(hass, local)
    entity.coordinator.data = _camera_state(connection_state=ConnectionState.RECONNECTING)
    assert await entity._async_local_start() is False
    camera.async_start_streaming.assert_not_awaited()
    assert local.active  # no cooldown
    assert local.misses == 0


async def test_unsolicited_publish_clears_the_pause(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    owner = _local_entry(hass, entry)
    local = owner.camera("cam_1")
    _entity(hass, local)
    owner.record_strike(HOST)
    owner.record_strike(HOST)
    local.misses = 4
    local.channel.publish_started(9, "192.168.1.107", lambda: None)
    assert not owner.paused
    assert owner.strikes == 0
    assert local.misses == 0
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, f"{ls.ISSUE_UNREACHABLE}_{entry.entry_id}")
        is None
    )


# ----------------------------------------------------------------------
# Round 5
# ----------------------------------------------------------------------


async def test_idle_hls_drop_keeps_local_readers_and_keepalive(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    sub = local.channel.subscribe()
    stream = _watched_stream()
    stream.outputs.return_value = {}
    entity.stream = stream
    entity._cached_stream_source = "rtmps://cloud/url"
    entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    assert entity.stream is None
    assert not sub.closed
    assert entity._cancel_stream_keepalive_timer is not None
    sub.close()


async def test_no_address_grows_the_backoff(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, _camera = _entity(hass, local)
    with patch(
        "custom_components.nanit.local_stream.async_get_source_ip",
        AsyncMock(side_effect=OSError("no IPv4")),
    ):
        await entity._async_local_start()
    assert local.misses == 1


async def test_sleep_miss_gets_the_base_cooldown(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    local.misses = 6
    local.start_cooldown("sleep", count_miss=False)
    remaining = local.cooldown_until - time.monotonic()
    assert remaining <= ls.COOLDOWN + 1


async def test_refresh_with_local_active_sends_nothing_to_the_cloud(
    hass: HomeAssistant,
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity.stream = _watched_stream()
    entity._cached_stream_source = "rtmps://cloud/url"
    local.channel.publish_started(1, "192.168.1.107", lambda: None)  # local plays
    await entity._async_refresh_stream_source("test")
    camera.async_get_stream_rtmps_url.assert_not_awaited()
    camera.async_start_streaming.assert_not_awaited()


async def test_move_with_local_active_sends_nothing_to_the_cloud(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity.stream = _watched_stream()
    local.channel.publish_started(1, "192.168.1.107", lambda: None)  # local plays
    await entity._async_move_hls_to_cloud()
    camera.async_get_stream_rtmps_url.assert_not_awaited()
    camera.async_start_streaming.assert_not_awaited()


async def test_local_taking_over_during_the_put_points_the_camera_back(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    local.start_cooldown("x")
    entity.stream = _watched_stream()
    # The trial the cooldown end starts sends the local request.
    local.channel.wait_for_publish = AsyncMock(return_value=False)
    sub = local.channel.subscribe()
    puts: list[str] = []

    async def start_streaming(*, rtmps_url: str, **_kwargs: Any) -> None:
        puts.append(rtmps_url)
        if rtmps_url == "rtmps://cloud/url":
            local.end_cooldown()  # local comes back while the cloud PUT is out

    camera.async_start_streaming = start_streaming
    await entity._async_move_hls_to_cloud()
    await hass.async_block_till_done()
    assert puts[0] == "rtmps://cloud/url"
    assert any(url.startswith(f"rtmps://{HOST}") for url in puts[1:])
    sub.close()


async def test_publish_during_a_cooldown_ends_it(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    _entity(hass, local)
    local.start_cooldown("x")
    local.channel.accepting = False
    local.channel.publish_started(3, None, lambda: None)
    assert local.active
    assert local.channel.accepting is True


async def test_keepalive_stops_while_paused(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, camera = _entity(hass, local)
    sub = local.channel.subscribe()
    owner.paused_at = time.time()
    entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    camera.async_start_streaming.assert_not_awaited()
    sub.close()


# ----------------------------------------------------------------------
# Final pass
# ----------------------------------------------------------------------


async def test_unsolicited_publish_hands_cameras_back(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, _camera = _entity(hass, local)
    owner.record_strike(HOST)
    owner.record_strike(HOST)
    local.channel.accepting = False
    stream = _watched_stream()
    entity.stream = stream
    entity._cached_stream_source = "rtmps://cloud/url"
    local.channel.publish_started(5, "192.168.1.107", lambda: None)
    assert owner._cancel_pause_timer is None
    assert local.channel.accepting is True
    stream.update_source.assert_called_once_with(FLV_URL)


async def test_reconnecting_relay_turns_readers_away(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    entity.async_write_ha_state = MagicMock()
    entity.coordinator.data = _camera_state(connection_state=ConnectionState.RECONNECTING)
    entity._handle_coordinator_update()
    assert local.channel.accepting is False
    entity.coordinator.data = _camera_state()
    entity._handle_coordinator_update()
    assert local.channel.accepting is True


def test_publish_wait_stays_inside_the_pre_publish_window() -> None:
    from aionanit.local_stream import server as server_mod

    assert ls.PUBLISH_WAIT < server_mod.PRE_PUBLISH_TIMEOUT


async def test_removal_clears_the_publish_callback(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    entity.entity_id = "camera.nursery"
    await entity.async_will_remove_from_hass()
    assert local.channel.on_publish is None


async def test_podman_bridge_counts_as_docker(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    with (
        patch.object(ls, "is_docker_env", return_value=True),
        patch.object(ls, "is_hassio", return_value=False),
    ):
        assert owner._looks_like_docker_bridge("10.88.0.5")
        assert not owner._looks_like_docker_bridge("192.168.1.10")


async def test_configured_address_is_not_taken_for_a_docker_bridge(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass, {CONF_LOCAL_STREAM_HOST: "172.20.0.5"}))
    with (
        patch.object(ls, "is_docker_env", return_value=True),
        patch.object(ls, "is_hassio", return_value=False),
    ):
        assert not owner._looks_like_docker_bridge("172.20.0.5")


async def test_uncounted_miss_timer_uses_the_base_cooldown(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    local.misses = 4
    with patch.object(entity, "_schedule_local_cooldown_end") as schedule:
        entity._fall_back_to_cloud("sleep", count_miss=False)
    (delay,) = schedule.call_args.args
    assert delay == pytest.approx(ls.COOLDOWN, abs=1)


async def test_rotation_losing_the_race_points_the_camera_back(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    local.start_cooldown("x")
    entity.stream = _watched_stream()
    entity._cached_stream_source = "rtmps://cloud/old"
    # The trial the cooldown end starts sends the local request.
    local.channel.wait_for_publish = AsyncMock(return_value=False)
    sub = local.channel.subscribe()
    puts: list[str] = []

    async def start_streaming(*, rtmps_url: str, **_kwargs: Any) -> None:
        puts.append(rtmps_url)
        if rtmps_url == "rtmps://cloud/url":
            local.end_cooldown()

    camera.async_start_streaming = start_streaming
    await entity._async_refresh_stream_source("test")
    await hass.async_block_till_done()
    assert puts[0] == "rtmps://cloud/url"
    assert any(url.startswith(f"rtmps://{HOST}") for url in puts[1:])
    sub.close()


async def test_idle_drop_stops_the_discarded_stream(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    stream = _watched_stream()
    stream.outputs.return_value = {}
    entity.stream = stream
    entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    stream.stop.assert_awaited_once()


async def test_keepalive_without_an_address_ends_quietly(hass: HomeAssistant) -> None:
    """No source IP must not kill the keepalive task with an unretrieved exception."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    with patch.object(
        type(local), "async_publish_url", AsyncMock(side_effect=RuntimeError("no source ip"))
    ):
        assert await entity._async_local_keepalive() is False
    camera.async_start_streaming.assert_not_awaited()


def test_routed_ip_falls_back_when_the_helper_is_gone_or_fails() -> None:
    with patch.object(ls, "_ha_routed_ip", None):
        assert ls.async_get_routed_ip("10.30.0.9") is None
    with patch.object(ls, "_ha_routed_ip", MagicMock(side_effect=TypeError("signature"))):
        assert ls.async_get_routed_ip("10.30.0.9") is None
    with patch.object(ls, "_ha_routed_ip", MagicMock(return_value="10.30.0.2")):
        assert ls.async_get_routed_ip("10.30.0.9") == "10.30.0.2"


async def test_advertised_host_uses_the_public_helper_without_a_route(
    hass: HomeAssistant,
) -> None:
    owner = _local_entry(hass, _entry(hass))
    owner.camera("cam_1").channel.publisher_peer = "10.30.0.9"
    with (
        patch.object(ls, "_ha_routed_ip", None),
        patch.object(ls, "async_get_source_ip", AsyncMock(return_value=HOST)),
    ):
        assert await owner.async_advertised_host() == HOST


@pytest.mark.parametrize(
    ("go2rtc_url", "option", "enabled"),
    [
        (None, None, True),
        ("http://localhost:11984/", None, True),
        ("http://192.168.1.20:1984/", None, False),
        ("http://192.168.1.20:1984/", True, True),
        (None, False, False),
    ],
    ids=["no-go2rtc", "built-in", "external", "external-turned-on", "turned-off"],
)
async def test_default_is_off_only_with_an_external_go2rtc(
    hass: HomeAssistant,
    go2rtc_url: str | None,
    option: bool | None,
    enabled: bool,
) -> None:
    options = {} if option is None else {CONF_LOCAL_STREAM: option}
    entry = _entry(hass, options)
    if go2rtc_url is not None:
        hass.data["go2rtc"] = SimpleNamespace(url=go2rtc_url)
    try:
        assert ls.local_stream_enabled(hass, entry) is enabled
    finally:
        hass.data.pop("go2rtc", None)


async def test_unexpected_go2rtc_data_counts_as_the_built_in_server(hass: HomeAssistant) -> None:
    hass.data["go2rtc"] = object()
    try:
        assert ls.local_stream_enabled(hass, _entry(hass)) is True
    finally:
        hass.data.pop("go2rtc", None)


async def test_options_form_defaults_off_with_an_external_go2rtc(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    hass.data["go2rtc"] = SimpleNamespace(url="http://192.168.1.20:1984/")
    try:
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"next_step_id": "local_stream"}
        )
        assert result["type"] is FlowResultType.FORM
        key = next(k for k in result["data_schema"].schema if str(k) == CONF_LOCAL_STREAM)
        assert key.default() is False
    finally:
        hass.data.pop("go2rtc", None)


@pytest.mark.parametrize(
    ("url", "external"),
    [
        ("http://localhost:1984/", False),
        ("http://127.0.0.1:1984/", False),
        ("http://[::1]:1984/", False),
        ("http://go2rtc:1984/", True),
        ("http://192.168.1.20:1984/", True),
        ("not a url", False),
        ("http://[::1", False),
        ("http://LOCALHOST:1984/", False),
    ],
)
async def test_go2rtc_on_the_same_host_is_not_external(
    hass: HomeAssistant, url: str, external: bool
) -> None:
    hass.data["go2rtc"] = SimpleNamespace(url=url)
    try:
        assert const_module.uses_external_go2rtc(hass) is external
    finally:
        hass.data.pop("go2rtc", None)


def test_diagnostics_count_rejected_connections(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    owner.server.rejected_connections = 3
    assert owner.diagnostics()["rejected_connections"] == 3


# ----------------------------------------------------------------------
# Our own push is stopped by name (#190)
# ----------------------------------------------------------------------


async def _cloud_push(hass: HomeAssistant, local: ls.LocalStreamCamera) -> tuple:
    """An entity whose camera is pushing to the cloud during a cooldown."""
    entity, camera = _entity(hass, local)
    camera.async_start_streaming = AsyncMock(return_value=200)
    local.start_cooldown("x")
    assert await entity.stream_source() == "rtmps://cloud/url"
    entity._cancel_stream_timers()
    return entity, camera


async def test_cooldown_end_stops_our_cloud_push_by_name(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    # The camera publishing hands over at once.
    local.channel.publish_started(1, "192.168.1.107", lambda: None)
    await hass.async_block_till_done()
    camera.async_stop_streaming.assert_awaited_once_with(
        rtmps_url="rtmps://cloud/url", reconnect_on_failure=False
    )
    assert entity._cloud_push_url is None


async def test_no_stop_without_a_cloud_push(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    camera.async_stop_streaming.assert_not_awaited()


async def test_local_start_waits_for_the_cloud_stop(hass: HomeAssistant, source_ip: Any) -> None:
    """The camera declines a new push while ours is live, so order matters."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    calls: list[str] = []
    release = asyncio.Event()

    async def stop(**kwargs: Any) -> int:
        await release.wait()
        calls.append(f"STOP {kwargs['rtmps_url']}")
        return 200

    async def start(*, rtmps_url: str, **_kwargs: Any) -> int:
        calls.append(f"START {rtmps_url}")
        return 200

    camera.async_stop_streaming = stop
    camera.async_start_streaming = start
    local.channel.wait_for_publish = AsyncMock(return_value=True)
    local.cooldown_until = 0.0
    entity._handle_local_cooldown_end()
    start_task = hass.async_create_task(entity._async_local_start())
    for _ in range(5):
        await asyncio.sleep(0)
    assert calls == []
    release.set()
    assert await start_task is True
    assert calls[0] == "STOP rtmps://cloud/url"
    assert calls[1].startswith(f"START rtmps://{HOST}")
    assert entity._cloud_push_url is None
    assert entity._local_push_url == calls[1].removeprefix("START ")


async def test_failed_stop_is_retried_by_the_local_start(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    camera.async_stop_streaming = AsyncMock(side_effect=TimeoutError)
    # The camera publishing hands over at once.
    local.channel.publish_started(1, "192.168.1.107", lambda: None)
    await hass.async_block_till_done()
    assert entity._cloud_push_url == "rtmps://cloud/url"

    calls: list[str] = []

    async def stop(**_kwargs: Any) -> int:
        await asyncio.sleep(0)
        calls.append("STOP")
        return 200

    camera.async_stop_streaming = AsyncMock(side_effect=stop)
    camera.async_start_streaming = AsyncMock(side_effect=lambda **_kw: calls.append("START"))
    local.channel.wait_for_publish = AsyncMock(return_value=True)
    assert await entity._async_local_start() is True
    camera.async_stop_streaming.assert_awaited_once_with(
        rtmps_url="rtmps://cloud/url", reconnect_on_failure=False
    )
    assert calls == ["STOP", "START"]  # the retried stop lands before the local PUT


async def test_declined_start_keeps_the_push_the_camera_has(hass: HomeAssistant) -> None:
    """A 403 leaves the camera on its live push, so that is what to stop."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    camera.async_start_streaming = AsyncMock(return_value=STREAM_LIMIT_STATUS)
    assert await entity._async_start_streaming_safe("rtmps://cloud/renewed")
    assert entity._cloud_push_url == "rtmps://cloud/url"


async def test_accepted_cloud_start_forgets_the_local_push(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._local_push_url = "rtmps://192.168.1.10:1935/nanit/key"
    camera.async_start_streaming = AsyncMock(return_value=200)
    assert await entity._async_start_streaming_safe("rtmps://cloud/url")
    assert entity._local_push_url is None
    assert entity._cloud_push_url == "rtmps://cloud/url"


async def test_local_keepalive_records_and_releases(hass: HomeAssistant, source_ip: Any) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._cloud_push_url = "rtmps://cloud/url"
    entity._cloud_push_at = time.monotonic()
    camera.async_start_streaming = AsyncMock(return_value=200)
    camera.async_stop_streaming = AsyncMock(return_value=200)
    assert await entity._async_local_keepalive() is True
    camera.async_stop_streaming.assert_awaited_once()
    assert entity._cloud_push_url is None
    assert entity._local_push_url is not None
    assert entity._local_push_url.startswith(f"rtmps://{HOST}")


async def test_removal_stops_our_push(hass: HomeAssistant) -> None:
    """A push to a receiver that is gone would hold a slot until it lapses."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity.entity_id = "camera.nursery"
    entity._local_push_url = "rtmps://192.168.1.10:1935/nanit/key"
    with patch.object(type(local.channel), "publishing", new=True):
        await entity.async_will_remove_from_hass()
    camera.async_stop_streaming.assert_awaited_once_with(
        rtmps_url="rtmps://192.168.1.10:1935/nanit/key", reconnect_on_failure=False
    )
    assert entity._local_push_url is None


async def test_shutdown_stops_our_local_push(hass: HomeAssistant) -> None:
    """Home Assistant doesn't remove entities when it stops, so the push is stopped here (#279)."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._local_push_url = "rtmps://192.168.1.10:1935/nanit/key"
    with patch.object(type(local.channel), "publishing", new=True):
        await entity.async_stop_pushes_on_shutdown()
    camera.async_stop_streaming.assert_awaited_once_with(
        rtmps_url="rtmps://192.168.1.10:1935/nanit/key", reconnect_on_failure=False
    )
    assert entity._local_push_url is None


async def test_shutdown_stops_both_pushes(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._cloud_push_url = "rtmps://cloud/url"
    entity._cloud_push_at = time.monotonic()
    entity._local_push_url = "rtmps://192.168.1.10:1935/nanit/key"
    with patch.object(type(local.channel), "publishing", new=True):
        await entity.async_stop_pushes_on_shutdown()
    stopped = {call.kwargs["rtmps_url"] for call in camera.async_stop_streaming.await_args_list}
    assert stopped == {"rtmps://cloud/url", "rtmps://192.168.1.10:1935/nanit/key"}
    assert entity._cloud_push_url is None


async def test_shutdown_leaves_a_lapsed_local_push_alone(hass: HomeAssistant) -> None:
    """The camera answers a stop for a push it isn't making very late."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._local_push_url = "rtmps://192.168.1.10:1935/nanit/key"
    await entity.async_stop_pushes_on_shutdown()
    camera.async_stop_streaming.assert_not_awaited()


async def test_shutdown_cancels_the_keepalive(hass: HomeAssistant) -> None:
    """Nothing may renew the push after its stop."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._local_push_url = "rtmps://192.168.1.10:1935/nanit/key"
    entity._schedule_stream_keepalive_timer()
    assert entity._cancel_stream_keepalive_timer is not None
    with patch.object(type(local.channel), "publishing", new=True):
        await entity.async_stop_pushes_on_shutdown()
    assert entity._cancel_stream_keepalive_timer is None
    camera.async_stop_streaming.assert_awaited_once()


async def test_shutdown_after_removal_sends_nothing(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity.entity_id = "camera.nursery"
    await entity.async_will_remove_from_hass()
    entity._local_push_url = "rtmps://192.168.1.10:1935/nanit/key"
    with patch.object(type(local.channel), "publishing", new=True):
        await entity.async_stop_pushes_on_shutdown()
    camera.async_stop_streaming.assert_not_awaited()


async def test_shutdown_turns_new_readers_away(hass: HomeAssistant, source_ip: Any) -> None:
    """A reader reconnecting before the receiver closes would start a new push."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._attach_local()
    await entity.async_stop_pushes_on_shutdown()
    assert local.channel.accepting is False
    async with asyncio.timeout(5):
        assert await local.channel.ensure_publishing() is False
    assert await entity._async_local_start() is False
    camera.async_start_streaming.assert_not_awaited()


async def test_shutdown_cancels_a_local_start_in_flight(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._attach_local()
    entered = asyncio.Event()

    async def address() -> tuple[str, str]:
        entered.set()
        await asyncio.sleep(3600)
        return "rtmps://192.168.1.10:1935/nanit/key", HOST

    with patch.object(local, "async_publish_url", side_effect=address):
        reader = hass.async_create_task(local.channel.ensure_publishing())
        await entered.wait()
        await entity.async_stop_pushes_on_shutdown()
        async with asyncio.timeout(5):
            assert await reader is False
    camera.async_start_streaming.assert_not_awaited()


async def test_shutdown_keeps_the_keepalive_and_idle_stop_away(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    await entity.async_stop_pushes_on_shutdown()
    entity._handle_local_consumers(1)
    assert entity._cancel_stream_keepalive_timer is None
    entity._handle_local_consumers(0)
    assert entity._cancel_local_idle_timer is None


async def test_shutdown_cancels_the_idle_stop(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    entity._arm_local_idle_stop()
    assert entity._cancel_local_idle_timer is not None
    await entity.async_stop_pushes_on_shutdown()
    assert entity._cancel_local_idle_timer is None


async def test_reconnect_after_shutdown_resends_nothing(hass: HomeAssistant) -> None:
    """The CONNECTED transition calls the keepalive directly."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._cached_stream_source = "rtmps://cloud/url"
    entity.stream = MagicMock(outputs=MagicMock(return_value={"hls": object()}))
    await entity.async_stop_pushes_on_shutdown()
    entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    camera.async_start_streaming.assert_not_awaited()
    assert entity._cancel_stream_keepalive_timer is None


async def test_shutdown_cancels_a_keepalive_in_flight(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    blocked = asyncio.Event()
    keepalive = hass.async_create_task(blocked.wait())
    entity._stream_keepalive_task = keepalive
    await entity.async_stop_pushes_on_shutdown()
    await asyncio.sleep(0)
    assert keepalive.cancelled()
    assert entity._stream_keepalive_task is None


async def test_shutdown_waits_for_a_cloud_stop_under_way(hass: HomeAssistant) -> None:
    """A stop already sent is waited for, not sent a second time."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._cloud_push_url = "rtmps://cloud/url"
    entity._cloud_push_at = time.monotonic()
    gate = asyncio.Event()

    async def stop(**_kwargs: Any) -> int:
        await gate.wait()
        return 200

    camera.async_stop_streaming = AsyncMock(side_effect=stop)
    entity._stop_cloud_push()
    await asyncio.sleep(0)
    shutdown = hass.async_create_task(entity.async_stop_pushes_on_shutdown())
    await asyncio.sleep(0)
    gate.set()
    async with asyncio.timeout(10):
        await shutdown
    await hass.async_block_till_done()
    camera.async_stop_streaming.assert_awaited_once()


async def test_no_cloud_push_starts_after_shutdown(hass: HomeAssistant, source_ip: Any) -> None:
    """A snapshot or a viewer on the cloud route would otherwise start one."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    local.start_cooldown("x")
    entity, camera = _entity(hass, local)
    camera.async_start_streaming = AsyncMock(return_value=200)
    await entity.async_stop_pushes_on_shutdown()
    assert await entity.stream_source() is None
    camera.async_start_streaming.assert_not_awaited()
    assert entity._cloud_push_url is None


async def test_retry_waiting_at_shutdown_sends_nothing(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)

    async def lost(**_kwargs: Any) -> int:
        await entity.async_stop_pushes_on_shutdown()
        raise NanitRequestTimeout("late")

    camera.async_start_streaming = AsyncMock(side_effect=lost)
    with patch("custom_components.nanit.camera._STREAM_RETRY_DELAY", 0):
        assert await entity._async_start_streaming_safe("rtmps://cloud/url") is False
    camera.async_start_streaming.assert_awaited_once()
    assert entity._cloud_push_url is None


async def test_local_source_after_shutdown_keeps_readers_away(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    await entity.async_stop_pushes_on_shutdown()
    assert entity._local_stream_source() == FLV_URL
    assert local.channel.accepting is False


async def test_shutdown_and_removal_together_stop_once(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity.entity_id = "camera.nursery"
    entity._local_push_url = "rtmps://192.168.1.10:1935/nanit/key"
    with patch.object(type(local.channel), "publishing", new=True):
        await asyncio.gather(
            entity.async_stop_pushes_on_shutdown(), entity.async_will_remove_from_hass()
        )
    camera.async_stop_streaming.assert_awaited_once()


async def test_shutdown_of_an_entity_never_added_sends_nothing(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity.hass = None
    entity._local_push_url = "rtmps://192.168.1.10:1935/nanit/key"
    with patch.object(type(local.channel), "publishing", new=True):
        await entity.async_stop_pushes_on_shutdown()
    camera.async_stop_streaming.assert_not_awaited()


async def test_removal_after_a_failed_shutdown_stop_keeps_the_stored_push(
    hass: HomeAssistant,
) -> None:
    """The next start needs the record to stop the cloud push by name."""
    entry = _entry(hass)
    _store_push(hass, entry, {"url": "rtmps://cloud/old", "at": time.time() - 60})
    entity, camera = _stored_entity(hass, entry, _local_entry(hass, entry).camera("cam_1"))
    entity.entity_id = "camera.nursery"
    camera.async_stop_streaming = AsyncMock(side_effect=TimeoutError)
    await entity.async_stop_pushes_on_shutdown()
    assert "cam_1" in entry.data[const_module.ENTRY_CLOUD_PUSH]
    await entity.async_will_remove_from_hass()
    assert "cam_1" in entry.data[const_module.ENTRY_CLOUD_PUSH]
    camera.async_stop_streaming.assert_awaited_once()


async def test_cloud_push_accepted_during_the_shutdown_stop_stays_stored(
    hass: HomeAssistant,
) -> None:
    """A start already sent can be accepted while the old push is being stopped."""
    entry = _entry(hass)
    _store_push(hass, entry, {"url": "rtmps://cloud/old", "at": time.time() - 60})
    entity, camera = _stored_entity(hass, entry, _local_entry(hass, entry).camera("cam_1"))

    async def stop(**_kwargs: Any) -> int:
        entity._record_push("rtmps://cloud/new", 200, local=False)
        return 200

    camera.async_stop_streaming = AsyncMock(side_effect=stop)
    await entity.async_stop_pushes_on_shutdown()
    assert entity._cloud_push_url == "rtmps://cloud/new"
    assert entry.data[const_module.ENTRY_CLOUD_PUSH]["cam_1"]["url"] == "rtmps://cloud/new"


async def test_cloud_push_accepted_while_only_a_local_push_is_stopped_stays_stored(
    hass: HomeAssistant,
) -> None:
    entry = _entry(hass)
    local = _local_entry(hass, entry).camera("cam_1")
    entity, camera = _stored_entity(hass, entry, local)
    entity._local_push_url = "rtmps://192.168.1.10:1935/nanit/key"

    async def stop(**_kwargs: Any) -> int:
        entity._record_push("rtmps://cloud/new", 200, local=False)
        return 200

    camera.async_stop_streaming = AsyncMock(side_effect=stop)
    with patch.object(type(local.channel), "publishing", new=True):
        await entity.async_stop_pushes_on_shutdown()
    camera.async_stop_streaming.assert_awaited_once()
    assert entity._cloud_push_url == "rtmps://cloud/new"
    assert entry.data[const_module.ENTRY_CLOUD_PUSH]["cam_1"]["url"] == "rtmps://cloud/new"


async def test_shutdown_stops_a_live_local_push_it_has_no_record_of(hass: HomeAssistant) -> None:
    """A push that outlived a restart is stopped by the URL the receiver hands out."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    assert entity._local_push_url is None
    url = "rtmps://192.168.1.10:1935/nanit/derived"
    with (
        patch.object(type(local.channel), "publishing", new=True),
        patch.object(local, "async_publish_url", AsyncMock(return_value=(url, HOST))),
    ):
        await entity.async_stop_pushes_on_shutdown()
    camera.async_stop_streaming.assert_awaited_once_with(rtmps_url=url, reconnect_on_failure=False)


async def test_removal_stops_a_live_local_push_it_has_no_record_of(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity.entity_id = "camera.nursery"
    url = "rtmps://192.168.1.10:1935/nanit/derived"
    with (
        patch.object(type(local.channel), "publishing", new=True),
        patch.object(local, "async_publish_url", AsyncMock(return_value=(url, HOST))),
    ):
        await entity.async_will_remove_from_hass()
    camera.async_stop_streaming.assert_awaited_once_with(rtmps_url=url, reconnect_on_failure=False)


async def test_shutdown_sends_no_derived_stop_when_the_push_ends_first(
    hass: HomeAssistant,
) -> None:
    """A stop for a push the camera isn't making is answered late."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    publishing = [True]

    async def address() -> tuple[str, str]:
        publishing[0] = False
        return "rtmps://192.168.1.10:1935/nanit/derived", HOST

    with (
        patch.object(type(local.channel), "publishing", property(lambda _self: publishing[0])),
        patch.object(local, "async_publish_url", side_effect=address),
    ):
        await entity.async_stop_pushes_on_shutdown()
    camera.async_stop_streaming.assert_not_awaited()


async def test_shutdown_sends_no_derived_stop_without_an_address(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._cloud_push_url = "rtmps://cloud/url"
    entity._cloud_push_at = time.monotonic()
    with (
        patch.object(type(local.channel), "publishing", new=True),
        patch.object(local, "async_publish_url", AsyncMock(side_effect=OSError)),
    ):
        await entity.async_stop_pushes_on_shutdown()
    camera.async_stop_streaming.assert_awaited_once_with(
        rtmps_url="rtmps://cloud/url", reconnect_on_failure=False
    )


async def test_shutdown_sends_no_derived_stop_once_they_have_failed(hass: HomeAssistant) -> None:
    """The idle stop's limit: those stops did not end this push."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._derived_stop_attempts = camera_module._DERIVED_STOP_ATTEMPTS
    with (
        patch.object(type(local.channel), "publishing", new=True),
        patch.object(
            local, "async_publish_url", AsyncMock(return_value=("rtmps://x/derived", HOST))
        ),
    ):
        await entity.async_stop_pushes_on_shutdown()
    camera.async_stop_streaming.assert_not_awaited()


async def test_shutdown_after_an_idle_stop_sends_no_derived_stop(hass: HomeAssistant) -> None:
    """The push is still connected for a moment after the idle stop ended it."""
    entity, camera, local, sub = _publishing_entity(hass)
    entity._local_push_url = None
    local.channel.unsubscribe(sub)
    with patch.object(
        local, "async_publish_url", AsyncMock(return_value=("rtmps://x/derived", HOST))
    ):
        async_fire_time_changed(
            hass, dt_util.utcnow() + timedelta(seconds=camera_module._LOCAL_IDLE_STOP_AFTER + 1)
        )
        await hass.async_block_till_done()
        sent = camera.async_stop_streaming.await_count
        assert sent == 1
        assert local.channel.publishing
        await entity.async_stop_pushes_on_shutdown()
    assert camera.async_stop_streaming.await_count == sent


async def test_an_old_idle_stop_does_not_block_the_derived_stop(hass: HomeAssistant) -> None:
    """Every viewing session ends with an idle stop, long before a later push."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    old = hass.async_create_task(asyncio.sleep(0))
    await old
    entity._local_stop_task = old
    entity._local_stop_reached_at = time.monotonic() - 60
    url = "rtmps://192.168.1.10:1935/nanit/derived"
    with (
        patch.object(type(local.channel), "publishing", new=True),
        patch.object(local, "async_publish_url", AsyncMock(return_value=(url, HOST))),
    ):
        await entity.async_stop_pushes_on_shutdown()
    camera.async_stop_streaming.assert_awaited_once_with(rtmps_url=url, reconnect_on_failure=False)


async def test_shutdown_during_an_idle_stop_sends_one_stop(hass: HomeAssistant) -> None:
    entity, camera, local, sub = _publishing_entity(hass)
    entity._local_push_url = None
    release = asyncio.Event()

    async def slow_stop(**_kw: Any) -> int:
        await release.wait()
        return 200

    camera.async_stop_streaming = AsyncMock(side_effect=slow_stop)
    local.channel.unsubscribe(sub)
    with patch.object(
        local, "async_publish_url", AsyncMock(return_value=("rtmps://x/derived", HOST))
    ):
        async_fire_time_changed(
            hass, dt_util.utcnow() + timedelta(seconds=camera_module._LOCAL_IDLE_STOP_AFTER + 1)
        )
        for _ in range(5):
            await asyncio.sleep(0)
        assert camera.async_stop_streaming.await_count == 1
        shutdown = hass.async_create_task(entity.async_stop_pushes_on_shutdown())
        await asyncio.sleep(0)
        release.set()
        async with asyncio.timeout(10):
            await shutdown
    assert camera.async_stop_streaming.await_count == 1


async def test_a_failed_cloud_stop_beside_a_derived_one_stays_stored(hass: HomeAssistant) -> None:
    """With both sent, the first answer is the cloud stop's."""
    entry = _entry(hass)
    _store_push(hass, entry, {"url": "rtmps://cloud/old", "at": time.time() - 60})
    local = _local_entry(hass, entry).camera("cam_1")
    entity, camera = _stored_entity(hass, entry, local)

    async def stop(*, rtmps_url: str, **_kw: Any) -> int:
        if rtmps_url == "rtmps://cloud/old":
            raise TimeoutError
        return 200

    camera.async_stop_streaming = AsyncMock(side_effect=stop)
    with (
        patch.object(type(local.channel), "publishing", new=True),
        patch.object(
            local, "async_publish_url", AsyncMock(return_value=("rtmps://x/derived", HOST))
        ),
    ):
        await entity.async_stop_pushes_on_shutdown()
    assert camera.async_stop_streaming.await_count == 2
    assert entry.data[const_module.ENTRY_CLOUD_PUSH]["cam_1"]["url"] == "rtmps://cloud/old"


async def test_a_derived_stop_on_removal_counts_toward_the_limit(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity.entity_id = "camera.nursery"
    with (
        patch.object(type(local.channel), "publishing", new=True),
        patch.object(
            local, "async_publish_url", AsyncMock(return_value=("rtmps://x/derived", HOST))
        ),
    ):
        await entity.async_will_remove_from_hass()
    camera.async_stop_streaming.assert_awaited_once()
    assert entity._derived_stop_attempts == 1


async def test_cooldown_end_during_the_shutdown_stop_changes_nothing(hass: HomeAssistant) -> None:
    """A publish during the stop ends the cooldown, which would move the stream."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._attach_local()
    entity._cloud_push_url = "rtmps://cloud/url"
    entity._cloud_push_at = time.monotonic()
    entity._cached_stream_source = "rtmps://cloud/url"

    async def stop(**_kwargs: Any) -> int:
        with patch.object(type(local.channel), "publishing", new=True):
            entity._handle_local_cooldown_end()
        return 200

    camera.async_stop_streaming = AsyncMock(side_effect=stop)
    await entity.async_stop_pushes_on_shutdown()
    await hass.async_block_till_done()
    camera.async_stop_streaming.assert_awaited_once()
    assert entity._cached_stream_source == "rtmps://cloud/url"


async def test_a_hung_address_lookup_does_not_hold_up_the_shutdown(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)

    async def hang() -> tuple[str, str]:
        await asyncio.sleep(3600)
        return "rtmps://x/derived", HOST

    with (
        patch.object(type(local.channel), "publishing", new=True),
        patch.object(local, "async_publish_url", side_effect=hang),
        patch("custom_components.nanit.camera.ACK_TIMEOUT", 0.05),
    ):
        async with asyncio.timeout(5):
            await entity.async_stop_pushes_on_shutdown()
    camera.async_stop_streaming.assert_not_awaited()


async def test_a_cloud_start_with_no_answer_during_the_stop_keeps_both_records_right(
    hass: HomeAssistant,
) -> None:
    """Recorded without ending the local push, which the stop then ended."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._local_push_url = "rtmps://192.168.1.10:1935/nanit/key"

    async def stop(**_kw: Any) -> int:
        entity._record_push("rtmps://cloud/new", None, local=False)
        return 200

    camera.async_stop_streaming = AsyncMock(side_effect=stop)
    with patch.object(type(local.channel), "publishing", new=True):
        await entity.async_stop_pushes_on_shutdown()
    assert entity._cloud_push_url == "rtmps://cloud/new"
    assert entity._local_push_url is None


def _unrecorded_push(hass: HomeAssistant) -> tuple:
    """A camera pushing to the receiver with no record of the push."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    local.channel.publish_started(2, "192.168.1.107", lambda: None)
    entity._cancel_local_idle_stop()
    return entity, camera, local


DERIVED_PUSH = "rtmps://192.168.1.10:1935/nanit/derived"


async def test_an_idle_stop_cut_off_after_its_send_blocks_the_derived_stop(
    hass: HomeAssistant,
) -> None:
    """The wait cancels it before it is answered, so no stop time is kept."""
    entity, camera, local = _unrecorded_push(hass)

    async def hang_stop(**_kw: Any) -> int:
        await asyncio.sleep(3600)
        return 200

    lookups = 0

    async def lookup() -> tuple[str, str]:
        # Only the idle stop's own lookup is slow, so the shutdown's would
        # answer in time and send a second stop if nothing held it back.
        nonlocal lookups
        lookups += 1
        if lookups == 1:
            await asyncio.sleep(1.05)
        return DERIVED_PUSH, HOST

    camera.async_stop_streaming = AsyncMock(side_effect=hang_stop)
    with (
        patch("custom_components.nanit.camera.ACK_TIMEOUT", 0.1),
        patch.object(local, "async_publish_url", side_effect=lookup),
    ):
        entity._handle_local_idle()
        await asyncio.sleep(0)
        await entity.async_stop_pushes_on_shutdown()
    assert entity._local_stop_reached_at == float("-inf")
    assert camera.async_stop_streaming.await_count == 1


async def test_a_declined_idle_stop_blocks_the_derived_stop(hass: HomeAssistant) -> None:
    """A 403 reached the camera, so the push may still be winding down."""
    entity, camera, local = _unrecorded_push(hass)
    camera.async_stop_streaming = AsyncMock(return_value=403)
    with patch.object(local, "async_publish_url", AsyncMock(return_value=(DERIVED_PUSH, HOST))):
        entity._handle_local_idle()
        assert entity._local_stop_task is not None
        await entity._local_stop_task
        await entity.async_stop_pushes_on_shutdown()
    assert camera.async_stop_streaming.await_count == 1


async def test_an_idle_stop_that_never_left_allows_the_derived_stop(hass: HomeAssistant) -> None:
    entity, camera, local = _unrecorded_push(hass)
    camera.async_stop_streaming = AsyncMock(side_effect=[RuntimeError("down"), 200])
    with patch.object(local, "async_publish_url", AsyncMock(return_value=(DERIVED_PUSH, HOST))):
        entity._handle_local_idle()
        assert entity._local_stop_task is not None
        await entity._local_stop_task
        await entity.async_stop_pushes_on_shutdown()
    assert camera.async_stop_streaming.await_count == 2


@pytest.mark.parametrize(("cloud_reached", "derived_reached"), [(True, False), (False, True)])
async def test_the_derived_stop_counts_by_its_own_answer(
    hass: HomeAssistant, cloud_reached: bool, derived_reached: bool
) -> None:
    entity, camera, local = _unrecorded_push(hass)
    entity._cloud_push_url = "rtmps://cloud/url"
    entity._cloud_push_at = time.monotonic()

    async def stop(*, rtmps_url: str, **_kw: Any) -> int:
        reached = derived_reached if rtmps_url == DERIVED_PUSH else cloud_reached
        if not reached:
            raise RuntimeError("session gone")
        return 200

    camera.async_stop_streaming = AsyncMock(side_effect=stop)
    with patch.object(local, "async_publish_url", AsyncMock(return_value=(DERIVED_PUSH, HOST))):
        await entity.async_stop_pushes_on_shutdown()
    assert camera.async_stop_streaming.await_count == 2
    assert entity._derived_stop_attempts == int(derived_reached)


async def test_a_recorded_local_stop_is_not_counted(hass: HomeAssistant) -> None:
    entity, camera, local, _sub = _publishing_entity(hass)
    entity._cloud_push_url = "rtmps://cloud/url"
    entity._cloud_push_at = time.monotonic()
    lookup = AsyncMock(return_value=(LOCAL_PUSH, HOST))
    with patch.object(local, "async_publish_url", lookup):
        await entity.async_stop_pushes_on_shutdown()
    lookup.assert_not_awaited()
    assert camera.async_stop_streaming.await_count == 2
    assert entity._derived_stop_attempts == 0


async def test_a_stop_at_shutdown_right_after_a_rename_is_not_sent_twice(
    hass: HomeAssistant,
) -> None:
    """The push is still connected for a moment after the rename's stop."""
    entity, camera, local, sub = _publishing_entity(hass)
    local.channel.unsubscribe(sub)
    entity.entity_id = "camera.nursery"
    await entity.async_will_remove_from_hass()
    assert camera.async_stop_streaming.await_count == 1
    entity._removed = False  # what async_added_to_hass resets
    entity._attach_local()
    entity._cancel_local_idle_stop()
    assert local.channel.publishing
    with patch.object(local, "async_publish_url", AsyncMock(return_value=(LOCAL_PUSH, HOST))):
        await entity.async_stop_pushes_on_shutdown()
    assert camera.async_stop_streaming.await_count == 1


async def _rename(entity: NanitCameraEntity, local: ls.LocalStreamCamera, sub: Any) -> None:
    """Remove the entity and add the same object back, as a rename does."""
    local.channel.unsubscribe(sub)
    entity.entity_id = "camera.nursery"
    await entity.async_will_remove_from_hass()
    entity._removed = False  # what async_added_to_hass resets
    entity._attach_local()
    entity._cancel_local_idle_stop()


async def test_a_declined_stop_on_a_rename_still_holds_back_the_next(hass: HomeAssistant) -> None:
    """A 403 reached the camera, so the push may still be winding down."""
    entity, camera, local, sub = _publishing_entity(hass)
    camera.async_stop_streaming = AsyncMock(return_value=403)
    await _rename(entity, local, sub)
    with patch.object(local, "async_publish_url", AsyncMock(return_value=(LOCAL_PUSH, HOST))):
        await entity.async_stop_pushes_on_shutdown()
    assert camera.async_stop_streaming.await_count == 1


@pytest.mark.parametrize(("cloud_reached", "local_reached"), [(True, False), (False, True)])
async def test_the_rename_window_follows_the_local_answer(
    hass: HomeAssistant, cloud_reached: bool, local_reached: bool
) -> None:
    entity, camera, local, sub = _publishing_entity(hass)
    entity._cloud_push_url = "rtmps://cloud/url"
    entity._cloud_push_at = time.monotonic()
    sent: list[str] = []

    async def stop(*, rtmps_url: str, **_kw: Any) -> int:
        sent.append(rtmps_url)
        reached = local_reached if rtmps_url == LOCAL_PUSH else cloud_reached
        if len(sent) <= 2 and not reached:
            raise RuntimeError("session gone")
        return 200

    camera.async_stop_streaming = AsyncMock(side_effect=stop)
    await _rename(entity, local, sub)
    assert len(sent) == 2
    with patch.object(local, "async_publish_url", AsyncMock(return_value=(LOCAL_PUSH, HOST))):
        await entity.async_stop_pushes_on_shutdown()
    # A local stop that reached the camera holds back another for 10 s.
    assert len(sent) == (2 if local_reached else 3)


async def test_shutdown_cancels_the_cooldown_end(hass: HomeAssistant) -> None:
    """Its end stops the cloud push too, a second stop for the same URL."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    entity._schedule_local_cooldown_end(60)
    assert entity._cancel_local_cooldown_timer is not None
    await entity.async_stop_pushes_on_shutdown()
    assert entity._cancel_local_cooldown_timer is None


async def test_cooldown_end_during_the_shutdown_stop_sends_no_second_stop(
    hass: HomeAssistant,
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._cloud_push_url = "rtmps://cloud/url"
    entity._cloud_push_at = time.monotonic()

    async def stop(**_kwargs: Any) -> int:
        entity._stop_cloud_push()
        await asyncio.sleep(0)
        return 200

    camera.async_stop_streaming = AsyncMock(side_effect=stop)
    await entity.async_stop_pushes_on_shutdown()
    await hass.async_block_till_done()
    camera.async_stop_streaming.assert_awaited_once()


async def test_removal_without_a_push_sends_nothing(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity.entity_id = "camera.nursery"
    await entity.async_will_remove_from_hass()
    camera.async_stop_streaming.assert_not_awaited()


async def test_stop_failure_log_carries_no_url(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    caplog.set_level("DEBUG", logger="custom_components.nanit.camera")
    camera.async_stop_streaming = AsyncMock(side_effect=RuntimeError("rtmps://cloud/url"))
    assert await entity._async_stop_push("rtmps://cloud/url") is False
    assert "rtmps://" not in caplog.text
    assert "RuntimeError" in caplog.text


async def test_stop_racing_a_newer_accept_keeps_the_record(hass: HomeAssistant) -> None:
    """A cloud start accepted while the stop is out must stay recorded."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    release = asyncio.Event()

    async def stop(**_kwargs: Any) -> int:
        await release.wait()
        return 200

    camera.async_stop_streaming = stop
    # The camera publishing hands over at once.
    local.channel.publish_started(1, "192.168.1.107", lambda: None)
    await asyncio.sleep(0)
    # A retried cloud start for the same URL lands while the stop is out.
    entity._record_push("rtmps://cloud/url", 200, local=False)
    release.set()
    await hass.async_block_till_done()
    assert entity._cloud_push_url == "rtmps://cloud/url"


async def test_release_also_stops_a_newer_cloud_push(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    stopped: list[str] = []
    release = asyncio.Event()

    async def stop(*, rtmps_url: str, **_kwargs: Any) -> int:
        await release.wait()
        stopped.append(rtmps_url)
        return 200

    camera.async_stop_streaming = stop
    entity._stop_cloud_push()
    await asyncio.sleep(0)
    entity._record_push("rtmps://cloud/newer", 200, local=False)
    release.set()
    await entity._async_release_cloud_push()
    assert stopped == ["rtmps://cloud/url", "rtmps://cloud/newer"]
    assert entity._cloud_push_url is None


async def test_declined_stop_keeps_the_record(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    camera.async_stop_streaming = AsyncMock(return_value=500)
    assert await entity._async_stop_push("rtmps://cloud/url") is False
    entity._stop_cloud_push()
    await hass.async_block_till_done()
    assert entity._cloud_push_url == "rtmps://cloud/url"


async def test_busy_right_after_our_stop_is_tried_once_more(
    hass: HomeAssistant, source_ip: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The camera may still be winding down the push we just stopped."""
    monkeypatch.setattr(camera_module, "_STOP_SETTLE_DELAY", 0.0)
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    camera.async_stop_streaming = AsyncMock(return_value=200)
    camera.async_start_streaming = AsyncMock(side_effect=[STREAM_LIMIT_STATUS, 200])
    local.channel.wait_for_publish = AsyncMock(return_value=True)
    local.cooldown_until = 0.0
    assert await entity._async_local_start() is True
    assert camera.async_start_streaming.await_count == 2
    # The second answer counts: accepted, so the normal wait and the record.
    local.channel.wait_for_publish.assert_awaited_once_with(ls.PUBLISH_WAIT)
    assert entity._local_push_url is not None
    assert local.fallbacks == 1  # only the cooldown that _cloud_push started


async def test_busy_without_a_recent_stop_is_not_retried(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    camera.async_start_streaming = AsyncMock(return_value=STREAM_LIMIT_STATUS)
    local.channel.wait_for_publish = AsyncMock(return_value=False)
    assert await entity._async_local_start() is False
    camera.async_start_streaming.assert_awaited_once()


async def test_removal_stops_a_cloud_push(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    entity.entity_id = "camera.nursery"
    await entity.async_will_remove_from_hass()
    camera.async_stop_streaming.assert_awaited_once_with(
        rtmps_url="rtmps://cloud/url", reconnect_on_failure=False
    )
    assert entity._cloud_push_url is None


async def test_sleep_forgets_our_push(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = await _cloud_push(hass, local)
    entity._local_push_url = "rtmps://192.168.1.10:1935/nanit/key"
    entity.async_write_ha_state = MagicMock()
    entity._handle_coordinator_update()  # records the current power state
    entity.coordinator.data = _camera_state(sleep_mode=True)
    entity._handle_coordinator_update()
    assert entity._cloud_push_url is None
    assert entity._local_push_url is None


async def test_old_client_without_stop_by_url_warns_once(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)

    async def old_stop() -> None:
        return None

    camera.async_stop_streaming = old_stop
    assert await entity._async_stop_push("rtmps://cloud/url") is False
    assert await entity._async_stop_push("rtmps://cloud/url") is False
    assert caplog.text.count("can't stop a stream by URL") == 1
    assert "rtmps://" not in caplog.text


async def test_accepted_local_start_forgets_a_cloud_push_whose_stop_failed(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    camera.async_stop_streaming = AsyncMock(side_effect=TimeoutError)
    camera.async_start_streaming = AsyncMock(return_value=200)
    local.channel.wait_for_publish = AsyncMock(return_value=True)
    local.cooldown_until = 0.0
    assert await entity._async_local_start() is True
    assert entity._cloud_push_url is None


async def test_removal_stops_both_pushes(hass: HomeAssistant) -> None:
    """With an unknown answer both can be recorded, and both are stopped."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity.entity_id = "camera.nursery"
    entity._cloud_push_url = "rtmps://cloud/url"
    entity._cloud_push_at = time.monotonic()
    entity._local_push_url = "rtmps://192.168.1.10:1935/nanit/key"
    with patch.object(type(local.channel), "publishing", new=True):
        await entity.async_will_remove_from_hass()
    stopped = {call.kwargs["rtmps_url"] for call in camera.async_stop_streaming.await_args_list}
    assert stopped == {"rtmps://cloud/url", "rtmps://192.168.1.10:1935/nanit/key"}


async def test_publish_during_the_cloud_start_serves_local(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    local.start_cooldown("x")

    async def start(**_kwargs: Any) -> int:
        local.channel.publish_started(1, "192.168.1.107", lambda: None)
        return 200

    camera.async_start_streaming = AsyncMock(side_effect=start)
    camera.async_stop_streaming = AsyncMock(return_value=200)
    assert await entity.stream_source() == FLV_URL
    await hass.async_block_till_done()
    assert entity._cached_stream_source is None
    assert entity._cancel_stream_keepalive_timer is None
    # The cloud push that just started is stopped again.
    camera.async_stop_streaming.assert_awaited_once_with(
        rtmps_url="rtmps://cloud/url", reconnect_on_failure=False
    )


async def test_publish_during_a_cached_cloud_start_serves_local(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    local.start_cooldown("x")
    entity._cached_stream_source = "rtmps://cloud/url"
    entity._stream_source_started_at = time.monotonic()

    async def start(**_kwargs: Any) -> int:
        local.channel.publish_started(1, "192.168.1.107", lambda: None)
        return 200

    camera.async_start_streaming = AsyncMock(side_effect=start)
    camera.async_stop_streaming = AsyncMock(return_value=200)
    assert await entity.stream_source() == FLV_URL
    await hass.async_block_till_done()
    assert entity._cached_stream_source is None
    assert entity._cancel_stream_keepalive_timer is None


async def test_successful_stop_is_logged_without_the_url(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    caplog.set_level("DEBUG", logger="custom_components.nanit.camera")
    camera.async_stop_streaming = AsyncMock(return_value=200)
    assert await entity._async_stop_push("rtmps://cloud/url") is True
    assert "Stopped a push for camera cam_1" in caplog.text
    assert "rtmps://" not in caplog.text


async def test_removal_leaves_a_lapsed_local_push_alone(hass: HomeAssistant) -> None:
    """A stop for a push the camera isn't making is answered late and could
    end the next setup's first push to the same URL."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity.entity_id = "camera.nursery"
    entity._local_push_url = "rtmps://192.168.1.10:1935/nanit/key"
    await entity.async_will_remove_from_hass()
    camera.async_stop_streaming.assert_not_awaited()
    assert entity._local_push_url is None


async def test_fallback_sends_no_stop_for_the_local_push(hass: HomeAssistant) -> None:
    """The camera answers that stop very late, and the cloud start doesn't need it."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity.stream = _watched_stream(FLV_URL)
    entity._local_push_url = "rtmps://192.168.1.10:1935/nanit/key"
    camera.async_start_streaming = AsyncMock(return_value=200)
    entity._fall_back_to_cloud("the camera never connected")
    await hass.async_block_till_done()
    assert await entity.stream_source() == "rtmps://cloud/url"
    camera.async_stop_streaming.assert_not_awaited()
    entity._cancel_stream_timers()


def _age_cloud_push(entity: NanitCameraEntity) -> None:
    entity._cloud_push_at = time.monotonic() - camera_module._CLOUD_PUSH_LIFETIME - 1


async def test_cooldown_end_forgets_a_cloud_push_that_ran_out(hass: HomeAssistant) -> None:
    """The camera answers a stop for a push it isn't making very late."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    _age_cloud_push(entity)
    local.cooldown_until = 0.0
    entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    camera.async_stop_streaming.assert_not_awaited()
    assert entity._cloud_push_url is None


async def test_local_start_skips_the_stop_for_a_cloud_push_that_ran_out(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    _age_cloud_push(entity)
    local.cooldown_until = 0.0
    local.channel.wait_for_publish = AsyncMock(return_value=True)
    assert await entity._async_local_start() is True
    camera.async_stop_streaming.assert_not_awaited()


async def test_removal_forgets_a_cloud_push_that_ran_out(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    entity.entity_id = "camera.nursery"
    _age_cloud_push(entity)
    await entity.async_will_remove_from_hass()
    camera.async_stop_streaming.assert_not_awaited()


async def test_declined_keepalive_for_our_push_keeps_it_current(hass: HomeAssistant) -> None:
    """A watched push renewed only by declined keepalives is still live."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    entity._cloud_push_at = time.monotonic() - camera_module._CLOUD_PUSH_LIFETIME + 5
    camera.async_start_streaming = AsyncMock(return_value=STREAM_LIMIT_STATUS)
    assert await entity._async_start_streaming_safe("rtmps://cloud/url")
    entity._cloud_push_at -= 10  # would have run out without the renewal
    assert entity._live_cloud_push_url() == "rtmps://cloud/url"


async def test_a_403_does_not_bring_back_a_push_that_ran_out(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    _age_cloud_push(entity)
    camera.async_start_streaming = AsyncMock(return_value=STREAM_LIMIT_STATUS)
    assert await entity._async_start_streaming_safe("rtmps://cloud/url")
    assert entity._live_cloud_push_url() is None


async def test_first_403_for_a_fresh_cloud_url_renews_our_push(hass: HomeAssistant) -> None:
    """A fresh URL is declined before it becomes the cached one, and still counts."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    entity._cloud_push_at = time.monotonic() - camera_module._CLOUD_PUSH_LIFETIME + 5
    camera.async_start_streaming = AsyncMock(return_value=STREAM_LIMIT_STATUS)
    assert await entity._async_start_streaming_safe("rtmps://cloud/fresh")
    entity._cloud_push_at -= 10  # would have run out without the renewal
    assert entity._live_cloud_push_url() == "rtmps://cloud/url"


async def test_only_a_403_renews_our_push(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    entity._cloud_push_at = time.monotonic() - camera_module._CLOUD_PUSH_LIFETIME + 5
    camera.async_start_streaming = AsyncMock(return_value=500)
    assert await entity._async_start_streaming_safe("rtmps://cloud/url")
    entity._cloud_push_at -= 10
    assert entity._live_cloud_push_url() is None


async def test_keepalives_after_a_declined_rotation_keep_our_push_current(
    hass: HomeAssistant,
) -> None:
    """A rotation declined while our push is live moves the cache, not the push.

    Keepalives then send the new URL, and their 403s must still count for the
    push the camera kept, or a long view forgets it and #190 comes back.
    """
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    entity.stream = _watched_stream()
    entity._stream_source_started_at = time.monotonic()
    camera.async_get_stream_rtmps_url = AsyncMock(return_value="rtmps://cloud/rotated")
    camera.async_start_streaming = AsyncMock(return_value=STREAM_LIMIT_STATUS)
    await entity._async_refresh_stream_source("test")
    assert entity._cached_stream_source == "rtmps://cloud/rotated"
    assert entity._cloud_push_url == "rtmps://cloud/url"

    entity._cloud_push_at = time.monotonic() - camera_module._CLOUD_PUSH_LIFETIME + 5
    assert await entity._async_start_streaming_safe("rtmps://cloud/rotated")
    entity._cloud_push_at -= 10
    assert entity._live_cloud_push_url() == "rtmps://cloud/url"
    entity._cancel_stream_timers()


async def test_403_after_a_lost_answer_is_recorded(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A start accepted with its answer lost makes the retry's 403 come from our push."""
    monkeypatch.setattr(camera_module, "_STREAM_RETRY_DELAY", 0.0)
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    camera.async_start_streaming = AsyncMock(
        side_effect=[NanitRequestTimeout("PUT_STREAMING", 7, 3.0), STREAM_LIMIT_STATUS]
    )
    assert await entity._async_start_streaming_safe("rtmps://cloud/url", reconnect_on_failure=False)
    assert entity._live_cloud_push_url() == "rtmps://cloud/url"


async def test_403_after_an_unreachable_camera_is_not_recorded(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Nothing reached the camera, so the 403 is someone else holding the slot."""
    monkeypatch.setattr(camera_module, "_STREAM_RETRY_DELAY", 0.0)
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    camera.async_start_streaming = AsyncMock(
        side_effect=[NanitCameraUnavailable("down"), STREAM_LIMIT_STATUS]
    )
    assert await entity._async_start_streaming_safe("rtmps://cloud/url", reconnect_on_failure=False)
    assert entity._live_cloud_push_url() is None


async def test_local_403_does_not_renew_the_cloud_push(hass: HomeAssistant, source_ip: Any) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    entity._cloud_push_at = time.monotonic() - camera_module._CLOUD_PUSH_LIFETIME + 5
    camera.async_start_streaming = AsyncMock(return_value=STREAM_LIMIT_STATUS)
    assert await entity._async_start_streaming_safe(
        "rtmps://192.168.1.10:1935/nanit/key", local=True
    )
    entity._cloud_push_at -= 10
    assert entity._live_cloud_push_url() is None


async def test_403_after_a_dropped_session_is_recorded(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The request may have reached the camera, and a push outlives its session."""
    monkeypatch.setattr(camera_module, "_STREAM_RETRY_DELAY", 0.0)
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    camera.async_start_streaming = AsyncMock(
        side_effect=[NanitTransportError("session dropped"), STREAM_LIMIT_STATUS]
    )
    assert await entity._async_start_streaming_safe("rtmps://cloud/url", reconnect_on_failure=False)
    assert entity._live_cloud_push_url() == "rtmps://cloud/url"


async def test_a_possible_push_counts_through_later_failures(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A push started by the first attempt survives a later attempt that never got out."""
    monkeypatch.setattr(camera_module, "_STREAM_RETRY_DELAY", 0.0)
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    camera.async_start_streaming = AsyncMock(
        side_effect=[
            NanitRequestTimeout("PUT_STREAMING", 7, 3.0),
            NanitCameraUnavailable("down"),
            STREAM_LIMIT_STATUS,
        ]
    )
    assert await entity._async_start_streaming_safe("rtmps://cloud/url", reconnect_on_failure=False)
    assert entity._live_cloud_push_url() == "rtmps://cloud/url"


# ----------------------------------------------------------------------
# stream_route (the card reloads its player on a fallback)
# ----------------------------------------------------------------------


async def test_stream_route_follows_the_mode(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    assert entity.extra_state_attributes == {"stream_route": "local"}
    local.start_cooldown("test")
    assert entity.extra_state_attributes == {"stream_route": "cloud"}
    local.end_cooldown()
    assert entity.extra_state_attributes == {"stream_route": "local"}


def test_stream_route_is_cloud_without_local_streaming() -> None:
    entity = NanitCameraEntity(_push_coordinator(_camera_state()), MagicMock(uid="cam_1"))
    assert entity.extra_state_attributes == {"stream_route": "cloud"}


async def test_fallback_and_cooldown_end_publish_the_route(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    entity.entity_id = "camera.nursery"
    entity.platform = MagicMock()
    with patch.object(NanitCameraEntity, "async_write_ha_state") as write:
        entity._fall_back_to_cloud("test")
        assert write.call_count == 1
        assert entity.extra_state_attributes == {"stream_route": "cloud"}
        local.cooldown_until = 0.0
        entity._handle_local_cooldown_end()
        assert write.call_count == 2
        assert entity.extra_state_attributes == {"stream_route": "local"}


async def test_route_is_not_written_before_the_entity_is_added(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    with patch.object(NanitCameraEntity, "async_write_ha_state") as write:
        entity._fall_back_to_cloud("test")
    write.assert_not_called()


async def test_route_is_not_written_without_a_platform(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    entity.entity_id = "camera.nursery"
    entity.platform = None
    with patch.object(NanitCameraEntity, "async_write_ha_state") as write:
        entity._fall_back_to_cloud("test")
    write.assert_not_called()


async def test_a_pause_publishes_the_route_of_every_camera(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    local_a = owner.camera("cam_1")
    local_b = owner.camera("cam_2")
    entity_a, _ = _entity(hass, local_a)
    entity_b, _ = _entity(hass, local_b)
    entity_a.entity_id, entity_b.entity_id = "camera.a", "camera.b"
    entity_a.platform = entity_b.platform = MagicMock()
    written: list[str] = []
    with patch.object(
        NanitCameraEntity,
        "async_write_ha_state",
        autospec=True,
        side_effect=lambda self: written.append(self.entity_id),
    ):
        owner.record_strike("192.168.1.10")
        owner.record_strike("192.168.1.10")
    assert owner.paused
    assert "camera.b" in written
    assert entity_b.extra_state_attributes == {"stream_route": "cloud"}


async def test_a_removed_entity_is_not_written_on_a_pause(hass: HomeAssistant) -> None:
    owner = _local_entry(hass, _entry(hass))
    local = owner.camera("cam_1")
    entity, _camera = _entity(hass, local)
    entity.entity_id = "camera.nursery"
    entity.platform = MagicMock()
    await entity.async_will_remove_from_hass()
    with patch.object(NanitCameraEntity, "async_write_ha_state") as write:
        owner.record_strike("192.168.1.10")
        owner.record_strike("192.168.1.10")
    assert owner.paused
    write.assert_not_called()


# ----------------------------------------------------------------------
# WebRTC only on the local route (go2rtc panics on the cloud stream)
# ----------------------------------------------------------------------


class _FakeGo2rtc:
    """A WebRTC provider whose register and unregister wait like go2rtc's REST calls."""

    def __init__(self) -> None:
        self.rest = asyncio.Event()
        self.rest.set()
        self.registered = 0
        self.unregistered = 0
        self.sources: list[str | None] = []

    async def async_register_camera(self, camera: Any) -> None:
        self.registered += 1
        await self.rest.wait()

    async def async_unregister_camera(self, camera: Any) -> None:
        self.unregistered += 1
        await self.rest.wait()

    async def async_handle_async_webrtc_offer(self, camera: Any, *_args: Any) -> None:
        self.sources.append(await camera.stream_source())


def _routed_entity(hass: HomeAssistant) -> tuple:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    entity.entity_id = "camera.nursery"
    entity.platform = MagicMock()
    entity._provider_route = entity._settled_route = entity._published_route = "local"
    return entity, local


def _offers(provider: _FakeGo2rtc) -> Any:
    """Make core's real refresh find ``provider`` for the camera."""
    return patch(
        f"{Camera.__module__}.async_get_supported_provider",
        AsyncMock(return_value=provider),
    )


async def test_cloud_route_offers_no_webrtc_provider(hass: HomeAssistant) -> None:
    entity, _local = _routed_entity(hass)
    provider = object()
    fn = AsyncMock(return_value=provider)
    entity._provider_route = "cloud"
    assert await entity._async_get_supported_webrtc_provider(fn) is None
    fn.assert_not_awaited()
    entity._provider_route = "local"
    assert await entity._async_get_supported_webrtc_provider(fn) is provider
    fn.assert_awaited_once_with(hass, entity)


async def test_route_flip_refreshes_providers_both_ways(hass: HomeAssistant) -> None:
    entity, local = _routed_entity(hass)
    events: list[tuple[str, ...]] = []

    async def base_refresh(self: Any, *, write_state: bool = True) -> None:
        # What a state write in the middle of the refresh would report.
        events.append(
            ("refresh", self._provider_route, self.extra_state_attributes["stream_route"])
        )

    with (
        patch.object(Camera, "async_refresh_providers", autospec=True, side_effect=base_refresh),
        patch.object(
            NanitCameraEntity,
            "async_write_ha_state",
            autospec=True,
            side_effect=lambda self: events.append(
                ("write", self.extra_state_attributes["stream_route"])
            ),
        ),
    ):
        entity._fall_back_to_cloud("test")
        await hass.async_block_till_done()
        # Cloud is published at once, since the provider is already detached.
        assert events[0] == ("write", "cloud")
        assert ("refresh", "cloud", "cloud") in events
        events.clear()

        local.cooldown_until = 0.0
        entity._handle_local_cooldown_end()
        await hass.async_block_till_done()
        # Local only once the provider has been picked for it.
        assert events[0] == ("refresh", "local", "cloud")
        assert ("write", "local") in events
    assert entity._published_route == entity._settled_route == "local"


async def test_flip_to_cloud_detaches_the_provider_before_its_unregister(
    hass: HomeAssistant,
) -> None:
    entity, _local = _routed_entity(hass)
    provider = _FakeGo2rtc()
    provider.rest.clear()
    entity._webrtc_provider = provider
    with _offers(provider), patch.object(NanitCameraEntity, "async_write_ha_state"):
        entity._fall_back_to_cloud("test")
        await asyncio.sleep(0)
        assert provider.unregistered == 1
        # A player whose session the unregister just closed offers again.
        with pytest.raises(HomeAssistantError):
            await entity.async_handle_async_webrtc_offer("sdp", "s1", lambda _m: None)
        provider.rest.set()
        await hass.async_block_till_done()
    assert provider.sources == []
    assert entity._webrtc_provider is None
    assert entity.extra_state_attributes == {"stream_route": "cloud"}


async def test_capabilities_drop_webrtc_on_cloud_and_regain_it_on_local(
    hass: HomeAssistant,
) -> None:
    entity, local = _routed_entity(hass)
    provider = _FakeGo2rtc()
    entity._webrtc_provider = provider
    with _offers(provider), patch.object(NanitCameraEntity, "async_write_ha_state"):
        assert StreamType.WEB_RTC in entity.camera_capabilities.frontend_stream_types
        entity._fall_back_to_cloud("test")
        assert entity.camera_capabilities.frontend_stream_types == {StreamType.HLS}
        await hass.async_block_till_done()
        assert provider.unregistered == 1
        assert entity.camera_capabilities.frontend_stream_types == {StreamType.HLS}

        local.cooldown_until = 0.0
        entity._handle_local_cooldown_end()
        await hass.async_block_till_done()
    assert provider.registered == 1
    assert StreamType.WEB_RTC in entity.camera_capabilities.frontend_stream_types


async def test_a_trial_takes_webrtc_off_before_the_route_goes_back_to_cloud(
    hass: HomeAssistant,
) -> None:
    # A provider registered while the cooldown had lapsed (a host suspend),
    # then a watched stream starts a trial: the route is cloud again.
    entity, _local = _routed_entity(hass)
    provider = _FakeGo2rtc()
    entity._webrtc_provider = provider
    with (
        _offers(provider),
        patch.object(NanitCameraEntity, "async_write_ha_state"),
        patch.object(NanitCameraEntity, "_async_local_trial", AsyncMock()),
    ):
        entity._start_local_trial()
        assert entity._webrtc_provider is None
        assert entity.camera_capabilities.frontend_stream_types == {StreamType.HLS}
        await hass.async_block_till_done()
    assert provider.unregistered == 1
    assert provider.sources == []
    assert entity.extra_state_attributes == {"stream_route": "cloud"}


async def test_a_trial_registers_the_provider_before_it_publishes_local(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local, entity, _camera, stream = _watched_on_cloud(hass)
    entity.entity_id = "camera.nursery"
    entity.platform = MagicMock()
    entity._provider_route = entity._settled_route = entity._published_route = "cloud"
    provider = _FakeGo2rtc()
    release = asyncio.Event()
    published: list[tuple[str, bool]] = []

    async def wait(_timeout: float) -> bool:
        await release.wait()
        local.channel.publish_started(1, "192.168.1.107", lambda: None)
        return True

    local.channel.wait_for_publish = AsyncMock(side_effect=wait)
    with (
        _offers(provider),
        patch.object(
            NanitCameraEntity,
            "async_write_ha_state",
            autospec=True,
            side_effect=lambda self: published.append(
                (self.extra_state_attributes["stream_route"], self._webrtc_provider is not None)
            ),
        ),
    ):
        entity._handle_local_cooldown_end()
        await asyncio.sleep(0.01)
        assert entity._local_trial_running()
        # go2rtc registering during the trial (core refresh) gets nothing.
        await entity.async_refresh_providers()
        assert entity._webrtc_provider is None
        assert provider.registered == 0
        release.set()
        await hass.async_block_till_done()
        await entity.async_handle_async_webrtc_offer("sdp", "s1", lambda _m: None)
    stream.update_source.assert_called_once_with(FLV_URL)
    assert provider.registered == 1
    assert ("local", True) in published
    assert ("local", False) not in published
    assert provider.sources == [FLV_URL]


async def test_a_missed_trial_registers_no_provider(hass: HomeAssistant, source_ip: Any) -> None:
    local, entity, camera, _stream = _watched_on_cloud(hass)
    entity.entity_id = "camera.nursery"
    entity.platform = MagicMock()
    entity._provider_route = entity._settled_route = entity._published_route = "cloud"
    provider = _FakeGo2rtc()
    camera.async_start_streaming = AsyncMock(return_value=STREAM_LIMIT_STATUS)
    local.channel.wait_for_publish = AsyncMock(return_value=False)
    with _offers(provider), patch.object(NanitCameraEntity, "async_write_ha_state") as write:
        entity._handle_local_cooldown_end()
        await hass.async_block_till_done()
    assert provider.registered == 0
    assert entity._webrtc_provider is None
    assert entity._route_refresh_task is None
    assert entity.extra_state_attributes == {"stream_route": "cloud"}
    assert write.called


async def test_preload_register_reads_source_after_a_flip_to_cloud(
    hass: HomeAssistant, source_ip: Any
) -> None:
    """go2rtc's register with preload on awaits REST, then reads stream_source()."""
    entity, local = _routed_entity(hass)
    local.start_cooldown("test")
    entity._provider_route = entity._settled_route = entity._published_route = "cloud"

    class _Preload(_FakeGo2rtc):
        async def async_register_camera(self, camera: Any) -> None:
            self.registered += 1
            await self.rest.wait()  # prefs + preload.list()
            self.sources.append(await camera.stream_source())

    provider = _Preload()
    provider.rest.clear()
    with _offers(provider), patch.object(NanitCameraEntity, "async_write_ha_state"):
        local.cooldown_until = 0.0
        entity._handle_local_cooldown_end()
        await asyncio.sleep(0)
        assert provider.registered == 1
        entity._fall_back_to_cloud("test")
        # An HLS view asking in the meantime is another task and gets the cloud.
        hls_source = await entity.stream_source()
        provider.rest.set()
        await hass.async_block_till_done()
    assert provider.sources == [None], provider.sources
    assert hls_source == "rtmps://cloud/url"
    assert entity._webrtc_provider is None


async def test_a_register_on_the_local_route_is_handed_the_local_url(
    hass: HomeAssistant, source_ip: Any
) -> None:
    """Only a register that finds the route on cloud is refused a source."""
    entity, _local = _routed_entity(hass)
    sources: list[str | None] = []

    class _Preload(_FakeGo2rtc):
        async def async_register_camera(self, camera: Any) -> None:
            self.registered += 1
            sources.append(await camera.stream_source())

    provider = _Preload()

    async def supported(_hass: HomeAssistant, camera: Any) -> _Preload:
        # Core reads the source while it picks a provider, in the same task.
        sources.append(await camera.stream_source())
        return provider

    with (
        patch(f"{Camera.__module__}.async_get_supported_provider", side_effect=supported),
        patch.object(NanitCameraEntity, "async_write_ha_state"),
    ):
        await entity.async_refresh_providers()
        await hass.async_block_till_done()
    assert sources == [FLV_URL, FLV_URL]
    assert entity._webrtc_provider is provider
    assert entity._local_register_task is None


async def test_provider_is_refused_on_the_cloud_route(hass: HomeAssistant) -> None:
    entity, local = _routed_entity(hass)
    local.start_cooldown("test")
    provider = _FakeGo2rtc()
    with _offers(provider), patch.object(NanitCameraEntity, "async_write_ha_state"):
        # As core does when go2rtc registers its provider after the camera.
        await entity.async_refresh_providers()
    assert provider.registered == 0
    assert entity._webrtc_provider is None
    assert entity.extra_state_attributes == {"stream_route": "cloud"}


async def test_route_flip_during_a_refresh_refreshes_again(hass: HomeAssistant) -> None:
    entity, local = _routed_entity(hass)
    routes: list[str | None] = []
    gate = asyncio.Event()

    async def base_refresh(self: Any, *, write_state: bool = True) -> None:
        routes.append(self._provider_route)
        if len(routes) == 1:
            await gate.wait()

    with (
        patch.object(Camera, "async_refresh_providers", autospec=True, side_effect=base_refresh),
        patch.object(NanitCameraEntity, "async_write_ha_state"),
    ):
        entity._fall_back_to_cloud("test")
        await asyncio.sleep(0)
        assert routes == ["cloud"]
        # Back to local while the cloud refresh is still running.
        local.cooldown_until = 0.0
        entity._handle_local_cooldown_end()
        gate.set()
        await hass.async_block_till_done()
    assert routes == ["cloud", "local"]
    assert entity._published_route == entity._settled_route == "local"


async def test_flip_to_cloud_during_a_register_drops_the_new_provider(
    hass: HomeAssistant,
) -> None:
    entity, local = _routed_entity(hass)
    local.start_cooldown("test")
    entity._provider_route = entity._settled_route = entity._published_route = "cloud"
    provider = _FakeGo2rtc()
    provider.rest.clear()
    published: list[str] = []
    with (
        _offers(provider),
        patch.object(
            NanitCameraEntity,
            "async_write_ha_state",
            autospec=True,
            side_effect=lambda self: published.append(self.extra_state_attributes["stream_route"]),
        ),
    ):
        local.cooldown_until = 0.0
        entity._handle_local_cooldown_end()
        await asyncio.sleep(0)
        assert provider.registered == 1
        # Back to cloud before the register returns.
        entity._fall_back_to_cloud("test")
        provider.rest.set()
        await asyncio.sleep(0)
        # Taken off again as soon as the register returns, not a refresh later.
        assert entity._webrtc_provider is None
        await hass.async_block_till_done()
    assert "local" not in published
    assert entity._webrtc_provider is None
    assert provider.unregistered == 1
    assert entity.extra_state_attributes == {"stream_route": "cloud"}


async def test_removal_unregisters_a_provider_registered_during_it(
    hass: HomeAssistant,
) -> None:
    entity, local = _routed_entity(hass)
    local.start_cooldown("test")
    entity._provider_route = entity._settled_route = entity._published_route = "cloud"
    provider = _FakeGo2rtc()
    provider.rest.clear()
    with _offers(provider), patch.object(NanitCameraEntity, "async_write_ha_state"):
        local.cooldown_until = 0.0
        entity._handle_local_cooldown_end()
        await asyncio.sleep(0)
        assert provider.registered == 1
        removal = hass.async_create_task(entity.async_will_remove_from_hass())
        await asyncio.sleep(0)
        provider.rest.set()
        await removal
        await hass.async_block_till_done()
    assert provider.unregistered == 1
    assert entity._webrtc_provider is None


async def test_provider_detached_in_a_core_refresh_is_still_unregistered(
    hass: HomeAssistant,
) -> None:
    entity, local = _routed_entity(hass)
    local.start_cooldown("test")
    entity._provider_route = entity._settled_route = entity._published_route = "cloud"
    provider = _FakeGo2rtc()
    provider.rest.clear()
    with _offers(provider), patch.object(NanitCameraEntity, "async_write_ha_state"):
        # The cooldown lapsed by the clock before its timer (a host suspend),
        # and core refreshes the providers, e.g. for a new provider.
        local.cooldown_until = 0.0
        refresh = hass.async_create_task(entity.async_refresh_providers())
        await asyncio.sleep(0)
        assert provider.registered == 1
        entity._fall_back_to_cloud("test")
        provider.rest.set()
        await refresh
        await hass.async_block_till_done()
    assert provider.unregistered == 1
    assert not entity._detached_providers
    assert entity._webrtc_provider is None


async def test_removal_retells_a_provider_whose_unregister_was_cut_off(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(camera_module, "_PROVIDER_REFRESH_WAIT", 0.05)
    entity, _local = _routed_entity(hass)

    class _HangsOnce(_FakeGo2rtc):
        async def async_unregister_camera(self, camera: Any) -> None:
            self.unregistered += 1
            if self.unregistered == 1:
                await asyncio.Event().wait()

    provider = _HangsOnce()
    entity._webrtc_provider = provider
    with _offers(provider), patch.object(NanitCameraEntity, "async_write_ha_state"):
        entity._fall_back_to_cloud("test")
        await asyncio.sleep(0)
        assert provider.unregistered == 1
        task = entity._route_refresh_task
        # The first unregister hangs past removal's wait and is cancelled.
        await entity.async_will_remove_from_hass()
        await asyncio.sleep(0)
        assert task is not None and task.cancelled()
    assert provider.unregistered == 2
    assert not entity._detached_providers


async def test_an_error_in_the_route_task_is_logged_and_a_later_flip_retries(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    entity, local = _routed_entity(hass)
    local.start_cooldown("test")
    entity._provider_route = entity._settled_route = entity._published_route = "cloud"
    calls = 0

    async def base_refresh(self: Any, *, write_state: bool = True) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("register blew up")

    with (
        patch.object(Camera, "async_refresh_providers", autospec=True, side_effect=base_refresh),
        patch.object(NanitCameraEntity, "async_write_ha_state"),
    ):
        local.cooldown_until = 0.0
        entity._handle_local_cooldown_end()
        await hass.async_block_till_done()
        assert "Error updating the WebRTC provider" in caplog.text
        assert entity.extra_state_attributes == {"stream_route": "cloud"}
        entity._write_route_state()
        await hass.async_block_till_done()
    assert calls == 2
    assert entity._published_route == entity._settled_route == "local"


async def test_a_provider_found_later_on_local_is_written(hass: HomeAssistant) -> None:
    entity, _local = _routed_entity(hass)
    provider = _FakeGo2rtc()
    with _offers(provider), patch.object(NanitCameraEntity, "async_write_ha_state") as write:
        # go2rtc loading after the camera: core refreshes, the route is unchanged.
        await entity.async_refresh_providers()
    assert entity._webrtc_provider is provider
    write.assert_called_once()


async def test_a_removed_entity_starts_no_route_task(hass: HomeAssistant) -> None:
    entity, _local = _routed_entity(hass)
    entity._removed = True
    with patch.object(NanitCameraEntity, "async_write_ha_state"):
        entity._fall_back_to_cloud("test")
    assert entity._route_refresh_task is None


async def test_removal_does_not_wait_forever_for_a_refresh_core_started(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(camera_module, "_PROVIDER_REFRESH_WAIT", 0.05)
    entity, _local = _routed_entity(hass)

    async def base_refresh(self: Any, *, write_state: bool = True) -> None:
        await asyncio.Event().wait()

    with (
        patch.object(Camera, "async_refresh_providers", autospec=True, side_effect=base_refresh),
        patch.object(NanitCameraEntity, "async_write_ha_state"),
    ):
        refresh = hass.async_create_task(entity.async_refresh_providers())
        await asyncio.sleep(0)
        assert entity._provider_lock.locked()
        async with asyncio.timeout(2):
            await entity.async_will_remove_from_hass()
        refresh.cancel()


async def test_a_provider_left_detached_is_told_on_the_next_route_write(
    hass: HomeAssistant,
) -> None:
    entity, _local = _routed_entity(hass)
    provider = _FakeGo2rtc()
    # Left over with the route settled and no task running.
    entity._detached_providers.append(provider)
    with patch.object(NanitCameraEntity, "async_write_ha_state"):
        entity._write_route_state()
        await hass.async_block_till_done()
    assert provider.unregistered == 1
    assert not entity._detached_providers


class _OldGo2rtc:
    """A provider as HA before 2026.8 has it: sessions, but no unregister hook."""

    def __init__(self, *sessions: str) -> None:
        self.sessions = set(sessions)
        self.closed: list[str] = []

    def async_close_session(self, session_id: str) -> None:
        self.sessions.remove(session_id)  # KeyError for an unknown id, as core's pop
        self.closed.append(session_id)


class _Go2rtcEarly2026Eight(_OldGo2rtc):
    """HA 2026.8.0 to 2026.8.2: the hook exists but leaves sessions open."""

    async def async_unregister_camera(self, camera: Any) -> None:
        return None


@pytest.mark.parametrize("provider_class", [_OldGo2rtc, _Go2rtcEarly2026Eight])
async def test_a_session_opened_on_local_is_closed_after_a_flip_to_cloud(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, provider_class: type
) -> None:
    entity, _local = _routed_entity(hass)
    provider = provider_class("sid-1", "sid-2", "sid-3")
    entity._webrtc_provider = provider
    with _offers(provider), patch.object(NanitCameraEntity, "async_write_ha_state"):
        entity._fall_back_to_cloud("test")
        # Before the route task has run.
        entity.close_webrtc_session("sid-1")
        await hass.async_block_till_done()
    assert not entity._detached_providers
    assert "Error unregistering" not in caplog.text
    assert entity._webrtc_provider is None
    entity.close_webrtc_session("sid-2")
    entity.close_webrtc_session("unknown")
    assert provider.closed == ["sid-1", "sid-2"]
    # Back on local the same provider is attached again and core closes for it.
    entity._webrtc_provider = provider
    entity.close_webrtc_session("sid-3")
    assert provider.closed == ["sid-1", "sid-2", "sid-3"]


async def test_a_session_on_a_replaced_provider_is_still_closed(hass: HomeAssistant) -> None:
    entity, _local = _routed_entity(hass)
    old = _OldGo2rtc("sid-1")
    entity._webrtc_provider = old
    with _offers(old), patch.object(NanitCameraEntity, "async_write_ha_state"):
        entity._fall_back_to_cloud("test")
        await hass.async_block_till_done()
    # go2rtc reloaded while on cloud, and the new instance is attached on local.
    entity._webrtc_provider = _OldGo2rtc()
    entity.close_webrtc_session("sid-1")
    assert old.closed == ["sid-1"]


async def test_a_session_is_closed_after_removal_before_ha_2026_8(hass: HomeAssistant) -> None:
    """Core has no removal hook here, so the provider is still set when we detach."""
    entity, _local = _routed_entity(hass)
    provider = _OldGo2rtc("sid-1")
    entity._webrtc_provider = provider
    with patch.object(NanitCameraEntity, "async_write_ha_state"):
        await entity.async_will_remove_from_hass()
    entity.close_webrtc_session("sid-1")
    assert provider.closed == ["sid-1"]


async def test_a_failing_provider_does_not_stop_the_closes(hass: HomeAssistant) -> None:
    entity, _local = _routed_entity(hass)
    broken = MagicMock()
    broken.async_close_session.side_effect = RuntimeError("boom")
    good = _OldGo2rtc("sid-1")
    entity._detach(broken)
    entity._detach(good)
    entity.close_webrtc_session("sid-1")
    assert good.closed == ["sid-1"]


async def test_unchanged_route_is_written_without_a_refresh(hass: HomeAssistant) -> None:
    entity, _local = _routed_entity(hass)
    with (
        patch.object(Camera, "async_refresh_providers", autospec=True) as base,
        patch.object(NanitCameraEntity, "async_write_ha_state") as write,
    ):
        entity._write_route_state()
        await hass.async_block_till_done()
    base.assert_not_called()
    write.assert_called_once()


# ----------------------------------------------------------------------
# Idle stop of the local push
# ----------------------------------------------------------------------

LOCAL_PUSH = "rtmps://192.168.1.10:1935/nanit/key"


def _publishing_entity(hass: HomeAssistant) -> tuple:
    """An entity whose camera is pushing to the receiver, read by one viewer."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    entity._local_push_url = LOCAL_PUSH
    local.channel.publish_started(1, "192.168.1.107", lambda: None)
    camera.async_stop_streaming = AsyncMock(return_value=200)
    sub = local.channel.subscribe()
    return entity, camera, local, sub


async def _idle_for(hass: HomeAssistant, seconds: float) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


async def test_the_local_push_stops_a_while_after_the_last_viewer(hass: HomeAssistant) -> None:
    entity, camera, local, sub = _publishing_entity(hass)
    local.channel.unsubscribe(sub)
    await _idle_for(hass, camera_module._LOCAL_IDLE_STOP_AFTER - 5)
    camera.async_stop_streaming.assert_not_awaited()
    await _idle_for(hass, camera_module._LOCAL_IDLE_STOP_AFTER + 1)
    camera.async_stop_streaming.assert_awaited_once_with(
        rtmps_url=LOCAL_PUSH, reconnect_on_failure=False
    )
    assert entity._local_push_url is None


async def test_a_viewer_coming_back_keeps_the_local_push(hass: HomeAssistant) -> None:
    _, camera, local, sub = _publishing_entity(hass)
    local.channel.unsubscribe(sub)
    await _idle_for(hass, 10)
    local.channel.subscribe()
    await _idle_for(hass, camera_module._LOCAL_IDLE_STOP_AFTER + 1)
    camera.async_stop_streaming.assert_not_awaited()


async def test_no_stop_when_the_camera_is_not_publishing(hass: HomeAssistant) -> None:
    """A stop for a push the camera isn't making is answered late and could end the next one."""
    _, camera, local, sub = _publishing_entity(hass)
    local.channel.unsubscribe(sub)
    local.channel.publish_ended(1)
    await _idle_for(hass, camera_module._LOCAL_IDLE_STOP_AFTER + 1)
    camera.async_stop_streaming.assert_not_awaited()


async def test_a_failed_idle_stop_is_tried_again(hass: HomeAssistant) -> None:
    entity, camera, local, sub = _publishing_entity(hass)
    camera.async_stop_streaming = AsyncMock(return_value=500)
    local.channel.unsubscribe(sub)
    await _idle_for(hass, camera_module._LOCAL_IDLE_STOP_AFTER + 1)
    camera.async_stop_streaming.assert_awaited_once()
    assert entity._local_push_url == LOCAL_PUSH
    await _idle_for(hass, 2 * camera_module._LOCAL_IDLE_STOP_AFTER + 2)
    assert camera.async_stop_streaming.await_count == 2


async def test_an_ignored_stop_is_checked_again(hass: HomeAssistant, source_ip: Any) -> None:
    """A stop answered 200 while the camera keeps pushing gets another go."""
    _, camera, local, sub = _publishing_entity(hass)
    local.channel.unsubscribe(sub)
    await _idle_for(hass, camera_module._LOCAL_IDLE_STOP_AFTER + 1)
    await _idle_for(hass, 2 * camera_module._LOCAL_IDLE_STOP_AFTER + 2)
    assert camera.async_stop_streaming.await_count == 2
    # The second stop names the receiver's URL, since the record was cleared.
    expected, _host = await local.async_publish_url()
    assert expected != LOCAL_PUSH
    assert camera.async_stop_streaming.await_args.kwargs["rtmps_url"] == expected


async def test_removal_cancels_the_idle_stop(hass: HomeAssistant) -> None:
    entity, camera, local, sub = _publishing_entity(hass)
    local.channel.unsubscribe(sub)
    assert entity._cancel_local_idle_timer is not None
    entity.entity_id = "camera.nursery"
    await entity.async_will_remove_from_hass()
    assert entity._cancel_local_idle_timer is None
    camera.async_stop_streaming.reset_mock()
    await _idle_for(hass, camera_module._LOCAL_IDLE_STOP_AFTER + 1)
    camera.async_stop_streaming.assert_not_awaited()


async def test_a_push_nobody_asked_for_is_stopped_with_the_receivers_url(
    hass: HomeAssistant, source_ip: Any
) -> None:
    """A push that outlived an HA restart has no record, so its URL is derived."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    camera.async_stop_streaming = AsyncMock(return_value=200)
    expected, _host = await local.async_publish_url()
    assert entity._local_push_url is None
    local.channel.publish_started(1, "192.168.1.107", lambda: None)
    await _idle_for(hass, camera_module._LOCAL_IDLE_STOP_AFTER + 1)
    camera.async_stop_streaming.assert_awaited_once_with(
        rtmps_url=expected, reconnect_on_failure=False
    )


async def test_a_reopen_right_after_the_idle_stop_gets_the_settle_retry(
    hass: HomeAssistant, source_ip: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The camera is still winding the push down, so its 403 isn't a busy camera."""
    monkeypatch.setattr(camera_module, "_STOP_SETTLE_DELAY", 0.0)
    entity, camera, local, sub = _publishing_entity(hass)
    local.channel.unsubscribe(sub)
    await _idle_for(hass, camera_module._LOCAL_IDLE_STOP_AFTER + 1)
    camera.async_stop_streaming.assert_awaited_once()
    local.channel.publish_ended(1)
    camera.async_start_streaming = AsyncMock(side_effect=[STREAM_LIMIT_STATUS, 200])
    local.channel.wait_for_publish = AsyncMock(return_value=True)
    assert await entity._async_local_start() is True
    assert camera.async_start_streaming.await_count == 2
    assert local.fallbacks == 0
    local.channel.close()  # ends the publisher grace timer


async def test_a_returning_viewer_cancels_the_idle_stop(hass: HomeAssistant) -> None:
    entity, _camera, local, sub = _publishing_entity(hass)
    local.channel.unsubscribe(sub)
    assert entity._cancel_local_idle_timer is not None
    local.channel.subscribe()
    assert entity._cancel_local_idle_timer is None


async def test_sleep_cancels_the_idle_stop(hass: HomeAssistant) -> None:
    entity, _, local, sub = _publishing_entity(hass)
    with patch.object(NanitCameraEntity, "async_write_ha_state"):
        entity._handle_coordinator_update()  # remember "on"
        local.channel.unsubscribe(sub)
        assert entity._cancel_local_idle_timer is not None
        entity.coordinator.data = _camera_state(sleep_mode=True)
        entity._handle_coordinator_update()
    assert entity._cancel_local_idle_timer is None


async def test_a_derived_stop_is_sent_only_twice(hass: HomeAssistant, source_ip: Any) -> None:
    """A derived URL may name nothing, so it isn't retried forever, even across reconnects."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    camera.async_stop_streaming = AsyncMock(return_value=200)
    local.channel.publish_started(1, "192.168.1.107", lambda: None)
    step = camera_module._LOCAL_IDLE_STOP_AFTER
    for delay in (step, 2 * step, 4 * step):
        await _idle_for(hass, delay + 1)
    assert camera.async_stop_streaming.await_count == 2
    assert entity._cancel_local_idle_timer is None
    # The camera reconnects the same unread push: still no more stops.
    local.channel.publish_ended(1)
    local.channel.publish_started(2, "192.168.1.107", lambda: None)
    await _idle_for(hass, step + 1)
    assert camera.async_stop_streaming.await_count == 2


async def test_failed_derived_sends_do_not_spend_the_budget(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    _entity_unused, camera = _entity(hass, local)
    camera.async_stop_streaming = AsyncMock(
        side_effect=[ConnectionError(), ConnectionError(), 200, 200]
    )
    local.channel.publish_started(1, "192.168.1.107", lambda: None)
    step = camera_module._LOCAL_IDLE_STOP_AFTER
    for delay in (step, 2 * step, 4 * step, 8 * step):
        await _idle_for(hass, delay + 1)
    assert camera.async_stop_streaming.await_count == 4


async def test_a_recorded_push_resets_the_derived_budget(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    camera.async_stop_streaming = AsyncMock(return_value=200)
    local.channel.publish_started(1, "192.168.1.107", lambda: None)
    step = camera_module._LOCAL_IDLE_STOP_AFTER
    for delay in (step, 2 * step):
        await _idle_for(hass, delay + 1)
    assert entity._derived_stop_attempts == 2
    entity._record_push(LOCAL_PUSH, 200, local=True)
    assert entity._derived_stop_attempts == 0


async def test_a_republish_replaces_a_long_recheck(hass: HomeAssistant) -> None:
    entity, camera, local, sub = _publishing_entity(hass)
    camera.async_stop_streaming = AsyncMock(return_value=500)
    local.channel.unsubscribe(sub)
    step = camera_module._LOCAL_IDLE_STOP_AFTER
    for delay in (step, 2 * step):
        await _idle_for(hass, delay + 1)
    assert camera.async_stop_streaming.await_count == 2
    assert entity._local_idle_delay == 4 * step
    local.channel.publish_ended(1)
    local.channel.publish_started(2, "192.168.1.107", lambda: None)
    await _idle_for(hass, step + 1)
    assert camera.async_stop_streaming.await_count == 3


async def test_a_rename_during_a_cooldown_keeps_its_end(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    local.start_cooldown("test")
    entity._schedule_local_cooldown_end(max(0.0, local.cooldown_until - time.monotonic()))
    entity.entity_id = "camera.nursery"
    await entity.async_will_remove_from_hass()
    assert entity._cancel_local_cooldown_timer is None
    with (
        patch("custom_components.nanit.camera.NanitEntity.async_added_to_hass", AsyncMock()),
        patch("custom_components.nanit.camera.async_attach_to_camera_stream"),
    ):
        await entity.async_added_to_hass()
    assert entity._cancel_local_cooldown_timer is not None


async def test_the_recheck_backs_off(hass: HomeAssistant) -> None:
    entity, camera, local, sub = _publishing_entity(hass)
    camera.async_stop_streaming = AsyncMock(return_value=500)
    local.channel.unsubscribe(sub)
    await _idle_for(hass, camera_module._LOCAL_IDLE_STOP_AFTER + 1)
    assert entity._local_idle_delay == 2 * camera_module._LOCAL_IDLE_STOP_AFTER
    local.channel.subscribe()
    assert entity._local_idle_delay == camera_module._LOCAL_IDLE_STOP_AFTER


async def test_removal_waits_for_an_idle_stop_in_flight(hass: HomeAssistant) -> None:
    """No second stop for a push the camera is already ending."""
    entity, camera, local, sub = _publishing_entity(hass)
    release = asyncio.Event()

    async def slow_stop(**_kw: Any) -> int:
        await release.wait()
        return 200

    camera.async_stop_streaming = AsyncMock(side_effect=slow_stop)
    local.channel.unsubscribe(sub)
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=camera_module._LOCAL_IDLE_STOP_AFTER + 1)
    )
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert camera.async_stop_streaming.await_count == 1
    entity.entity_id = "camera.nursery"
    removal = asyncio.ensure_future(entity.async_will_remove_from_hass())
    await asyncio.sleep(0)
    release.set()
    await removal
    assert camera.async_stop_streaming.await_count == 1
    assert entity._cancel_local_idle_timer is None


async def test_an_unread_push_is_armed_when_the_entity_is_added(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    local.channel.publish_started(1, "192.168.1.107", lambda: None)  # before the entity exists
    entity, _camera = _entity(hass, local)
    entity.entity_id = "camera.nursery"
    assert entity._cancel_local_idle_timer is None
    with (
        patch("custom_components.nanit.camera.NanitEntity.async_added_to_hass", AsyncMock()),
        patch("custom_components.nanit.camera.async_attach_to_camera_stream"),
    ):
        await entity.async_added_to_hass()
    assert entity._cancel_local_idle_timer is not None


async def test_a_rename_keeps_local_streaming_and_the_idle_stop(
    hass: HomeAssistant, source_ip: Any
) -> None:
    """A rename removes the entity and adds the same object back."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    camera.async_stop_streaming = AsyncMock(return_value=200)
    entity.entity_id = "camera.nursery"
    await entity.async_will_remove_from_hass()
    assert local.channel.start_callback is None
    with (
        patch("custom_components.nanit.camera.NanitEntity.async_added_to_hass", AsyncMock()),
        patch("custom_components.nanit.camera.async_attach_to_camera_stream"),
    ):
        await entity.async_added_to_hass()
    assert local.channel.start_callback == entity._async_local_start
    assert local.channel.on_consumers_changed == entity._handle_local_consumers
    local.channel.publish_started(1, "192.168.1.107", lambda: None)
    await _idle_for(hass, camera_module._LOCAL_IDLE_STOP_AFTER + 1)
    camera.async_stop_streaming.assert_awaited_once()


async def test_no_stop_when_a_viewer_arrives_during_the_url_lookup(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    camera.async_stop_streaming = AsyncMock(return_value=200)
    local.channel.publish_started(1, "192.168.1.107", lambda: None)
    real_lookup = local.async_publish_url

    async def lookup_then_viewer() -> tuple[str, str]:
        result = await real_lookup()
        local.channel.subscribe()
        return result

    with patch.object(local, "async_publish_url", lookup_then_viewer):
        await _idle_for(hass, camera_module._LOCAL_IDLE_STOP_AFTER + 1)
    camera.async_stop_streaming.assert_not_awaited()
    assert entity._cancel_local_idle_timer is None


async def test_timed_out_derived_stops_spend_the_budget(
    hass: HomeAssistant, source_ip: Any
) -> None:
    """A stop for a push the camera isn't making times out, and must not repeat forever."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    camera.async_stop_streaming = AsyncMock(side_effect=TimeoutError)
    local.channel.publish_started(1, "192.168.1.107", lambda: None)
    step = camera_module._LOCAL_IDLE_STOP_AFTER
    for delay in (step, 2 * step, 4 * step, 8 * step):
        await _idle_for(hass, delay + 1)
    assert camera.async_stop_streaming.await_count == 2
    assert entity._cancel_local_idle_timer is None


async def test_a_rename_rearms_the_idle_stop_at_the_short_delay(hass: HomeAssistant) -> None:
    entity, camera, local, sub = _publishing_entity(hass)
    camera.async_stop_streaming = AsyncMock(return_value=500)
    local.channel.unsubscribe(sub)
    step = camera_module._LOCAL_IDLE_STOP_AFTER
    for delay in (step, 2 * step):
        await _idle_for(hass, delay + 1)
    assert entity._local_idle_delay == 4 * step
    entity.entity_id = "camera.nursery"
    await entity.async_will_remove_from_hass()
    with (
        patch("custom_components.nanit.camera.NanitEntity.async_added_to_hass", AsyncMock()),
        patch("custom_components.nanit.camera.async_attach_to_camera_stream"),
    ):
        await entity.async_added_to_hass()
    assert entity._local_idle_delay == step


async def test_a_reopen_right_after_a_renames_stop_gets_the_settle_retry(
    hass: HomeAssistant, source_ip: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(camera_module, "_STOP_SETTLE_DELAY", 0.0)
    entity, camera, local, _sub = _publishing_entity(hass)
    entity.entity_id = "camera.nursery"
    await entity.async_will_remove_from_hass()  # stops the live local push
    with (
        patch("custom_components.nanit.camera.NanitEntity.async_added_to_hass", AsyncMock()),
        patch("custom_components.nanit.camera.async_attach_to_camera_stream"),
    ):
        await entity.async_added_to_hass()
    local.channel.publish_ended(1)
    camera.async_start_streaming = AsyncMock(side_effect=[STREAM_LIMIT_STATUS, 200])
    local.channel.wait_for_publish = AsyncMock(return_value=True)
    assert await entity._async_local_start() is True
    assert camera.async_start_streaming.await_count == 2
    local.channel.close()


async def test_a_timeout_with_the_session_down_does_not_spend_the_budget(
    hass: HomeAssistant, source_ip: Any
) -> None:
    """The wait may have been spent reconnecting, before anything was sent."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    camera.connected = False
    camera.async_stop_streaming = AsyncMock(side_effect=TimeoutError)
    local.channel.publish_started(1, "192.168.1.107", lambda: None)
    step = camera_module._LOCAL_IDLE_STOP_AFTER
    for delay in (step, 2 * step, 4 * step):
        await _idle_for(hass, delay + 1)
    assert camera.async_stop_streaming.await_count == 3
    assert entity._derived_stop_attempts == 0


async def test_removal_cancels_a_keepalive_before_waiting_for_the_idle_stop(
    hass: HomeAssistant,
) -> None:
    """A keepalive in flight must not send while removal waits for the idle stop."""
    entity, camera, local, sub = _publishing_entity(hass)
    lookup_gate = asyncio.Event()
    stop_gate = asyncio.Event()

    async def slow_lookup() -> tuple[str, str]:
        await lookup_gate.wait()
        return LOCAL_PUSH, "192.168.1.10"

    async def slow_stop(**_kw: Any) -> int:
        await stop_gate.wait()
        return 200

    camera.async_stop_streaming = AsyncMock(side_effect=slow_stop)
    with patch.object(local, "async_publish_url", slow_lookup):
        keepalive = hass.async_create_task(entity._async_local_keepalive())
        entity._stream_keepalive_task = keepalive
        await asyncio.sleep(0)
        local.channel.unsubscribe(sub)
        async_fire_time_changed(
            hass, dt_util.utcnow() + timedelta(seconds=camera_module._LOCAL_IDLE_STOP_AFTER + 1)
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert camera.async_stop_streaming.await_count == 1
        entity.entity_id = "camera.nursery"
        removal = asyncio.ensure_future(entity.async_will_remove_from_hass())
        await asyncio.sleep(0)
        lookup_gate.set()
        for _ in range(10):
            await asyncio.sleep(0)
        stop_gate.set()
        await removal
    assert keepalive.cancelled()
    camera.async_start_streaming.assert_not_awaited()
    assert camera.async_stop_streaming.await_count == 1


async def test_source_switch_during_the_workers_retry_wait_leaves_it_stoppable(
    hass: HomeAssistant,
) -> None:
    """A real worker keeps running on the new URL, and a later stop ends it."""
    await async_setup_component(hass, "stream", {})
    calls: list[str] = []
    quit_events: list[Any] = []

    def worker(source: str, *args: Any) -> None:
        calls.append(source)
        if len(calls) == 1:
            raise StreamWorkerError("refused local read")
        quit_events.append(args[-1])
        while not args[-1].is_set():
            time.sleep(0.01)

    with (
        patch("homeassistant.components.stream.worker.stream_worker", worker),
        patch("homeassistant.components.stream._should_retry", return_value=True),
        patch("homeassistant.components.stream.KeyFrameConverter", MagicMock()),
        patch("homeassistant.components.stream.STREAM_RESTART_INCREMENT", 0.3),
    ):
        stream = Stream(
            hass, FLV_URL, {}, MagicMock(), MagicMock(preload_stream=False, orientation=1), None
        )
        stream.add_provider("hls")
        await stream.start()
        thread = stream._thread
        assert thread is not None
        try:
            async with asyncio.timeout(5):
                while stream.available:
                    await asyncio.sleep(0.01)  # the worker is in its retry wait
                NanitCameraEntity._switch_stream_source(stream, "rtmps://cloud/url")
                while len(calls) < 2:
                    await asyncio.sleep(0.01)
            assert calls == [FLV_URL, "rtmps://cloud/url"]
            assert thread.is_alive()  # the same worker carried on
            # A viewer's playlist keeps its output. Losing it answers 404 until reloaded.
            assert "hls" in stream.outputs()
            async with asyncio.timeout(5):
                await stream.stop()
            assert not thread.is_alive()
        finally:
            for event in quit_events:
                event.set()
            if hasattr(stream, "_thread_quit"):  # HA before 2026.12
                stream._fast_restart_once = False
                stream._thread_quit.set()
            elif stream._worker_control is not None:
                stream._worker_control.stop()
            await hass.async_add_executor_job(thread.join, 2)


@pytest.mark.parametrize("preload", [True, False])
async def test_discarded_stream_ends_its_worker_even_when_preloaded(
    hass: HomeAssistant, preload: bool
) -> None:
    """A reload left preloaded workers retrying the old FLV port for good (#230)."""
    await async_setup_component(hass, "stream", {})
    entity = NanitCameraEntity(_push_coordinator(_camera_state()), MagicMock(uid="cam_1"))
    entity.hass = hass

    def worker(source: str, *args: Any) -> None:
        raise StreamWorkerError("connection refused")  # the old receiver is gone

    with (
        patch("homeassistant.components.stream.worker.stream_worker", worker),
        patch("homeassistant.components.stream._should_retry", return_value=True),
        patch("homeassistant.components.stream.KeyFrameConverter", MagicMock()),
        patch("homeassistant.components.stream.STREAM_RESTART_INCREMENT", 0.3),
    ):
        stream = Stream(
            hass, FLV_URL, {}, MagicMock(), MagicMock(preload_stream=preload, orientation=1), None
        )
        stream.add_provider("hls")
        await stream.start()
        thread = stream._thread
        assert thread is not None
        try:
            async with asyncio.timeout(5):
                while stream.available:
                    await asyncio.sleep(0.01)  # the worker is in its retry wait
            await entity._stop_discarded_stream(stream)
            assert not thread.is_alive()
        finally:
            if hasattr(stream, "_thread_quit"):  # HA before 2026.12
                stream._thread_quit.set()
            elif stream._worker_control is not None:
                stream._worker_control.stop()
            await hass.async_add_executor_job(thread.join, 2)


@pytest.mark.parametrize("preload", [True, False])
async def test_discarded_stream_ends_a_worker_with_a_pending_source_switch(
    hass: HomeAssistant, preload: bool
) -> None:
    """A switch the worker has not picked up yet must not turn the stop into a restart."""
    await async_setup_component(hass, "stream", {})
    entity = NanitCameraEntity(_push_coordinator(_camera_state()), MagicMock(uid="cam_1"))
    entity.hass = hass
    calls: list[str] = []
    quit_events: list[Any] = []
    release = threading.Event()

    def worker(source: str, *args: Any) -> None:
        calls.append(source)
        quit_events.append(args[-1])
        if len(calls) == 1:
            release.wait(5)  # still reading the old source when the switch comes
            return
        while not args[-1].is_set():
            time.sleep(0.01)

    with (
        patch("homeassistant.components.stream.worker.stream_worker", worker),
        patch("homeassistant.components.stream._should_retry", return_value=True),
        patch("homeassistant.components.stream.KeyFrameConverter", MagicMock()),
        patch("custom_components.nanit.camera._STREAM_STOP_TIMEOUT", 1.0),
    ):
        stream = Stream(
            hass, FLV_URL, {}, MagicMock(), MagicMock(preload_stream=preload, orientation=1), None
        )
        stream.add_provider("hls")
        await stream.start()
        thread = stream._thread
        assert thread is not None
        try:
            async with asyncio.timeout(5):
                while not calls:
                    await asyncio.sleep(0.01)
            NanitCameraEntity._switch_stream_source(stream, "rtmps://cloud/url")
            stop = asyncio.create_task(entity._stop_discarded_stream(stream))
            await asyncio.sleep(0.05)
            release.set()
            await stop
            assert not thread.is_alive()
        finally:
            release.set()
            for event in quit_events:
                event.set()
            if hasattr(stream, "_thread_quit"):  # HA before 2026.12
                stream._fast_restart_once = False
                stream._thread_quit.set()
            elif stream._worker_control is not None:
                stream._worker_control.stop()
            await hass.async_add_executor_job(thread.join, 2)


async def test_discarded_stream_without_stop_warns_once(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """If core renames Stream._stop(), #230 would come back silently."""
    entity = NanitCameraEntity(_push_coordinator(_camera_state()), MagicMock(uid="cam_1"))
    entity.hass = hass
    camera_module._warn_no_stream_stop.cache_clear()
    stream = SimpleNamespace(stop=AsyncMock())

    await entity._stop_discarded_stream(stream)
    await entity._stop_discarded_stream(stream)

    assert stream.stop.await_count == 2
    assert caplog.text.count("has no _stop()") == 1
    camera_module._warn_no_stream_stop.cache_clear()


async def test_source_switch_while_the_worker_runs_restarts_it(hass: HomeAssistant) -> None:
    stream = MagicMock(available=True)
    NanitCameraEntity._switch_stream_source(stream, "rtmps://cloud/url")
    stream.update_source.assert_called_once_with("rtmps://cloud/url")


async def test_source_switch_in_the_retry_wait_on_new_ha_updates_it(hass: HomeAssistant) -> None:
    # From HA 2026.12 a running worker only learns a new source through
    # update_source(), which also wakes it from its wait to retry. Such a stream
    # has no _fast_restart_once flag.
    stream = MagicMock(available=False, source="rtmps://old/url")
    del stream._fast_restart_once
    NanitCameraEntity._switch_stream_source(stream, "rtmps://cloud/url")
    stream.update_source.assert_called_once_with("rtmps://cloud/url")
    assert stream.source == "rtmps://old/url"


def _waiting_stream(source: str) -> MagicMock:
    """A stream whose worker is waiting to retry."""
    stream = _watched_stream(source)
    stream.available = False
    return stream


async def test_move_to_cloud_during_the_retry_wait_only_assigns(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    local.start_cooldown("x")
    stream = _waiting_stream(FLV_URL)
    entity.stream = stream
    await entity._async_move_hls_to_cloud()
    stream.update_source.assert_not_called()
    assert stream.source == "rtmps://cloud/url"


async def test_renewal_during_the_retry_wait_only_assigns(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    local.start_cooldown("x")
    camera.async_get_stream_rtmps_url = AsyncMock(return_value="rtmps://cloud/new")
    stream = _waiting_stream("rtmps://cloud/old")
    entity.stream = stream
    await entity._async_refresh_stream_source("test")
    stream.update_source.assert_not_called()
    assert stream.source == "rtmps://cloud/new"


async def test_cooldown_end_during_the_retry_wait_only_assigns(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    stream = _waiting_stream("rtmps://cloud/url")
    entity.stream = stream
    local.start_cooldown("x")
    local.channel.publish_started(1, "192.168.1.107", lambda: None)
    stream.update_source.assert_not_called()
    assert stream.source == FLV_URL


@pytest.mark.parametrize(
    ("move", "outcome"),
    [
        ("renewal", "ok"),
        ("renewal", "no url"),
        ("renewal", "no push"),
        ("move to cloud", "ok"),
    ],
)
async def test_cloud_switch_leaves_alone_a_stream_discarded_while_it_waited(
    hass: HomeAssistant, source_ip: Any, move: str, outcome: str
) -> None:
    """A switch of a discarded stream would turn its stop into a restart (#230).

    The cached source and timers belong to the viewer who came meanwhile.
    """
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    local.start_cooldown("x")
    url_asked = asyncio.Event()
    release = asyncio.Event()

    async def cloud_url() -> str:
        url_asked.set()
        await release.wait()
        if outcome == "no url":
            raise RuntimeError("cloud down")
        return "rtmps://cloud/new"

    camera.async_get_stream_rtmps_url = cloud_url
    if outcome == "no push":
        entity._async_start_streaming_safe = AsyncMock(return_value=False)  # type: ignore[method-assign]
    stream = _watched_stream("rtmps://cloud/old")
    entity.stream = stream
    switch = hass.async_create_task(
        entity._async_refresh_stream_source("test")
        if move == "renewal"
        else entity._async_move_hls_to_cloud()
    )
    await url_asked.wait()
    await entity._async_invalidate_stream("reset")
    new_stream = _watched_stream("rtmps://cloud/fresh")
    new_expiry_timer = MagicMock()
    entity.stream = new_stream
    entity._cached_stream_source = "rtmps://cloud/fresh"
    entity._cancel_stream_expiry_timer = new_expiry_timer
    release.set()
    await switch

    stream.update_source.assert_not_called()
    assert stream.source == "rtmps://cloud/old"
    assert entity.stream is new_stream
    assert entity._cached_stream_source == "rtmps://cloud/fresh"
    assert entity._cancel_stream_expiry_timer is new_expiry_timer
    new_expiry_timer.assert_not_called()


def _waiting_new_ha_stream(source: str) -> MagicMock:
    """A stream on HA 2026.12 or later whose worker is waiting to retry."""
    stream = _waiting_stream(source)
    del stream._fast_restart_once
    return stream


async def test_move_to_cloud_during_the_retry_wait_updates_on_new_ha(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    local.start_cooldown("x")
    stream = _waiting_new_ha_stream(FLV_URL)
    entity.stream = stream
    await entity._async_move_hls_to_cloud()
    stream.update_source.assert_called_once_with("rtmps://cloud/url")


async def test_renewal_during_the_retry_wait_updates_on_new_ha(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    local.start_cooldown("x")
    camera.async_get_stream_rtmps_url = AsyncMock(return_value="rtmps://cloud/new")
    stream = _waiting_new_ha_stream("rtmps://cloud/old")
    entity.stream = stream
    await entity._async_refresh_stream_source("test")
    stream.update_source.assert_called_once_with("rtmps://cloud/new")


async def test_cooldown_end_during_the_retry_wait_updates_on_new_ha(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local)
    stream = _waiting_new_ha_stream("rtmps://cloud/url")
    entity.stream = stream
    # Watched, so local is tried first and the stream moves once it publishes.
    _publish_on_request(local)
    entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    stream.update_source.assert_called_once_with(FLV_URL)


# ----------------------------------------------------------------------
# #206: the cloud push survives a restart, and a reload ends the pause
# ----------------------------------------------------------------------


def _stored_entity(
    hass: HomeAssistant, entry: MockConfigEntry, local: ls.LocalStreamCamera
) -> tuple:
    """An entity built the way setup builds it, from the entry's stored push."""
    coordinator = _push_coordinator(_camera_state(sleep_mode=False))
    coordinator.config_entry = entry
    camera = MagicMock(uid="cam_1", connected=True)
    camera.async_get_stream_rtmps_url = AsyncMock(return_value="rtmps://cloud/url")
    camera.async_start_streaming = AsyncMock(return_value=200)
    camera.async_stop_streaming = AsyncMock(return_value=200)
    stored = entry.data.get(const_module.ENTRY_CLOUD_PUSH) or {}
    entity = NanitCameraEntity(coordinator, camera, local=local, cloud_push=stored.get("cam_1"))
    entity.hass = hass
    _ENTITIES.append(entity)
    return entity, camera


def _store_push(hass: HomeAssistant, entry: MockConfigEntry, row: object) -> None:
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, const_module.ENTRY_CLOUD_PUSH: {"cam_1": row}}
    )


async def test_push_from_before_a_restart_is_stopped_before_the_local_start(
    hass: HomeAssistant, source_ip: Any
) -> None:
    entry = _entry(hass)
    _store_push(hass, entry, {"url": "rtmps://cloud/old", "at": time.time() - 60})
    local = _local_entry(hass, entry).camera("cam_1")
    entity, camera = _stored_entity(hass, entry, local)
    calls: list[str] = []

    async def stop(*, rtmps_url: str, **_kwargs: Any) -> int:
        calls.append(f"STOP {rtmps_url}")
        return 200

    async def start(*, rtmps_url: str, **_kwargs: Any) -> int:
        calls.append(f"START {rtmps_url}")
        return 200

    camera.async_stop_streaming = stop
    camera.async_start_streaming = start
    local.channel.wait_for_publish = AsyncMock(return_value=True)
    assert await entity._async_local_start() is True
    assert calls[0] == "STOP rtmps://cloud/old"
    assert calls[1].startswith(f"START rtmps://{HOST}")
    assert "cam_1" not in entry.data[const_module.ENTRY_CLOUD_PUSH]


@pytest.mark.parametrize(
    "row",
    [
        pytest.param({"url": "rtmps://cloud/old", "at": time.time() - 41 * 60}, id="lapsed"),
        pytest.param({"url": "rtmps://cloud/old"}, id="no-time"),
        pytest.param({"url": 5, "at": time.time()}, id="bad-url"),
        pytest.param("rtmps://cloud/old", id="not-a-mapping"),
    ],
)
async def test_push_that_cannot_still_run_is_not_restored(hass: HomeAssistant, row: object) -> None:
    entry = _entry(hass)
    _store_push(hass, entry, row)
    entity, camera = _stored_entity(hass, entry, _local_entry(hass, entry).camera("cam_1"))
    assert entity._live_cloud_push_url() is None
    entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    camera.async_stop_streaming.assert_not_awaited()


async def test_clock_behind_at_boot_still_restores_the_push(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    _store_push(hass, entry, {"url": "rtmps://cloud/old", "at": time.time() + 3600})
    entity, _camera = _stored_entity(hass, entry, _local_entry(hass, entry).camera("cam_1"))
    assert entity._live_cloud_push_url() == "rtmps://cloud/old"


async def test_cloud_push_is_stored_and_renewals_are_throttled(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    local = _local_entry(hass, entry).camera("cam_1")
    entity, camera = _stored_entity(hass, entry, local)
    local.start_cooldown("x")
    assert await entity.stream_source() == "rtmps://cloud/url"
    entity._cancel_stream_timers()
    row = entry.data[const_module.ENTRY_CLOUD_PUSH]["cam_1"]
    assert row["url"] == "rtmps://cloud/url"
    first_at = row["at"]

    camera.async_start_streaming = AsyncMock(return_value=STREAM_LIMIT_STATUS)
    with patch.object(hass.config_entries, "async_update_entry") as update:
        assert await entity._async_start_streaming_safe("rtmps://cloud/url")
    update.assert_not_called()  # a renewal right away writes nothing

    # Past a keepalive interval but inside the persist interval: still nothing.
    mid_at = first_at - camera_module._CLOUD_PUSH_PERSIST_INTERVAL + 60
    _store_push(hass, entry, {"url": "rtmps://cloud/url", "at": mid_at})
    with patch.object(hass.config_entries, "async_update_entry") as update:
        assert await entity._async_start_streaming_safe("rtmps://cloud/url")
    update.assert_not_called()

    # One persist interval later, the renewal is written.
    old_at = first_at - camera_module._CLOUD_PUSH_PERSIST_INTERVAL
    _store_push(hass, entry, {"url": "rtmps://cloud/url", "at": old_at})
    assert await entity._async_start_streaming_safe("rtmps://cloud/url")
    assert entry.data[const_module.ENTRY_CLOUD_PUSH]["cam_1"]["at"] >= first_at


async def test_stopped_cloud_push_is_removed_from_storage(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    _store_push(hass, entry, {"url": "rtmps://cloud/old", "at": time.time() - 60})
    local = _local_entry(hass, entry).camera("cam_1")
    local.channel.wait_for_publish = AsyncMock(return_value=False)
    entity, camera = _stored_entity(hass, entry, local)
    entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    camera.async_stop_streaming.assert_awaited_once_with(
        rtmps_url="rtmps://cloud/old", reconnect_on_failure=False
    )
    assert "cam_1" not in entry.data[const_module.ENTRY_CLOUD_PUSH]


@pytest.mark.parametrize(("stop_status", "kept"), [(200, False), (TimeoutError, True)])
async def test_removal_keeps_a_push_it_could_not_stop(
    hass: HomeAssistant, stop_status: object, kept: bool
) -> None:
    entry = _entry(hass)
    _store_push(hass, entry, {"url": "rtmps://cloud/old", "at": time.time() - 60})
    entity, camera = _stored_entity(hass, entry, _local_entry(hass, entry).camera("cam_1"))
    entity.entity_id = "camera.nursery"
    if stop_status is TimeoutError:
        camera.async_stop_streaming = AsyncMock(side_effect=TimeoutError)
    else:
        camera.async_stop_streaming = AsyncMock(return_value=stop_status)
    await entity.async_will_remove_from_hass()
    assert ("cam_1" in entry.data[const_module.ENTRY_CLOUD_PUSH]) is kept


async def test_diagnostics_redact_the_cloud_push(hass: HomeAssistant) -> None:
    from homeassistant.components.diagnostics import async_redact_data

    from custom_components.nanit.diagnostics import TO_REDACT

    entry = _entry(hass)
    _store_push(hass, entry, {"url": "rtmps://cloud/secret-token", "at": time.time()})
    data = async_redact_data(dict(entry.data), TO_REDACT)
    assert data[const_module.ENTRY_CLOUD_PUSH] == "**REDACTED**"


@pytest.mark.local_stream_receiver
async def test_reload_ends_the_pause_and_a_restart_keeps_it(
    hass: HomeAssistant, mock_nanit_client: Any
) -> None:
    from custom_components.nanit import async_setup_entry, async_unload_entry

    entry = _entry(hass, {CONF_LOCAL_STREAM: True})
    paused = {
        "keys": {},
        "strikes": 2,
        "paused_at": time.time(),
        "paused_reason": ls.ISSUE_UNREACHABLE,
        "host": HOST,
    }
    hass.config_entries.async_update_entry(entry, data={**entry.data, ls.ENTRY_DATA_KEY: paused})
    with (
        patch.object(ls, "_async_acquire_server", AsyncMock(return_value=_FakeServer())),
        patch.object(ls, "_async_release_server", AsyncMock()),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", AsyncMock(return_value=True)
        ),
        patch.object(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)),
    ):
        # A first setup records the options fingerprint, so the next one
        # takes the same path a restart does.
        first = await ls.async_setup_local_stream(hass, entry)
        assert first is not None
        first.cancel_timers()
        assert await async_setup_entry(hass, entry)  # a restart: still paused
        local = entry.runtime_data.local_stream
        assert local is not None
        assert local.paused
        issue_id = f"{ls.ISSUE_UNREACHABLE}_{entry.entry_id}"
        assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is not None
        local.cancel_timers()

        assert await async_unload_entry(hass, entry)
        reloaded = await ls.async_setup_local_stream(hass, entry)
    assert reloaded is not None
    assert not reloaded.paused
    assert reloaded.strikes == 0
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id) is None
    # The marker is used once, so a later setup in this run is not a reload.
    assert const_module.unloaded_marker(entry.entry_id) not in hass.data.get(DOMAIN, {})


async def test_new_cloud_url_is_stored_at_once(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    _store_push(hass, entry, {"url": "rtmps://cloud/old", "at": time.time()})
    entity, _camera = _stored_entity(hass, entry, _local_entry(hass, entry).camera("cam_1"))
    assert await entity._async_start_streaming_safe("rtmps://cloud/new")
    assert entry.data[const_module.ENTRY_CLOUD_PUSH]["cam_1"]["url"] == "rtmps://cloud/new"


async def test_restored_push_from_a_clock_ahead_still_lapses(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    _store_push(hass, entry, {"url": "rtmps://cloud/old", "at": time.time() + 3600})
    entity, _camera = _stored_entity(hass, entry, _local_entry(hass, entry).camera("cam_1"))
    entity._cloud_push_at -= camera_module._CLOUD_PUSH_LIFETIME + 1
    assert entity._live_cloud_push_url() is None


async def test_removal_keeps_the_cloud_push_when_only_the_local_stop_worked(
    hass: HomeAssistant,
) -> None:
    entry = _entry(hass)
    _store_push(hass, entry, {"url": "rtmps://cloud/old", "at": time.time() - 60})
    local = _local_entry(hass, entry).camera("cam_1")
    entity, camera = _stored_entity(hass, entry, local)
    entity.entity_id = "camera.nursery"
    entity._local_push_url = "rtmps://192.168.1.10:1935/nanit/key"

    async def stop(*, rtmps_url: str, **_kwargs: Any) -> int:
        if rtmps_url == "rtmps://cloud/old":
            raise TimeoutError
        return 200

    camera.async_stop_streaming = stop
    with patch.object(type(local.channel), "publishing", new=True):
        await entity.async_will_remove_from_hass()
    assert "cam_1" in entry.data[const_module.ENTRY_CLOUD_PUSH]


async def test_asleep_at_startup_forgets_the_restored_push(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    _store_push(hass, entry, {"url": "rtmps://cloud/old", "at": time.time() - 60})
    entity, _camera = _stored_entity(hass, entry, _local_entry(hass, entry).camera("cam_1"))
    entity.coordinator.data = _camera_state(sleep_mode=True)
    with patch.object(entity, "async_write_ha_state"):
        entity._handle_coordinator_update()
    assert entity._live_cloud_push_url() is None
    assert "cam_1" not in entry.data[const_module.ENTRY_CLOUD_PUSH]


async def test_record_is_stored_without_local_streaming(hass: HomeAssistant) -> None:
    """Turning local streaming on later must still find a push from before a restart."""
    entry = _entry(hass)
    coordinator = _push_coordinator(_camera_state(sleep_mode=False))
    coordinator.config_entry = entry
    camera = MagicMock(uid="cam_1", connected=True)
    camera.async_start_streaming = AsyncMock(return_value=200)
    entity = NanitCameraEntity(coordinator, camera, local=None)
    entity.hass = hass
    _ENTITIES.append(entity)
    assert await entity._async_start_streaming_safe("rtmps://cloud/url")
    assert entry.data[const_module.ENTRY_CLOUD_PUSH]["cam_1"]["url"] == "rtmps://cloud/url"


@pytest.mark.local_stream_receiver
async def test_setup_restores_the_stored_push_and_prunes_departed_cameras(
    hass: HomeAssistant, mock_nanit_client: Any
) -> None:
    from custom_components.nanit import async_setup_entry
    from custom_components.nanit.camera import async_setup_entry as camera_setup

    entry = _entry(hass, {CONF_LOCAL_STREAM: True})
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            const_module.ENTRY_CLOUD_PUSH: {
                "cam_1": {"url": "rtmps://cloud/old", "at": time.time() - 60},
                "gone": {"url": "rtmps://cloud/gone", "at": time.time() - 60},
                "retrying": {"url": "rtmps://cloud/retrying", "at": time.time() - 60},
            },
        },
    )
    with (
        patch.object(ls, "_async_acquire_server", AsyncMock(return_value=_FakeServer())),
        patch.object(ls, "_async_release_server", AsyncMock()),
        patch.object(
            hass.config_entries, "async_forward_entry_setups", AsyncMock(return_value=True)
        ),
    ):
        assert await async_setup_entry(hass, entry)
        # A camera that failed to connect, which the hub reloads for later.
        entry.runtime_data.hub.failed_camera_uids.add("retrying")
        added: list[NanitCameraEntity] = []
        await camera_setup(hass, entry, lambda entities: added.extend(entities))
    _ENTITIES.extend(added)
    restored = {entity._camera.uid: entity._live_cloud_push_url() for entity in added}
    assert restored["cam_1"] == "rtmps://cloud/old"
    assert set(entry.data[const_module.ENTRY_CLOUD_PUSH]) == {"cam_1", "retrying"}


async def test_push_renewed_after_its_last_write_is_still_restored(
    hass: HomeAssistant,
) -> None:
    """A stored time can trail the last renewal by up to a persist interval."""
    entry = _entry(hass)
    age = camera_module._CLOUD_PUSH_LIFETIME + camera_module._CLOUD_PUSH_PERSIST_INTERVAL - 60
    _store_push(hass, entry, {"url": "rtmps://cloud/old", "at": time.time() - age})
    entity, _camera = _stored_entity(hass, entry, _local_entry(hass, entry).camera("cam_1"))
    assert entity._live_cloud_push_url() == "rtmps://cloud/old"


async def test_cleared_push_is_deleted_without_local_streaming(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    _store_push(hass, entry, {"url": "rtmps://cloud/old", "at": time.time() - 60})
    coordinator = _push_coordinator(_camera_state(sleep_mode=False))
    coordinator.config_entry = entry
    camera = MagicMock(uid="cam_1", connected=True)
    camera.async_stop_streaming = AsyncMock(return_value=200)
    entity = NanitCameraEntity(
        coordinator,
        camera,
        local=None,
        cloud_push=entry.data[const_module.ENTRY_CLOUD_PUSH]["cam_1"],
    )
    entity.hass = hass
    entity.entity_id = "camera.nursery"
    _ENTITIES.append(entity)
    await entity.async_will_remove_from_hass()
    assert "cam_1" not in entry.data[const_module.ENTRY_CLOUD_PUSH]


async def test_restored_push_keeps_its_age(hass: HomeAssistant) -> None:
    """A restored push lapses when its real lifetime runs out, not 25 minutes later."""
    entry = _entry(hass)
    stored_age = camera_module._CLOUD_PUSH_PERSIST_INTERVAL + 20 * 60
    _store_push(hass, entry, {"url": "rtmps://cloud/old", "at": time.time() - stored_age})
    entity, _camera = _stored_entity(hass, entry, _local_entry(hass, entry).camera("cam_1"))
    age = time.monotonic() - entity._cloud_push_at
    assert 20 * 60 - 5 <= age <= 20 * 60 + 5


async def test_sleep_during_the_run_deletes_the_stored_push(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    _store_push(hass, entry, {"url": "rtmps://cloud/old", "at": time.time() - 60})
    entity, _camera = _stored_entity(hass, entry, _local_entry(hass, entry).camera("cam_1"))
    with patch.object(entity, "async_write_ha_state"):
        entity._handle_coordinator_update()  # awake
        assert "cam_1" in entry.data[const_module.ENTRY_CLOUD_PUSH]
        entity.coordinator.data = _camera_state(sleep_mode=True)
        entity._handle_coordinator_update()  # goes to sleep
    assert "cam_1" not in entry.data[const_module.ENTRY_CLOUD_PUSH]


async def _push_carried_through_a_local_off_run(hass: HomeAssistant) -> tuple:
    """Run with local off after a restart: the old push A is restored and renewed.

    A keepalive with the new run's URL B is declined while A plays, which keeps
    A going, so the stored row must keep naming A.
    """
    entry = _entry(hass)
    _store_push(hass, entry, {"url": "rtmps://cloud/A", "at": time.time() - 16 * 60})
    entity, camera = _stored_entity(hass, entry, None)
    entity.entity_id = "camera.nursery"
    camera.async_start_streaming = AsyncMock(return_value=STREAM_LIMIT_STATUS)
    assert await entity._async_start_streaming_safe("rtmps://cloud/B")
    row = entry.data[const_module.ENTRY_CLOUD_PUSH]["cam_1"]
    assert row["url"] == "rtmps://cloud/A"
    assert row["at"] > time.time() - 60
    return entry, entity, camera


async def test_turning_local_on_stops_the_old_push_on_the_reload(
    hass: HomeAssistant,
) -> None:
    entry, entity, camera = await _push_carried_through_a_local_off_run(hass)
    await entity.async_will_remove_from_hass()  # the options reload
    camera.async_stop_streaming.assert_awaited_with(
        rtmps_url="rtmps://cloud/A", reconnect_on_failure=False
    )
    assert "cam_1" not in entry.data[const_module.ENTRY_CLOUD_PUSH]


async def test_turning_local_on_stops_the_old_push_before_the_first_local_start(
    hass: HomeAssistant, source_ip: Any
) -> None:
    entry, entity, camera = await _push_carried_through_a_local_off_run(hass)
    camera.async_stop_streaming = AsyncMock(side_effect=TimeoutError)
    await entity.async_will_remove_from_hass()  # the reload's stop doesn't land
    local = _local_entry(hass, entry).camera("cam_1")
    entity2, camera2 = _stored_entity(hass, entry, local)
    calls: list[str] = []

    async def stop(*, rtmps_url: str, **_kwargs: Any) -> int:
        calls.append(f"STOP {rtmps_url}")
        return 200

    async def start(*, rtmps_url: str, **_kwargs: Any) -> int:
        calls.append(f"START {rtmps_url}")
        return 200

    camera2.async_stop_streaming = stop
    camera2.async_start_streaming = start
    local.channel.wait_for_publish = AsyncMock(return_value=True)
    assert await entity2._async_local_start() is True
    assert calls[0] == "STOP rtmps://cloud/A"
    assert calls[1].startswith(f"START rtmps://{HOST}")
    assert "cam_1" not in entry.data[const_module.ENTRY_CLOUD_PUSH]


# ----------------------------------------------------------------------
# Cooldown end while the cloud stream is watched: local is tried first
# ----------------------------------------------------------------------


def _watched_on_cloud(
    hass: HomeAssistant,
) -> tuple[ls.LocalStreamCamera, NanitCameraEntity, MagicMock, MagicMock]:
    """A watched HLS stream playing the cached cloud URL at the end of a cooldown."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    local.start_cooldown("x")
    local.cooldown_until = 0.0
    stream = _watched_stream()
    entity.stream = stream
    entity._cached_stream_source = "rtmps://cloud/url"
    entity._stream_source_started_at = time.monotonic()
    return local, entity, camera, stream


async def test_missed_trial_leaves_the_cloud_stream_playing(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local, entity, camera, stream = _watched_on_cloud(hass)
    misses = local.misses
    camera.async_start_streaming = AsyncMock(return_value=STREAM_LIMIT_STATUS)
    local.channel.wait_for_publish = AsyncMock(return_value=False)
    entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    # No worker restart: the stream was never pointed at a URL nothing serves.
    stream.update_source.assert_not_called()
    assert entity._cached_stream_source == "rtmps://cloud/url"
    assert not local.active
    assert local.misses == misses + 1
    assert local.owner.strikes == 0  # a busy camera is not a strike
    assert entity._cancel_local_cooldown_timer is not None
    urls = [c.kwargs["rtmps_url"] for c in camera.async_start_streaming.await_args_list]
    assert urls[0].startswith(f"rtmps://{HOST}")
    # Our cloud push is asked for again in case the trial stopped it.
    assert urls[-1] == "rtmps://cloud/url"
    assert entity._cancel_stream_keepalive_timer is not None


async def test_trial_holds_the_cooldown(hass: HomeAssistant, source_ip: Any) -> None:
    local, entity, camera, stream = _watched_on_cloud(hass)
    release = asyncio.Event()

    async def wait(_timeout: float) -> bool:
        await release.wait()
        return False

    local.channel.wait_for_publish = AsyncMock(side_effect=wait)
    entity._handle_local_cooldown_end()
    await asyncio.sleep(0.01)
    assert entity._local_trial_running()
    assert not local.active
    assert local.channel.accepting is False
    # Ends the hold if the trial never reaches an outcome.
    assert entity._cancel_local_cooldown_timer is not None
    sent = camera.async_start_streaming.await_count
    trial = entity._local_trial_task
    local.cooldown_until = 0.0
    entity._handle_local_cooldown_end()  # another end (a timer) joins the trial
    await asyncio.sleep(0)
    assert entity._local_trial_task is trial
    assert camera.async_start_streaming.await_count == sent
    release.set()
    await hass.async_block_till_done()
    stream.update_source.assert_not_called()


async def test_unwatched_cooldown_end_flips_at_once(hass: HomeAssistant) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    local.start_cooldown("x")
    local.cooldown_until = 0.0
    entity._handle_local_cooldown_end()
    assert entity._local_trial_task is None
    assert local.active
    assert local.channel.accepting is True
    camera.async_start_streaming.assert_not_awaited()


async def test_trial_switches_only_once_local_plays(hass: HomeAssistant, source_ip: Any) -> None:
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)
    stream = _watched_stream()
    entity.stream = stream
    local.cooldown_until = 0.0
    calls: list[str] = []

    async def stop(**_kwargs: Any) -> int:
        calls.append("STOP")
        return 200

    async def start(*, rtmps_url: str, **_kwargs: Any) -> int:
        calls.append("LOCAL" if rtmps_url.startswith(f"rtmps://{HOST}") else "CLOUD")
        return 200

    camera.async_stop_streaming = AsyncMock(side_effect=stop)
    camera.async_start_streaming = AsyncMock(side_effect=start)

    async def publish(_timeout: float) -> bool:
        stream.update_source.assert_not_called()
        calls.append("PUBLISH")
        local.channel.publish_started(1, "192.168.1.107", lambda: None)
        return True

    local.channel.wait_for_publish = AsyncMock(side_effect=publish)
    entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    assert calls == ["STOP", "LOCAL", "PUBLISH"]
    stream.update_source.assert_called_once_with(FLV_URL)
    assert local.active
    assert entity._cached_stream_source is None
    assert entity._cloud_push_url is None


async def test_viewer_during_a_trial_waits_for_its_outcome(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local, entity, camera, _stream = _watched_on_cloud(hass)
    _publish_on_request(local)
    entity._handle_local_cooldown_end()
    # Asked before the trial ran: handed the local URL once it plays.
    assert await entity.stream_source() == FLV_URL
    urls = [c.kwargs["rtmps_url"] for c in camera.async_start_streaming.await_args_list]
    assert "rtmps://cloud/url" not in urls


async def test_removal_cancels_a_trial(hass: HomeAssistant, source_ip: Any) -> None:
    local, entity, _camera, _stream = _watched_on_cloud(hass)

    async def never(_timeout: float) -> bool:
        await asyncio.sleep(3600)
        return False

    local.channel.wait_for_publish = AsyncMock(side_effect=never)
    entity._handle_local_cooldown_end()
    await asyncio.sleep(0.01)
    trial = entity._local_trial_task
    assert trial is not None
    assert not trial.done()
    entity.entity_id = "camera.nursery"
    await entity.async_will_remove_from_hass()
    await asyncio.sleep(0)
    assert trial.cancelled()
    assert entity._local_trial_task is None


async def test_repair_retry_during_a_trial_still_switches_on_publish(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local, entity, _camera, stream = _watched_on_cloud(hass)
    release = asyncio.Event()

    async def wait(_timeout: float) -> bool:
        await release.wait()
        local.channel.publish_started(1, "192.168.1.107", lambda: None)
        return True

    local.channel.wait_for_publish = AsyncMock(side_effect=wait)
    entity._handle_local_cooldown_end()
    await asyncio.sleep(0.01)
    local.owner.async_retry_now()  # ends the cooldown under the trial
    assert local.active
    stream.update_source.assert_not_called()
    release.set()
    await hass.async_block_till_done()
    stream.update_source.assert_called_once_with(FLV_URL)
    assert entity._cached_stream_source is None


async def test_missed_trial_with_no_hls_viewer_asks_for_the_cloud_again(
    hass: HomeAssistant, source_ip: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(camera_module, "_STOP_SETTLE_DELAY", 0.0)
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = await _cloud_push(hass, local)  # no HLS stream at all
    local.cooldown_until = 0.0
    camera.async_stop_streaming = AsyncMock(return_value=200)
    puts: list[str] = []

    async def start(*, rtmps_url: str, **_kwargs: Any) -> int:
        puts.append(rtmps_url)
        return STREAM_LIMIT_STATUS if rtmps_url.startswith(f"rtmps://{HOST}") else 200

    camera.async_start_streaming = AsyncMock(side_effect=start)
    local.channel.wait_for_publish = AsyncMock(return_value=False)
    entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    camera.async_stop_streaming.assert_awaited()  # the trial freed our slot
    assert puts[-1] == "rtmps://cloud/url"
    assert entity._cloud_push_url == "rtmps://cloud/url"
    assert not local.active


async def test_cooldown_lapsing_during_a_resend_moves_nothing_before_a_publish(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local, entity, camera, stream = _watched_on_cloud(hass)

    async def start(*, rtmps_url: str, **_kwargs: Any) -> int:
        if rtmps_url.startswith(f"rtmps://{HOST}"):
            return STREAM_LIMIT_STATUS
        local.cooldown_until = 0.0  # the cooldown runs out during the resend
        return 200

    camera.async_start_streaming = AsyncMock(side_effect=start)
    local.channel.wait_for_publish = AsyncMock(return_value=False)
    entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    stream.update_source.assert_not_called()


async def test_lapsed_cooldown_found_by_a_renewal_tries_local_first(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local, entity, _camera, stream = _watched_on_cloud(hass)  # no timer has run
    release = asyncio.Event()

    async def wait(_timeout: float) -> bool:
        await release.wait()
        local.channel.publish_started(1, "192.168.1.107", lambda: None)
        return True

    local.channel.wait_for_publish = AsyncMock(side_effect=wait)
    assert entity._local_reclaimed_stream() is False  # the cloud request stands
    assert entity._local_trial_running()
    stream.update_source.assert_not_called()
    release.set()
    await hass.async_block_till_done()
    stream.update_source.assert_called_once_with(FLV_URL)


async def test_missed_trial_with_no_cached_url_moves_the_stream(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local, entity, camera, stream = _watched_on_cloud(hass)
    entity._cached_stream_source = None  # a failed renewal dropped it
    camera.async_start_streaming = AsyncMock(return_value=STREAM_LIMIT_STATUS)
    local.channel.wait_for_publish = AsyncMock(return_value=False)
    entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    for call in camera.async_start_streaming.await_args_list:
        assert call.kwargs.get("rtmps_url") is not None
    stream.update_source.assert_called_once_with("rtmps://cloud/url")


async def test_viewer_waits_for_a_slow_trial_only_as_long_as_ha_allows(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local, entity, camera, _stream = _watched_on_cloud(hass)
    release = asyncio.Event()

    async def wait(_timeout: float) -> bool:
        await release.wait()
        return False

    local.channel.wait_for_publish = AsyncMock(side_effect=wait)
    entity._handle_local_cooldown_end()
    await asyncio.sleep(0.01)
    sent = camera.async_start_streaming.await_count
    with patch.object(camera_module, "_STREAM_SOURCE_TRIAL_WAIT", 0.05):
        assert await entity.stream_source() == "rtmps://cloud/url"
    # Past the wait it goes on as if no trial were running.
    assert camera.async_start_streaming.await_count == sent + 1
    release.set()
    await hass.async_block_till_done()


async def test_renewal_whose_trial_misses_renews_the_cloud(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local, entity, camera, stream = _watched_on_cloud(hass)  # cooldown lapsed
    camera.async_get_stream_rtmps_url = AsyncMock(return_value="rtmps://cloud/new")
    local.channel.wait_for_publish = AsyncMock(return_value=False)
    stream.update_source.side_effect = lambda url: setattr(stream, "source", url)
    await entity._async_refresh_stream_source("test")
    await hass.async_block_till_done()
    camera.async_get_stream_rtmps_url.assert_awaited()
    assert stream.source == "rtmps://cloud/new"


async def test_missed_trial_moves_a_stream_left_on_another_cloud_url(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local, entity, camera, stream = _watched_on_cloud(hass)
    entity._cached_stream_source = "rtmps://cloud/other"  # not what the stream plays
    camera.async_start_streaming = AsyncMock(return_value=STREAM_LIMIT_STATUS)
    local.channel.wait_for_publish = AsyncMock(return_value=False)
    entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    stream.update_source.assert_called_once_with("rtmps://cloud/url")


async def test_missed_trial_does_not_double_a_running_fallback(
    hass: HomeAssistant, source_ip: Any
) -> None:
    local, entity, camera, _stream = _watched_on_cloud(hass)
    camera.async_start_streaming = AsyncMock(return_value=STREAM_LIMIT_STATUS)
    local.channel.wait_for_publish = AsyncMock(return_value=False)
    running = hass.loop.create_future()
    entity._local_fallback_task = running  # type: ignore[assignment]
    entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    urls = [c.kwargs.get("rtmps_url") for c in camera.async_start_streaming.await_args_list]
    assert "rtmps://cloud/url" not in urls
    running.cancel()


# ----------------------------------------------------------------------
# The power switch and a sleep during the trial wait (#286)
# ----------------------------------------------------------------------


def _power_switch(entity: NanitCameraEntity, camera: Any, sleepers: dict[str, Any]) -> Any:
    from custom_components.nanit.switch import SWITCHES, NanitSwitch

    description = next(d for d in SWITCHES if d.key == "camera_power")
    switch = NanitSwitch(entity.coordinator, camera, description, camera_sleepers=sleepers)
    switch.async_write_ha_state = MagicMock()
    return switch


async def _add(entity: NanitCameraEntity) -> None:
    with patch.object(Camera, "async_added_to_hass", AsyncMock()):
        await entity.async_added_to_hass()


async def _remove(entity: NanitCameraEntity) -> None:
    with patch.object(Camera, "async_will_remove_from_hass", AsyncMock()):
        await entity.async_will_remove_from_hass()


async def test_power_switch_sleeps_the_camera_through_its_entity(
    hass: HomeAssistant, source_ip: Any
) -> None:
    """The switch takes the camera entity's turn_off, so a start in flight is cancelled."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    sleepers: dict[str, Any] = {}
    entity._camera_sleepers = sleepers
    await _add(entity)
    camera.async_set_settings = AsyncMock()
    entered = asyncio.Event()
    publish_url = local.async_publish_url

    async def address() -> tuple[str, str]:
        entered.set()
        await asyncio.sleep(3600)
        return await publish_url()

    switch = _power_switch(entity, camera, sleepers)
    with patch.object(local, "async_publish_url", side_effect=address):
        reader = hass.async_create_task(local.channel.ensure_publishing())
        await entered.wait()
        await switch.async_turn_off()
        async with asyncio.timeout(5):
            assert await reader is False
    camera.async_start_streaming.assert_not_awaited()
    camera.async_stop_streaming.assert_awaited_once()
    camera.async_set_settings.assert_awaited_once_with(sleep_mode=True)
    assert switch.is_on is False


async def test_power_switch_wakes_the_camera_directly(hass: HomeAssistant) -> None:
    """Waking needs no gate, and must not reset a stream someone is watching."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    sleepers: dict[str, Any] = {}
    entity._camera_sleepers = sleepers
    await _add(entity)
    camera.async_set_settings = AsyncMock()
    switch = _power_switch(entity, camera, sleepers)
    with patch.object(entity, "_invalidate_stream") as reset:
        await switch.async_turn_on()
    reset.assert_not_called()
    camera.async_set_settings.assert_awaited_once_with(sleep_mode=False)


async def test_failed_sleep_through_the_entity_reverts_the_switch(hass: HomeAssistant) -> None:
    """The switch shows its old state again and the entity lets readers back in."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    sleepers: dict[str, Any] = {}
    entity._camera_sleepers = sleepers
    await _add(entity)
    local.channel.accepting = True
    camera.async_set_settings = AsyncMock(side_effect=RuntimeError("offline"))
    switch = _power_switch(entity, camera, sleepers)
    switch._attr_is_on = True
    with pytest.raises(RuntimeError):
        await switch.async_turn_off()
    assert switch.is_on is True
    assert entity._sleep_requested is False
    assert local.channel.accepting is True


async def test_power_switch_without_the_camera_entity_sets_sleep_directly(
    hass: HomeAssistant,
) -> None:
    """With the camera entity disabled or removed, the switch still works."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    sleepers: dict[str, Any] = {}
    entity._camera_sleepers = sleepers
    await _add(entity)
    await _remove(entity)
    assert sleepers == {}
    camera.async_set_settings = AsyncMock()
    switch = _power_switch(entity, camera, sleepers)
    await switch.async_turn_off()
    camera.async_set_settings.assert_awaited_once_with(sleep_mode=True)
    camera.async_stop_streaming.assert_not_awaited()


@pytest.mark.parametrize("camera_first", [True, False])
async def test_both_platforms_share_the_entry_map(hass: HomeAssistant, camera_first: bool) -> None:
    """A typo in either setup would leave the switch setting sleep directly."""
    from custom_components.nanit import switch as switch_module
    from custom_components.nanit.switch import NanitSwitch

    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    cam_data = SimpleNamespace(
        push_coordinator=entity.coordinator, camera=camera, stream_still=None
    )
    runtime = SimpleNamespace(
        cameras={"cam_1": cam_data},
        speakers={},
        local_stream=None,
        camera_sleepers={},
        power_locks={},
    )
    entry = MagicMock(options={}, data={}, runtime_data=runtime)
    cameras: list[Any] = []
    switches: list[Any] = []
    platforms = [(camera_module, cameras), (switch_module, switches)]
    for module, entities in platforms if camera_first else reversed(platforms):
        await module.async_setup_entry(MagicMock(), entry, entities.extend)
    power = next(s for s in switches if isinstance(s, NanitSwitch))
    assert cameras[0]._camera_sleepers is runtime.camera_sleepers
    assert power._camera_sleepers is runtime.camera_sleepers
    # Both take the camera's one power lock from the entry (#292).
    assert power._power_lock is cameras[0]._power_lock is runtime.power_locks["cam_1"]
    # A disabled camera entity is set up but never added, so it isn't used.
    assert runtime.camera_sleepers == {}
    cameras[0].hass = hass
    await _add(cameras[0])
    assert runtime.camera_sleepers == {"cam_1": cameras[0].async_turn_off}


async def test_sleep_during_the_trial_wait_gives_no_source(
    hass: HomeAssistant, source_ip: Any
) -> None:
    """Readers stay away and no URL is handed out once the camera sleeps (#286)."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    local.channel.accepting = False

    async def sleeps(_timeout: float) -> None:
        entity.coordinator.data = _camera_state(sleep_mode=True)

    with patch.object(entity, "_async_wait_for_local_trial", side_effect=sleeps):
        assert await entity.stream_source() is None
    assert local.channel.accepting is False
    camera.async_get_stream_rtmps_url.assert_not_awaited()
    camera.async_start_streaming.assert_not_awaited()


async def test_local_source_keeps_readers_away_from_a_sleeping_camera(
    hass: HomeAssistant, source_ip: Any
) -> None:
    """The FLV URL alone lets no reader in while the camera sleeps (#286)."""
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, _camera = _entity(hass, local, on=False)
    local.channel.accepting = False
    assert entity._local_stream_source() == FLV_URL
    assert local.channel.accepting is False


# ----------------------------------------------------------------------
# Power commands run one at a time (#292)
# ----------------------------------------------------------------------


async def _shared_power(
    hass: HomeAssistant,
) -> tuple[NanitCameraEntity, Any, Any, list[bool], asyncio.Event]:
    """Return an entity and power switch sharing a power lock, and a held stop."""
    from custom_components.nanit.switch import SWITCHES, NanitSwitch

    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    entity, camera = _entity(hass, local)
    sleepers: dict[str, Any] = {}
    locks: dict[str, asyncio.Lock] = {camera.uid: entity._power_lock}
    entity._camera_sleepers = sleepers
    await _add(entity)
    sent: list[bool] = []

    async def set_settings(*, sleep_mode: bool) -> None:
        sent.append(sleep_mode)

    camera.async_set_settings = AsyncMock(side_effect=set_settings)
    release = asyncio.Event()

    async def stop_streaming() -> None:
        await release.wait()

    camera.async_stop_streaming = AsyncMock(side_effect=stop_streaming)
    description = next(d for d in SWITCHES if d.key == "camera_power")
    switch = NanitSwitch(
        entity.coordinator, camera, description, camera_sleepers=sleepers, power_locks=locks
    )
    switch.async_write_ha_state = MagicMock()
    return entity, camera, switch, sent, release


@pytest.mark.parametrize("through", ["switch", "entity"])
async def test_turn_on_during_a_slow_turn_off_goes_out_after_it(
    hass: HomeAssistant, through: str
) -> None:
    """A quick off then on leaves the camera awake, from the switch or the entity."""
    entity, _camera, switch, sent, release = await _shared_power(hass)
    target = switch if through == "switch" else entity
    turn_off = hass.async_create_task(target.async_turn_off())
    await asyncio.sleep(0)
    turn_on = hass.async_create_task(target.async_turn_on())
    await asyncio.sleep(0)
    assert sent == []
    release.set()
    async with asyncio.timeout(5):
        await turn_off
        await turn_on
    assert sent == [True, False]


async def test_switch_wake_waits_for_the_entity_sleep(hass: HomeAssistant) -> None:
    """The switch's direct wake waits for a sleep the camera entity started."""
    entity, _camera, switch, sent, release = await _shared_power(hass)
    turn_off = hass.async_create_task(entity.async_turn_off())
    await asyncio.sleep(0)
    turn_on = hass.async_create_task(switch.async_turn_on())
    await asyncio.sleep(0)
    assert sent == []
    release.set()
    async with asyncio.timeout(5):
        await turn_off
        await turn_on
    assert sent == [True, False]


async def test_switch_without_the_entity_orders_its_own_commands(hass: HomeAssistant) -> None:
    """With no camera entity, the switch's direct sleep and wake still go out in order."""
    from custom_components.nanit.switch import SWITCHES, NanitSwitch

    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    _entity_unused, camera = _entity(hass, local)
    release = asyncio.Event()
    sent: list[bool] = []

    async def set_settings(*, sleep_mode: bool) -> None:
        if sleep_mode:
            await release.wait()
        sent.append(sleep_mode)

    camera.async_set_settings = AsyncMock(side_effect=set_settings)
    description = next(d for d in SWITCHES if d.key == "camera_power")
    switch = NanitSwitch(
        _entity_unused.coordinator, camera, description, camera_sleepers={}, power_locks={}
    )
    switch.async_write_ha_state = MagicMock()
    turn_off = hass.async_create_task(switch.async_turn_off())
    await asyncio.sleep(0)
    turn_on = hass.async_create_task(switch.async_turn_on())
    await asyncio.sleep(0)
    release.set()
    async with asyncio.timeout(5):
        await turn_off
        await turn_on
    assert sent == [True, False]


async def test_turn_off_queued_behind_a_wake_holds_readers_back(hass: HomeAssistant) -> None:
    """Readers stay away from the moment a sleep is asked for, even while it waits."""
    entity, camera, _switch, sent, release = await _shared_power(hass)
    gate = asyncio.Event()

    async def set_settings(*, sleep_mode: bool) -> None:
        if not sleep_mode:
            await gate.wait()
        sent.append(sleep_mode)

    camera.async_set_settings = AsyncMock(side_effect=set_settings)
    release.set()
    turn_on = hass.async_create_task(entity.async_turn_on())
    await asyncio.sleep(0)
    turn_off = hass.async_create_task(entity.async_turn_off())
    await asyncio.sleep(0)
    assert entity._sleep_requested is True
    assert entity._local is not None
    assert entity._local.channel.accepting is False
    gate.set()
    async with asyncio.timeout(5):
        await turn_on
        await turn_off
    assert sent == [False, True]
    assert entity._sleep_requested is False


async def _reporting_power(
    hass: HomeAssistant,
) -> tuple[NanitCameraEntity, Any, list[bool], list[bool | None], asyncio.Queue[Exception | None]]:
    """Return an entity and switch whose camera reports each command as aionanit does.

    Each command waits for an item from the queue, then fails with it or reports
    the new state before returning. The switch's written states are recorded.
    """
    entity, camera, switch, sent, release = await _shared_power(hass)
    release.set()
    answers: asyncio.Queue[Exception | None] = asyncio.Queue()

    async def set_settings(*, sleep_mode: bool) -> None:
        sent.append(sleep_mode)
        if (error := await answers.get()) is not None:
            raise error
        _report(switch, sleep_mode=sleep_mode)

    camera.async_set_settings = AsyncMock(side_effect=set_settings)
    shown: list[bool | None] = []

    def write_state() -> None:
        if not shown or shown[-1] != switch.is_on:
            shown.append(switch.is_on)

    switch.async_write_ha_state = MagicMock(side_effect=write_state)
    return entity, switch, sent, shown, answers


def _report(switch: Any, *, sleep_mode: bool) -> None:
    switch.coordinator.data = _camera_state(sleep_mode=sleep_mode)
    switch._handle_coordinator_update()


async def _start(hass: HomeAssistant, *commands: Any) -> list[asyncio.Task[None]]:
    tasks = []
    for command in commands:
        tasks.append(hass.async_create_task(command()))
        await asyncio.sleep(0)
    return tasks


async def test_queued_wake_shows_on_until_it_has_run(hass: HomeAssistant) -> None:
    """The sleep ahead of a wake reporting in doesn't show the switch as off."""
    _entity_unused, switch, sent, shown, answers = await _reporting_power(hass)
    switch._command_ts = time.monotonic()  # an earlier command's grace
    turn_off, turn_on = await _start(hass, switch.async_turn_off, switch.async_turn_on)
    _report(switch, sleep_mode=False)  # any push while the camera is still awake
    answers.put_nowait(None)
    async with asyncio.timeout(5):
        await turn_off
        _report(switch, sleep_mode=True)  # and one while the wake is in flight
        answers.put_nowait(None)
        await turn_on
    assert sent == [True, False]
    assert shown == [False, True]
    # The wake is confirmed, so a later sleep from the app shows at once.
    _report(switch, sleep_mode=True)
    assert switch.is_on is False


async def test_off_on_off_shows_off_through_the_last_sleep(hass: HomeAssistant) -> None:
    """The wake in the middle reporting in doesn't show the switch as on."""
    _entity_unused, switch, sent, shown, answers = await _reporting_power(hass)
    tasks = await _start(hass, switch.async_turn_off, switch.async_turn_on, switch.async_turn_off)
    for _ in tasks:
        answers.put_nowait(None)
    async with asyncio.timeout(5):
        await asyncio.gather(*tasks)
    assert sent == [True, False, True]
    assert shown == [False, True, False]


@pytest.mark.parametrize(
    ("answers_in_order", "states"),
    [
        pytest.param([RuntimeError("sleep"), None], [True, False, True], id="sleep_fails"),
        pytest.param([None, RuntimeError("wake")], [True, False, True, False], id="wake_fails"),
        pytest.param(
            [RuntimeError("sleep"), RuntimeError("wake")], [True, False, True], id="both_fail"
        ),
    ],
)
async def test_failed_power_commands_end_on_what_the_camera_reports(
    hass: HomeAssistant, answers_in_order: list[Exception | None], states: list[bool]
) -> None:
    """A failure doesn't replace a newer command, and the last one shows the camera's state."""
    _entity_unused, switch, sent, shown, answers = await _reporting_power(hass)
    _report(switch, sleep_mode=False)
    turn_off, turn_on = await _start(hass, switch.async_turn_off, switch.async_turn_on)
    async with asyncio.timeout(5):
        for task, answer in zip((turn_off, turn_on), answers_in_order, strict=True):
            answers.put_nowait(answer)
            with contextlib.suppress(RuntimeError):
                await task
            if task is turn_off:
                assert switch.is_on is True
    assert sent == [True, False]
    assert shown == states


async def test_failed_wake_keeps_showing_the_newer_sleep(hass: HomeAssistant) -> None:
    """On, off with a failed wake stays off while the sleep runs."""
    _entity_unused, switch, _sent, shown, answers = await _reporting_power(hass)
    _report(switch, sleep_mode=False)
    turn_on, turn_off = await _start(hass, switch.async_turn_on, switch.async_turn_off)
    async with asyncio.timeout(5):
        answers.put_nowait(RuntimeError("wake"))
        with pytest.raises(RuntimeError):
            await turn_on
        assert switch.is_on is False
        answers.put_nowait(None)
        await turn_off
    assert shown == [True, False]


async def test_cancelled_wake_stops_showing_once_the_sleep_ends(hass: HomeAssistant) -> None:
    """A queued wake that is cancelled was never sent, so the camera's state shows."""
    _entity_unused, switch, sent, shown, answers = await _reporting_power(hass)
    turn_off, turn_on = await _start(hass, switch.async_turn_off, switch.async_turn_on)
    turn_on.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn_on
    answers.put_nowait(None)
    async with asyncio.timeout(5):
        await turn_off
    assert sent == [True]
    assert shown == [False, True, False]


async def test_cancelled_last_command_shows_the_camera_state(hass: HomeAssistant) -> None:
    """A command cancelled in flight doesn't hold back what the camera reports."""
    _entity_unused, switch, _sent, shown, _answers = await _reporting_power(hass)
    _report(switch, sleep_mode=False)
    (turn_off,) = await _start(hass, switch.async_turn_off)
    turn_off.cancel()
    with pytest.raises(asyncio.CancelledError):
        await turn_off
    assert shown == [True, False, True]


@pytest.mark.parametrize("data", [None, _camera_state(sleep_mode=None)], ids=["none", "unknown"])
async def test_failed_command_without_a_report_goes_back(hass: HomeAssistant, data: Any) -> None:
    """With nothing reported, a failure shows what was shown before."""
    _entity_unused, switch, _sent, shown, answers = await _reporting_power(hass)
    _report(switch, sleep_mode=False)
    switch.coordinator.data = data
    answers.put_nowait(RuntimeError("sleep"))
    async with asyncio.timeout(5):
        with pytest.raises(RuntimeError):
            await switch.async_turn_off()
    assert shown == [True, False, True]


async def test_switch_still_writes_while_a_command_is_pending(hass: HomeAssistant) -> None:
    """Availability changes get through while a command holds back reports."""
    _entity_unused, switch, _sent, _shown, answers = await _reporting_power(hass)
    (turn_off,) = await _start(hass, switch.async_turn_off)
    writes = switch.async_write_ha_state.call_count
    _report(switch, sleep_mode=False)
    assert switch.async_write_ha_state.call_count == writes + 1
    assert switch.is_on is False
    answers.put_nowait(None)
    async with asyncio.timeout(5):
        await turn_off


@pytest.mark.parametrize("state", [True, False], ids=["wake", "sleep"])
@pytest.mark.parametrize("stale", [True, False], ids=["stale", "unknown"])
async def test_push_grace_starts_when_the_last_command_has_run(
    hass: HomeAssistant, state: bool, stale: bool
) -> None:
    """A command the camera hasn't reported holds back stale pushes from its end on."""
    from custom_components.nanit import switch as switch_module

    _entity_unused, camera, switch, _sent, release = await _shared_power(hass)
    release.set()
    clock = SimpleNamespace(now=1000.0)

    async def slow_command(*, sleep_mode: bool) -> None:
        clock.now += switch_module._COMMAND_GRACE_PERIOD + 5

    camera.async_set_settings = AsyncMock(side_effect=slow_command)
    with patch.object(switch_module, "time", SimpleNamespace(monotonic=lambda: clock.now)):
        switch.coordinator.data = _camera_state(sleep_mode=state if stale else None)
        async with asyncio.timeout(5):
            await (switch.async_turn_on() if state else switch.async_turn_off())
        _report(switch, sleep_mode=state)
        assert switch.is_on is state
        clock.now += switch_module._COMMAND_GRACE_PERIOD
        _report(switch, sleep_mode=state)
        assert switch.is_on is not state
