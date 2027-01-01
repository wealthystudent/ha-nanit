"""Tests for go2rtc's WebRTC on the cloud stream (Home Assistant's own go2rtc 1.10.0+)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sys
import time
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

# Camera imports pull in turbojpeg; stub it like test_entities.py does.
_ = sys.modules.setdefault("turbojpeg", MagicMock(TurboJPEG=MagicMock()))

from homeassistant.components.camera import Camera, StreamType
from homeassistant.components.camera import webrtc as camera_webrtc
from homeassistant.components.camera.const import DATA_CAMERA_PREFS
from homeassistant.components.camera.webrtc import WebRTCAnswer, WebRTCCandidate, WebRTCError
from homeassistant.components.go2rtc.const import HA_MANAGED_URL
from homeassistant.components.stream import Orientation
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import Entity
from homeassistant.setup import async_setup_component
from webrtc_models import RTCIceCandidateInit

from aionanit.models import ConnectionState
from custom_components.nanit import camera as camera_module
from custom_components.nanit import go2rtc as go2rtc_module
from custom_components.nanit.camera import NanitCameraEntity
from custom_components.nanit.go2rtc import LocalOnlyProvider, TrackedProvider
from custom_components.nanit.log_redaction import (
    async_install_stream_token_filter,
    async_remove_stream_token_filter,
)

from .test_entities import _camera_state
from .test_local_stream import (  # noqa: F401  (fixtures used by name)
    FLV_URL,
    _cancel_entity_timers,
    _cancel_pause_timers,
    _entity,
    _entry,
    _local_entry,
    _watched_stream,
    source_ip,
)

CLOUD_URL = "rtmps://cloud/url"
NEW_URL = "rtmps://cloud/url2"


@pytest.fixture(autouse=True)
def _modern_ha(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(go2rtc_module, "HA_VERSION", "2026.12.3")


class _Api:
    """Stands in for the session Home Assistant uses to reach go2rtc."""

    def __init__(self, version: Any = "1.10.0") -> None:
        self.connector: Any = MagicMock(spec=aiohttp.UnixConnector)
        self.version = version
        self.consumers: Any = []
        self.preloads: dict[str, Any] = {}
        self.preload_status = 200
        self.error: Exception | None = None
        self.status = self.stream_status = 200
        self.gate = asyncio.Event()
        self.gate.set()
        self.requests: list[Any] = []

    def get(self, url: Any, *, timeout: aiohttp.ClientTimeout) -> Any:
        assert timeout.total == 5
        self.requests.append(url)
        api = self

        class _Response:
            status = {
                "/api/streams": api.stream_status,
                "/api/preload": api.preload_status,
            }.get(url.path, api.status)

            def raise_for_status(self) -> None:
                if self.status >= 400:
                    raise aiohttp.ClientError("src=secret-token")

            async def json(self, *, content_type: str | None = "application/json") -> Any:
                # go2rtc's content type is not relied on.
                assert content_type is None
                if url.path == "/api":
                    return (
                        api.version
                        if not isinstance(api.version, str)
                        else {"version": api.version}
                    )
                if url.path == "/api/preload":
                    return api.preloads
                return {"producers": [], "consumers": api.consumers}

        class _Context:
            async def __aenter__(self) -> _Response:
                await api.gate.wait()
                if api.error is not None:
                    raise api.error
                return _Response()

            async def __aexit__(self, *_args: object) -> None:
                return None

        return _Context()

    @property
    def stream_reads(self) -> list[Any]:
        return [url for url in self.requests if url.path == "/api/streams"]


class _Go2rtc:
    """Core's go2rtc provider, as far as the camera uses it."""

    domain = "go2rtc"

    def __init__(self, events: list[Any], *, preload: bool = False) -> None:
        self.events = events
        self.preload = preload
        # What go2rtc's Preload reads right now.
        self.preload_source: str | None = None
        self.error: Exception | None = None
        self.register_gate = asyncio.Event()
        self.register_gate.set()
        self.unregister_gate = asyncio.Event()
        self.unregister_gate.set()
        self.closed: list[str] = []

    def async_is_supported(self, source: str) -> bool:
        return True

    async def async_handle_async_webrtc_offer(
        self, camera: Any, offer_sdp: str, session_id: str, send_message: Any
    ) -> None:
        source = await camera.stream_source()
        if source is None:
            send_message(WebRTCError("go2rtc_webrtc_offer_failed", "no source"))
        else:
            send_message(WebRTCAnswer(source))

    async_on_webrtc_candidate = AsyncMock()

    def async_close_session(self, session_id: str) -> None:
        self.closed.append(session_id)

    async def async_register_camera(self, camera: Any) -> None:
        self.events.append(("register", camera._stream_route()))
        await self.register_gate.wait()
        if self.error is not None:
            raise self.error
        if self.preload:
            source = await camera.stream_source()
            self.events.append(("preload", source))
            self.preload_source = source

    async def async_unregister_camera(self, camera: Any) -> None:
        self.events.append(("unregister",))
        await self.unregister_gate.wait()
        if self.error is not None:
            raise self.error
        self.preload_source = None


def _go2rtc_data(hass: HomeAssistant, api: _Api, url: str = HA_MANAGED_URL) -> None:
    hass.data["go2rtc"] = SimpleNamespace(url=url, session=api)


async def _supported(_hass: HomeAssistant, camera: Any, provider: Any) -> Any:
    """Pick like core: read the source, then ask the provider."""
    source = await camera.stream_source()
    return provider if source and provider and provider.async_is_supported(source) else None


def _real(entity: Any) -> Any:
    """The provider attached to ``entity``, without our wrapper."""
    provider = entity._webrtc_provider
    if isinstance(provider, (LocalOnlyProvider, TrackedProvider)):
        return provider.provider
    return provider


class _Rig:
    """A camera on the cloud route with go2rtc attached, and what happened to it."""

    def __init__(self, hass: HomeAssistant, *, route: str = "cloud", preload: bool = False) -> None:
        self.hass = hass
        self.api = _Api()
        _go2rtc_data(hass, self.api)
        self.events: list[Any] = []
        self.provider = _Go2rtc(self.events, preload=preload)
        self.local = _local_entry(hass, _entry(hass)).camera("cam_1")
        if route == "cloud":
            self.local.start_cooldown("test")
        self.entity, self.camera = _entity(hass, self.local)
        self.entity.entity_id = "camera.nursery"
        self.entity.platform = MagicMock(platform_name="nanit")
        self.camera.async_start_streaming = AsyncMock(
            side_effect=lambda **kw: self.events.append(("put", kw["rtmps_url"]))
        )

    def written(self, entity: Any) -> None:
        self.events.append(("write", entity.extra_state_attributes["stream_route"], _real(entity)))

    @property
    def puts(self) -> list[Any]:
        return [event for event in self.events if event[0] == "put"]

    @property
    def binds(self) -> list[Any]:
        return [event for event in self.events if event[0] in ("register", "unregister")]


@pytest.fixture
def rig_patches() -> Any:
    """Give every camera refresh the provider of the rig under test."""
    current: dict[str, _Rig] = {}

    async def supported(hass: HomeAssistant, camera: Any) -> Any:
        return await _supported(hass, camera, current["rig"].provider)

    with (
        patch(f"{Camera.__module__}.async_get_supported_provider", side_effect=supported),
        patch.object(
            NanitCameraEntity,
            "async_write_ha_state",
            autospec=True,
            side_effect=lambda self: current["rig"].written(self),
        ),
    ):
        yield current


async def _attached(rig_patches: Any, hass: HomeAssistant, **kwargs: Any) -> _Rig:
    rig = rig_patches["rig"] = _Rig(hass, **kwargs)
    await rig.entity.async_refresh_providers()
    await hass.async_block_till_done()
    assert _real(rig.entity) is rig.provider
    return rig


# ----------------------------------------------------------------------
# Which go2rtc can play the cloud stream
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("version", "plays"),
    [
        ("1.9.14", False),
        ("1.9.15", False),
        ("1.10.0", True),
        ("1.10.1", True),
        ("1.11.0", True),
        ("2.0.0", True),
        ("garbage", False),
        ("", False),
        ({"version": None}, False),
        ({"version": 110}, False),
        ({}, False),
        (["1.10.0"], False),
        (None, False),
    ],
)
async def test_go2rtc_version_decides(hass: HomeAssistant, version: Any, plays: bool) -> None:
    _go2rtc_data(hass, api := _Api(version))
    assert await go2rtc_module.async_go2rtc_plays_cloud(hass) is plays
    assert [str(url) for url in api.requests] == [f"{HA_MANAGED_URL}api"]


@pytest.mark.parametrize(
    "url",
    ["http://localhost:1984/", "http://127.0.0.1:11984/", "http://192.0.2.5:1984/", None, 5],
)
async def test_a_users_own_go2rtc_is_never_asked(hass: HomeAssistant, url: Any) -> None:
    _go2rtc_data(hass, api := _Api(), url)
    assert await go2rtc_module.async_go2rtc_plays_cloud(hass) is False
    assert await go2rtc_module.async_go2rtc_watched(hass, MagicMock()) is False
    assert api.requests == []


async def test_a_users_go2rtc_at_the_managed_url_is_told_apart(hass: HomeAssistant) -> None:
    _go2rtc_data(hass, api := _Api())
    assert await go2rtc_module.async_go2rtc_plays_cloud(hass) is True
    # And the answer kept for ours doesn't count for it.
    api.connector = MagicMock(spec=aiohttp.TCPConnector)
    assert await go2rtc_module.async_go2rtc_plays_cloud(hass) is False
    # Nor for a session that doesn't show how it connects.
    del api.connector
    assert await go2rtc_module.async_go2rtc_plays_cloud(hass) is False


async def test_an_error_answer_is_a_failed_read_and_logs_no_text(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    _go2rtc_data(hass, api := _Api())
    api.status = 401
    assert await go2rtc_module.async_go2rtc_plays_cloud(hass) is False
    assert "Could not read go2rtc's /api: ClientError" in caplog.text
    assert "secret-token" not in caplog.text


async def test_the_cameras_own_webrtc_never_asks_go2rtc(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = rig_patches["rig"] = _Rig(hass)
    rig.entity._native_provider = MagicMock(domain="nanit", session_count=0)
    await rig.entity.async_refresh_providers()
    assert rig.api.requests == []
    assert rig.entity._cloud_webrtc is False


async def test_without_go2rtc_nothing_is_offered(hass: HomeAssistant) -> None:
    assert await go2rtc_module.async_go2rtc_plays_cloud(hass) is False


@pytest.mark.parametrize(
    ("ha_version", "plays"),
    [("2026.8.3", False), ("2026.12.0", False), ("2026.12.1", True), ("2025.12.0", False)],
)
async def test_an_old_home_assistant_keeps_the_guard(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, ha_version: str, plays: bool
) -> None:
    monkeypatch.setattr(go2rtc_module, "HA_VERSION", ha_version)
    _go2rtc_data(hass, api := _Api())
    assert await go2rtc_module.async_go2rtc_plays_cloud(hass) is plays
    assert bool(api.requests) is plays


@pytest.mark.parametrize(
    "error", [TimeoutError(), aiohttp.ClientError("boom"), ValueError(), RuntimeError("closed")]
)
async def test_a_failed_read_is_asked_again_and_an_answer_is_kept(
    hass: HomeAssistant, error: Exception
) -> None:
    _go2rtc_data(hass, api := _Api())
    api.error = error
    assert await go2rtc_module.async_go2rtc_plays_cloud(hass) is False
    api.error = None
    assert await go2rtc_module.async_go2rtc_plays_cloud(hass) is True
    # Later failures don't take it back, and nothing asks any more.
    api.error = error
    assert await go2rtc_module.async_go2rtc_plays_cloud(hass) is True
    assert len(api.requests) == 2


@pytest.mark.parametrize(
    ("consumers", "watched"),
    [([], False), (None, False), ([{"format_name": "webrtc"}], True), ([{"id": 1}] * 2, True)],
)
async def test_watched_reads_the_cameras_consumers(
    hass: HomeAssistant, consumers: Any, watched: bool
) -> None:
    _go2rtc_data(hass, api := _Api())
    api.consumers = consumers
    camera = MagicMock(entity_id="camera.nursery", unique_id="cam 1")
    camera.platform.platform_name = "nanit"
    assert await go2rtc_module.async_go2rtc_watched(hass, camera) is watched
    url = api.requests[0]
    # Core's identifier is itself percent-encoded, and go2rtc has to read it so.
    assert url.path == "/api/streams"
    assert url.query["src"] == "nanit_cam%201"
    # A go2rtc that restarted has no such stream, so nobody watches it.
    api.stream_status = 404
    assert await go2rtc_module.async_go2rtc_watched(hass, camera) is False
    api.error = TimeoutError()
    assert await go2rtc_module.async_go2rtc_watched(hass, camera) is None


async def test_watched_looks_a_preload_up_by_itself(hass: HomeAssistant) -> None:
    _go2rtc_data(hass, api := _Api())
    camera = MagicMock(entity_id="camera.nursery", unique_id="cam 1")
    camera.platform.platform_name = "nanit"
    api.preloads = {"nanit_cam%202": {"consumer": {}, "query": "audio&video"}}
    assert await go2rtc_module.async_go2rtc_watched(hass, camera) is False
    api.preloads["nanit_cam%201"] = api.preloads.pop("nanit_cam%202")
    assert await go2rtc_module.async_go2rtc_watched(hass, camera) is True
    # Not read is not known, whatever the stream's readers were.
    api.preload_status = 500
    assert await go2rtc_module.async_go2rtc_watched(hass, camera) is None
    # A reader is enough by itself.
    api.consumers = [{"id": 1}]
    api.requests.clear()
    assert await go2rtc_module.async_go2rtc_watched(hass, camera) is True
    assert [url.path for url in api.requests] == ["/api/streams"]


# ----------------------------------------------------------------------
# Picking the provider
# ----------------------------------------------------------------------


async def test_the_cloud_pick_asks_nothing_of_the_camera(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    entity = rig.entity
    assert StreamType.WEB_RTC in entity.camera_capabilities.frontend_stream_types
    assert entity.extra_state_attributes == {"stream_route": "cloud"}
    rig.camera.async_start_streaming.assert_not_awaited()
    rig.camera.async_get_stream_rtmps_url.assert_not_awaited()
    assert entity._cached_stream_source is None
    assert entity._cancel_stream_expiry_timer is None
    assert entity._cancel_stream_keepalive_timer is None
    assert entity._provider_pick_task is None
    # Anyone else gets the real source, with the camera asked to push.
    assert await entity.stream_source() == CLOUD_URL
    assert rig.puts == [("put", CLOUD_URL)]


async def test_the_pick_source_has_the_scheme_and_no_token(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = rig_patches["rig"] = _Rig(hass)
    seen: list[str] = []
    by_the_pick: list[bool] = []

    def supported(source: str) -> bool:
        seen.append(source)
        return True

    rig.provider.async_is_supported = supported  # type: ignore[method-assign]
    original = rig.entity._local_stream_source

    def local_source() -> str | None:
        by_the_pick.append(rig.entity._provider_pick_task is asyncio.current_task())
        return original()

    with patch.object(rig.entity, "_local_stream_source", local_source):
        await rig.entity.async_refresh_providers()
    assert seen == ["rtmps://media-secured.nanit.com/nanit/"]
    assert by_the_pick == [True]


async def test_another_task_is_not_handed_the_pick_source(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = rig_patches["rig"] = _Rig(hass)
    entity = rig.entity
    entity._provider_pick_task = hass.async_create_task(asyncio.sleep(0))
    assert await entity.stream_source() == CLOUD_URL


async def test_a_preload_registered_on_cloud_starts_the_camera(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, preload=True)
    assert rig.puts == [("put", CLOUD_URL)]
    assert ("preload", CLOUD_URL) in rig.events


async def test_only_go2rtc_is_accepted_on_cloud(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = rig_patches["rig"] = _Rig(hass)
    rig.provider.domain = "other"
    await rig.entity.async_refresh_providers()
    assert rig.entity._webrtc_provider is None
    assert rig.binds == []
    # On the local route any provider is, as before.
    rig.local.cooldown_until = 0.0
    await rig.entity.async_refresh_providers()
    assert _real(rig.entity) is rig.provider


async def test_an_old_go2rtc_gets_no_cloud_stream(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = rig_patches["rig"] = _Rig(hass)
    rig.api.version = "1.9.14"
    await rig.entity.async_refresh_providers()
    assert rig.entity._webrtc_provider is None
    assert rig.binds == []
    assert rig.camera.async_start_streaming.await_count == 0


# ----------------------------------------------------------------------
# Route changes
# ----------------------------------------------------------------------


async def test_a_flip_publishes_and_then_registers_again(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, route="local")
    rig.events.clear()
    rig.provider.register_gate.clear()
    rig.entity._fall_back_to_cloud("test")
    await asyncio.sleep(0)
    # Published first, not waiting for the register: a Preload's asks the
    # camera, which may be why it fell back.
    expected = [("write", "cloud", rig.provider), ("unregister",), ("register", "cloud")]
    assert rig.events == expected
    rig.provider.register_gate.set()
    await hass.async_block_till_done()
    assert rig.events == expected
    rig.events.clear()

    rig.local.cooldown_until = 0.0
    rig.entity._handle_local_cooldown_end()
    await hass.async_block_till_done()
    assert rig.events == [
        ("write", "local", rig.provider),
        ("unregister",),
        ("register", "local"),
    ]
    assert not rig.entity._detached_providers


@pytest.mark.parametrize("route", ["local", "cloud"])
async def test_a_preload_moves_to_the_new_route(
    hass: HomeAssistant, rig_patches: Any, route: str
) -> None:
    rig = await _attached(rig_patches, hass, route=route, preload=True)
    rig.events.clear()
    if route == "local":
        rig.entity._fall_back_to_cloud("test")
        source = CLOUD_URL
    else:
        # The cloud push is live, so the camera already publishing skips the trial.
        rig.local.channel.publish_started(1, "192.0.2.7", lambda: None)
        await hass.async_block_till_done()
        source = FLV_URL
    await hass.async_block_till_done()
    assert [event for event in rig.events if event[0] == "preload"] == [("preload", source)]
    assert len(rig.binds) == 2


async def test_a_provider_error_still_publishes_and_hides_the_text(
    hass: HomeAssistant, rig_patches: Any, caplog: pytest.LogCaptureFixture
) -> None:
    rig = await _attached(rig_patches, hass, route="local")
    rig.provider.error = RuntimeError("src=secret-token")
    rig.entity._fall_back_to_cloud("test")
    await hass.async_block_till_done()
    assert rig.entity.extra_state_attributes == {"stream_route": "cloud"}
    assert _real(rig.entity) is rig.provider
    assert [event[0] for event in rig.binds[-2:]] == ["unregister", "register"]
    assert caplog.text.count("Error registering WebRTC again for camera.nursery") == 2
    assert "secret-token" not in caplog.text


@pytest.mark.parametrize(
    ("missing", "left"),
    [
        ("async_unregister_camera", ("register", "cloud")),
        ("async_register_camera", ("unregister",)),
    ],
)
async def test_a_step_the_provider_lacks_does_not_stop_the_other(
    hass: HomeAssistant,
    rig_patches: Any,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    missing: str,
    left: tuple[str, ...],
) -> None:
    rig = await _attached(rig_patches, hass, route="local")
    rig.events.clear()
    with monkeypatch.context() as patch:
        patch.delattr(type(rig.provider), missing)
        rig.entity._fall_back_to_cloud("test")
        await hass.async_block_till_done()
        # Settled, so nothing tries it over and over.
        rig.entity.async_write_ha_state()
        await hass.async_block_till_done()
    assert [event for event in rig.events if event[0] != "write"] == [left]
    assert caplog.text.count("Error registering WebRTC again for camera.nursery") == 1
    assert "AttributeError" in caplog.text
    # Nor later, since a hook that isn't there won't come back.
    assert rig.entity._rebind_due is False


async def test_a_refresh_on_an_unchanged_route_leaves_the_provider_alone(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    rig.events.clear()
    await rig.entity.async_refresh_providers()
    await hass.async_block_till_done()
    assert rig.events == []


@pytest.mark.parametrize("start", ["local", "cloud"])
async def test_a_route_that_moves_while_registering_converges(
    hass: HomeAssistant, rig_patches: Any, start: str
) -> None:
    rig = await _attached(rig_patches, hass, route=start)
    rig.events.clear()
    entity = rig.entity

    def to_cloud() -> None:
        entity._fall_back_to_cloud("test")

    def to_local() -> None:
        rig.local.cooldown_until = 0.0
        entity._handle_local_cooldown_end()

    first, back = (to_cloud, to_local) if start == "local" else (to_local, to_cloud)
    rig.provider.register_gate.clear()
    first()
    while ("register", "cloud" if start == "local" else "local") not in rig.events:
        await asyncio.sleep(0)
    back()
    rig.provider.register_gate.set()
    await hass.async_block_till_done()
    assert [event[0] for event in rig.binds] == ["unregister", "register"] * 2
    assert rig.binds[-1] == ("register", start)
    assert entity.extra_state_attributes == {"stream_route": start}
    assert entity._registered_route == start
    assert all(event[2] is rig.provider for event in rig.events if event[0] == "write")


async def test_a_core_refresh_whose_route_moved_is_followed_up(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    """A cooldown can lapse by the clock (a host suspend) before its timer fires."""
    rig = await _attached(rig_patches, hass, preload=True)
    rig.local.cooldown_until = 0.0
    rig.provider.register_gate.clear()
    refresh = hass.async_create_task(rig.entity.async_refresh_providers())
    while ("register", "local") not in rig.events:
        await asyncio.sleep(0)
    # Back on cloud, which is still the settled route.
    rig.entity._fall_back_to_cloud("test")
    rig.provider.register_gate.set()
    await refresh
    await hass.async_block_till_done()
    assert rig.entity._registered_route == "cloud"
    assert rig.provider.preload_source == CLOUD_URL


async def test_a_route_that_flips_away_and_back_registers_once_more(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, route="local", preload=True)
    entity = rig.entity
    stream_source = entity.stream_source

    async def flipping_source() -> str | None:
        # Local for just long enough to be read.
        entity.stream_source = stream_source  # type: ignore[method-assign]
        rig.local.cooldown_until = 0.0
        entity._write_route_state()
        source = await stream_source()
        rig.local.cooldown_until = time.monotonic() + 100
        entity._write_route_state()
        return source

    rig.provider.register_gate.clear()
    entity._fall_back_to_cloud("test")
    while ("register", "cloud") not in rig.events:
        await asyncio.sleep(0)
    entity.stream_source = flipping_source  # type: ignore[method-assign]
    rig.provider.register_gate.set()
    await hass.async_block_till_done()
    assert ("preload", FLV_URL) in rig.events
    assert rig.provider.preload_source == CLOUD_URL


async def test_a_flip_back_during_the_pick_moves_nobody(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, route="local")
    viewer = await _open(rig)
    rig.events.clear()

    def supported(_source: str) -> bool:
        if rig.entity._stream_route() == "cloud":
            rig.local.cooldown_until = 0.0
            rig.entity._handle_local_cooldown_end()
        return True

    rig.provider.async_is_supported = supported  # type: ignore[method-assign]
    rig.entity._fall_back_to_cloud("test")
    await hass.async_block_till_done()
    # The move to cloud goes on, without publishing it or telling the viewer,
    # who is on the route that is back.
    assert rig.binds[0] == ("unregister",)
    assert viewer.errors == []
    assert ("write", "cloud", rig.provider) not in rig.events
    assert rig.entity._registered_route == "local"


@pytest.mark.parametrize("cloud_webrtc", [True, False])
async def test_a_removal_unregisters_first_only_when_go2rtc_may_start_a_push(
    hass: HomeAssistant, rig_patches: Any, cloud_webrtc: bool
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.entity._cloud_webrtc = cloud_webrtc
    rig.camera.async_stop_streaming = AsyncMock(
        side_effect=lambda **_kw: rig.events.append(("stop",))
    )
    await rig.entity.async_will_remove_from_hass()
    order = [event[0] for event in rig.events if event[0] in ("stop", "unregister")]
    assert order[:2] == (["unregister", "stop"] if cloud_webrtc else ["stop", "unregister"])


async def test_core_dropping_the_provider_while_registering_unregisters_it(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    """Core's removal unregisters first, so a register finishing later would stay."""
    rig = await _attached(rig_patches, hass, route="local", preload=True)
    rig.events.clear()
    rig.provider.register_gate.clear()
    rig.entity._fall_back_to_cloud("test")
    while ("register", "cloud") not in rig.events:
        await asyncio.sleep(0)
    with patch.object(Entity, "async_internal_will_remove_from_hass", AsyncMock()):
        await rig.entity.async_internal_will_remove_from_hass()
    removal = hass.async_create_task(rig.entity.async_will_remove_from_hass())
    await asyncio.sleep(0)
    rig.provider.register_gate.set()
    await removal
    await hass.async_block_till_done()
    assert ("preload", CLOUD_URL) in rig.events
    assert rig.provider.preload_source is None
    assert not rig.entity._detached_providers
    # Nor does the push it started, or a timer, outlive the entity.
    assert rig.entity._cloud_push_url is None
    rig.camera.async_stop_streaming.assert_awaited_once()
    assert rig.entity._cancel_stream_keepalive_timer is None
    assert rig.entity._cancel_stream_expiry_timer is None


async def test_a_register_finishing_inside_cores_unregister_is_undone(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, route="local", preload=True)
    release = asyncio.Event()

    async def base_removal(entity: Any) -> None:
        # Core's unregister was answered, but it has not let go yet.
        await rig.provider.async_unregister_camera(entity)
        await release.wait()
        entity._webrtc_provider = None

    core = hass.async_create_task(base_removal(rig.entity))
    rig.entity._fall_back_to_cloud("test")
    while rig.provider.preload_source != CLOUD_URL:
        await asyncio.sleep(0)
    release.set()
    await core
    await rig.entity.async_will_remove_from_hass()
    assert rig.provider.preload_source is None


async def test_another_provider_leaves_at_once_on_a_flip(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = rig_patches["rig"] = _Rig(hass, route="local")
    rig.provider.domain = "other"
    await rig.entity.async_refresh_providers()
    assert _real(rig.entity) is rig.provider
    assert rig.entity._tracked_provider is None
    assert rig.entity._cloud_webrtc is True
    rig.entity._fall_back_to_cloud("test")
    assert rig.entity._webrtc_provider is None
    assert rig.entity.extra_state_attributes == {"stream_route": "cloud"}
    await hass.async_block_till_done()
    assert rig.entity._webrtc_provider is None
    assert [event[0] for event in rig.binds] == ["register", "unregister"]


async def test_a_local_pick_overtaken_by_a_missed_trial_gets_webrtc_back(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    entity = rig.entity
    trial_over = asyncio.Event()
    entity._local_trial_task = hass.async_create_task(trial_over.wait())  # type: ignore[assignment]
    rig.local.cooldown_until = 0.0
    # The pick for local waits for the trial, which then misses.
    entity._write_route_state()
    await asyncio.sleep(0)
    assert entity._provider_lock.locked()
    entity._fall_back_to_cloud("test")
    trial_over.set()
    await hass.async_block_till_done()
    assert _real(entity) is rig.provider
    assert entity._route_settled("cloud")
    assert entity.extra_state_attributes == {"stream_route": "cloud"}


async def test_a_flip_before_go2rtc_answered_keeps_the_preload(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = rig_patches["rig"] = _Rig(hass, route="local", preload=True)
    rig.api.error = TimeoutError()
    await rig.entity.async_refresh_providers()
    assert rig.entity._cloud_webrtc is False
    rig.api.error = None
    rig.provider.unregister_gate.clear()
    with patch.object(rig.entity, "_ensure_route_task"):
        rig.entity._fall_back_to_cloud("test")
    assert [p.provider for p in rig.entity._detached_providers] == [rig.provider]
    # Core refreshes before the route task has told the provider.
    refresh = hass.async_create_task(rig.entity.async_refresh_providers())
    rig.provider.unregister_gate.set()
    await refresh
    rig.entity._write_route_state()
    await hass.async_block_till_done()
    assert _real(rig.entity) is rig.provider
    assert rig.provider.preload_source == CLOUD_URL


async def test_core_dropping_the_provider_first_skips_the_register(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, route="local")
    rig.events.clear()
    rig.provider.unregister_gate.clear()
    rig.entity._fall_back_to_cloud("test")
    while ("unregister",) not in rig.events:
        await asyncio.sleep(0)
    rig.entity._webrtc_provider = None
    rig.provider.unregister_gate.set()
    removal = hass.async_create_task(rig.entity.async_will_remove_from_hass())
    await removal
    assert not [event for event in rig.binds if event[0] == "register"]


# ----------------------------------------------------------------------
# Keeping the camera pushing for WebRTC viewers
# ----------------------------------------------------------------------


async def _viewed(rig: _Rig, hass: HomeAssistant) -> None:
    """A WebRTC viewer opened the cloud stream."""
    assert await rig.entity.stream_source() == CLOUD_URL
    rig.api.consumers = [{"format_name": "webrtc"}]
    rig.events.clear()
    rig.api.requests.clear()


async def test_webrtc_viewers_keep_the_camera_pushing(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    assert rig.puts == [("put", CLOUD_URL)]
    assert rig.camera.async_start_streaming.await_args.kwargs["reconnect_on_failure"] is False
    assert rig.entity._cancel_stream_keepalive_timer is not None


async def test_without_viewers_the_camera_is_left_to_lapse(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.api.consumers = []
    rig.entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    assert len(rig.api.stream_reads) == 1
    rig.api.consumers = [{"format_name": "webrtc"}]
    rig.api.error = TimeoutError()
    rig.entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    assert rig.puts == []


@pytest.mark.parametrize("change", ["renewed", "dropped", "asleep"])
async def test_a_keepalive_overtaken_while_asking_sends_nothing(
    hass: HomeAssistant, rig_patches: Any, change: str
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.api.gate.clear()
    rig.entity._handle_stream_keepalive()
    await asyncio.sleep(0)
    if change == "asleep":
        rig.entity.coordinator.data = _camera_state(sleep_mode=True)
    else:
        rig.entity._cached_stream_source = NEW_URL if change == "renewed" else None
    rig.api.gate.set()
    with patch.object(
        NanitCameraEntity, "_async_start_streaming_safe", AsyncMock(return_value=True)
    ) as start:
        await hass.async_block_till_done()
    start.assert_not_awaited()


async def test_hls_viewers_need_no_question(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.entity.stream = _watched_stream()
    rig.entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    assert rig.puts == [("put", CLOUD_URL)]
    assert rig.api.stream_reads == []


@pytest.mark.parametrize("why", ["old go2rtc", "asleep", "local"])
async def test_go2rtc_is_not_asked_when_it_cannot_be_on_cloud(
    hass: HomeAssistant, rig_patches: Any, why: str
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    if why == "old go2rtc":
        rig.entity._cloud_webrtc = False
    elif why == "asleep":
        rig.entity.coordinator.data = _camera_state(sleep_mode=True)
    else:
        rig.entity._registered_route = "local"
    rig.entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    assert rig.api.stream_reads == []
    assert rig.puts == []


# ----------------------------------------------------------------------
# Renewing the source before its token expires
# ----------------------------------------------------------------------


def _age_source(rig: _Rig) -> None:
    """Make the source due for a renewal."""
    started = time.monotonic() - camera_module._STREAM_SOURCE_MAX_AGE
    rig.entity._stream_source_started_at = started
    if rig.entity._renewal_retry_at == 0.0:
        # No retry yet. On a machine that just booted, 0.0 would be after it.
        rig.entity._renewal_retry_at = started - 1


def _expire(rig: _Rig) -> None:
    """Fire the renewal timer now."""
    assert rig.entity._cancel_stream_expiry_timer is not None
    rig.entity._cancel_stream_expiry_timer()
    rig.entity._handle_stream_expiry()


def _renew_to(rig: _Rig, url: str) -> None:
    rig.camera.async_get_stream_rtmps_url = AsyncMock(return_value=url)


async def test_webrtc_viewers_get_the_renewed_source(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = await _attached(rig_patches, hass, preload=True)
    await _viewed(rig, hass)
    _renew_to(rig, NEW_URL)
    _expire(rig)
    await hass.async_block_till_done()
    # Asked for and cached first, so what registers again finds the new one.
    assert rig.events == [
        ("put", NEW_URL),
        ("unregister",),
        ("register", "cloud"),
        ("put", NEW_URL),
        ("preload", NEW_URL),
    ]
    assert rig.entity._cached_stream_source == NEW_URL
    assert rig.camera.async_get_stream_rtmps_url.await_count == 1
    assert rig.entity._cancel_stream_expiry_timer is not None
    assert rig.entity._cancel_stream_keepalive_timer is not None
    assert rig.entity._route_settled("cloud")


async def test_an_unchanged_source_interrupts_nobody(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    _expire(rig)
    await hass.async_block_till_done()
    assert rig.events == [("put", CLOUD_URL)]


async def test_hls_and_webrtc_viewers_are_both_moved(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.entity.stream = stream = _watched_stream()
    _renew_to(rig, NEW_URL)
    _expire(rig)
    await hass.async_block_till_done()
    stream.update_source.assert_called_once_with(NEW_URL)
    assert rig.events == [("put", NEW_URL), ("unregister",), ("register", "cloud")]


async def test_hls_viewers_alone_do_not_touch_webrtc(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.api.consumers = []
    rig.entity.stream = stream = _watched_stream()
    _renew_to(rig, NEW_URL)
    _expire(rig)
    await hass.async_block_till_done()
    stream.update_source.assert_called_once_with(NEW_URL)
    assert rig.binds == []


async def test_an_idle_hls_stream_is_dropped_on_a_webrtc_renewal(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.entity.stream = stream = _watched_stream()
    stream.outputs.return_value = {}
    _renew_to(rig, NEW_URL)
    _expire(rig)
    await hass.async_block_till_done()
    assert rig.entity.stream is None
    stream.update_source.assert_not_called()
    stream.stop.assert_awaited_once()
    assert rig.entity._cached_stream_source == NEW_URL


async def test_an_hls_stream_that_got_a_viewer_meanwhile_is_moved(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.entity.stream = stream = _watched_stream()
    stream.outputs.return_value = {}

    async def new_url() -> str:
        stream.outputs.return_value = {"hls": object()}
        return NEW_URL

    rig.camera.async_get_stream_rtmps_url = AsyncMock(side_effect=new_url)
    _expire(rig)
    await hass.async_block_till_done()
    stream.update_source.assert_called_once_with(NEW_URL)
    assert rig.entity.stream is stream


async def test_an_hls_stream_discarded_meanwhile_does_not_stop_the_renewal(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.entity.stream = stream = _watched_stream()

    async def new_url() -> str:
        rig.entity.stream = None
        return NEW_URL

    rig.camera.async_get_stream_rtmps_url = AsyncMock(side_effect=new_url)
    _expire(rig)
    await hass.async_block_till_done()
    stream.update_source.assert_not_called()
    assert rig.entity._cached_stream_source == NEW_URL
    assert rig.binds == [("unregister",), ("register", "cloud")]


async def test_nobody_watching_drops_the_source(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.api.consumers = []
    _expire(rig)
    await hass.async_block_till_done()
    assert rig.events == []
    assert rig.entity._cached_stream_source is None
    assert rig.entity._cancel_stream_keepalive_timer is None


async def test_a_go2rtc_that_does_not_answer_is_asked_again(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    _renew_to(rig, NEW_URL)
    rig.api.error = TimeoutError()
    with patch.object(camera_module, "async_call_later") as later:
        _expire(rig)
        await hass.async_block_till_done()
    assert rig.events == []
    assert rig.entity._cached_stream_source == CLOUD_URL
    assert rig.entity._cancel_stream_keepalive_timer is not None
    assert [call.args[1] for call in later.call_args_list] == [60.0]
    # The camera's updates meanwhile don't ask again before that.
    _age_source(rig)
    reads = len(rig.api.stream_reads)
    for _ in range(3):
        rig.entity._handle_coordinator_update()
        await hass.async_block_till_done()
    assert len(rig.api.stream_reads) == reads
    rig.api.error = None
    rig.events.clear()
    rig.entity._handle_stream_expiry()
    await hass.async_block_till_done()
    assert rig.events == [("put", NEW_URL), ("unregister",), ("register", "cloud")]


async def test_a_go2rtc_that_does_not_answer_does_not_hold_up_hls(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.entity.stream = stream = _watched_stream()
    _renew_to(rig, NEW_URL)
    rig.api.error = TimeoutError()
    _expire(rig)
    await hass.async_block_till_done()
    stream.update_source.assert_called_once_with(NEW_URL)
    assert rig.binds == [("unregister",), ("register", "cloud")]


async def test_a_reset_has_go2rtc_ask_again_before_it_returns(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, preload=True)
    await _viewed(rig, hass)
    rig.provider.register_gate.clear()
    reset = hass.async_create_task(rig.entity.async_reset_stream())
    await asyncio.sleep(0.01)
    assert rig.binds == [("unregister",), ("register", "cloud")]
    assert not reset.done()
    rig.provider.register_gate.set()
    await reset
    assert rig.events[-1] == ("preload", CLOUD_URL)
    assert rig.entity._cached_stream_source == CLOUD_URL
    assert rig.entity._cancel_stream_keepalive_timer is not None


async def test_a_reset_during_a_register_is_not_lost(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.provider.register_gate.clear()
    rig.entity._request_rebind()
    while ("register", "cloud") not in rig.events:
        await asyncio.sleep(0)
    # A viewer is back already, and the reset drops the source it got.
    assert await rig.entity.stream_source() == CLOUD_URL
    reset = hass.async_create_task(rig.entity.async_reset_stream())
    await asyncio.sleep(0)
    rig.provider.register_gate.set()
    await reset
    await hass.async_block_till_done()
    assert rig.binds == [("unregister",), ("register", "cloud")] * 2


async def test_a_reset_waits_only_so_long_for_go2rtc(
    hass: HomeAssistant, rig_patches: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(camera_module, "_PROVIDER_REFRESH_WAIT", 0.02)
    rig = await _attached(rig_patches, hass)
    rig.provider.register_gate.clear()
    async with asyncio.timeout(2):
        await rig.entity.async_reset_stream()
    rig.provider.register_gate.set()
    await hass.async_block_till_done()


async def test_turning_on_a_camera_already_on_has_go2rtc_ask_again(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, preload=True)
    await _viewed(rig, hass)
    rig.camera.async_set_settings = AsyncMock()
    await rig.entity.async_turn_on()
    await hass.async_block_till_done()
    assert rig.events[-1] == ("preload", CLOUD_URL)
    rig.events.clear()
    # From sleep the wake does it, since a refresh now would find no source.
    rig.entity.coordinator.data = _camera_state(sleep_mode=True)
    await rig.entity.async_turn_on()
    await hass.async_block_till_done()
    assert rig.events == []
    assert _real(rig.entity) is rig.provider


@pytest.mark.parametrize("why", ["local", "old go2rtc"])
async def test_a_reset_leaves_go2rtc_alone_off_the_cloud(
    hass: HomeAssistant, rig_patches: Any, why: str
) -> None:
    rig = await _attached(rig_patches, hass, route="local")
    if why == "old go2rtc":
        rig.entity._cloud_webrtc = False
    rig.events.clear()
    await rig.entity.async_reset_stream()
    await hass.async_block_till_done()
    assert rig.events == []


@pytest.mark.parametrize("url", [CLOUD_URL, NEW_URL])
async def test_a_viewer_arriving_while_go2rtc_is_asked_keeps_its_source(
    hass: HomeAssistant, rig_patches: Any, url: str
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.api.consumers = []
    rig.api.gate.clear()
    _expire(rig)
    await asyncio.sleep(0)
    _renew_to(rig, url)
    _age_source(rig)
    assert await rig.entity.stream_source() == url
    rig.api.gate.set()
    await hass.async_block_till_done()
    assert rig.entity._cached_stream_source == url
    assert rig.entity._cancel_stream_keepalive_timer is not None


async def test_a_renewal_overtaken_by_local_leaves_no_cloud_source(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    _renew_to(rig, NEW_URL)

    async def start(**_kwargs: Any) -> None:
        # The pause lapses by the clock, with the camera publishing locally.
        rig.local.channel._publisher_id = 9
        rig.local.cooldown_until = 0.0

    rig.camera.async_start_streaming = AsyncMock(side_effect=start)
    _expire(rig)
    await hass.async_block_till_done()
    assert rig.entity._cached_stream_source is None
    assert rig.entity._registered_route == "local"
    assert rig.entity.extra_state_attributes == {"stream_route": "local"}


async def test_a_request_during_the_pick_costs_one_register(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    rig.events.clear()

    def supported(_source: str) -> bool:
        if not rig.entity._rebind_requests:
            rig.entity._request_rebind()
        return True

    rig.provider.async_is_supported = supported  # type: ignore[method-assign]
    await rig.entity.async_refresh_providers()
    await hass.async_block_till_done()
    assert rig.binds == [("unregister",), ("register", "cloud")]


async def test_a_renewal_during_a_register_registers_once_more(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.provider.register_gate.clear()
    rig.entity._request_rebind()
    while ("register", "cloud") not in rig.events:
        await asyncio.sleep(0)
    # What registers now may already have read the old source.
    rig.entity._request_rebind()
    rig.provider.register_gate.set()
    await hass.async_block_till_done()
    assert rig.binds == [("unregister",), ("register", "cloud")] * 2
    assert rig.entity._registered_route == "cloud"
    assert rig.entity._route_settled("cloud")


async def test_the_end_of_a_cooldown_tries_local_before_moving_webrtc_viewers(
    hass: HomeAssistant,
    rig_patches: Any,
    source_ip: Any,  # noqa: F811
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    release = asyncio.Event()

    async def publish(_timeout: float) -> bool:
        await release.wait()
        rig.local.channel.publish_started(1, "192.0.2.7", lambda: None)
        return True

    rig.local.channel.wait_for_publish = AsyncMock(side_effect=publish)
    rig.local.cooldown_until = 0.0
    rig.entity._handle_local_cooldown_end()
    await asyncio.sleep(0.01)
    assert rig.entity._local_trial_running()
    assert rig.binds == []
    assert rig.entity.extra_state_attributes == {"stream_route": "cloud"}
    release.set()
    await hass.async_block_till_done()
    assert rig.binds == [("unregister",), ("register", "local")]
    assert rig.entity.extra_state_attributes == {"stream_route": "local"}
    assert await rig.entity.stream_source() == FLV_URL


# ----------------------------------------------------------------------
# Sleep and wake
# ----------------------------------------------------------------------


def _set_on(rig: _Rig, on: bool) -> None:
    rig.entity.coordinator.data = _camera_state(sleep_mode=not on)
    rig.entity._handle_coordinator_update()


@pytest.mark.parametrize("refreshed_asleep", [False, True])
async def test_a_wake_has_go2rtc_ask_again(
    hass: HomeAssistant, rig_patches: Any, refreshed_asleep: bool
) -> None:
    rig = await _attached(rig_patches, hass, preload=True)
    _set_on(rig, True)
    await _viewed(rig, hass)
    _set_on(rig, False)
    if refreshed_asleep:
        await rig.entity.async_refresh_providers()
        assert rig.entity._webrtc_provider is None
    await hass.async_block_till_done()
    assert rig.puts == []
    _set_on(rig, True)
    await hass.async_block_till_done()
    assert _real(rig.entity) is rig.provider
    assert [event[0] for event in rig.binds] == ["unregister", "register"]
    assert ("preload", CLOUD_URL) in rig.events
    assert rig.entity._cached_stream_source == CLOUD_URL
    # Only the wake does it, not every update after it.
    rig.events.clear()
    _set_on(rig, True)
    await hass.async_block_till_done()
    assert rig.binds == []


async def test_a_wake_during_the_refresh_that_takes_webrtc_off(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, route="local")
    _set_on(rig, True)
    _set_on(rig, False)
    rig.events.clear()
    rig.provider.unregister_gate.clear()
    rig.entity._fall_back_to_cloud("test")
    await asyncio.sleep(0)
    # The pick found no source, and core is taking go2rtc off.
    assert rig.binds == [("unregister",)]
    _set_on(rig, True)
    rig.provider.unregister_gate.set()
    await hass.async_block_till_done()
    assert _real(rig.entity) is rig.provider
    assert rig.entity._registered_route == "cloud"


async def test_a_wake_with_an_old_go2rtc_changes_nothing(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = rig_patches["rig"] = _Rig(hass)
    rig.api.version = "1.9.14"
    await rig.entity.async_refresh_providers()
    _set_on(rig, True)
    _set_on(rig, False)
    _set_on(rig, True)
    await hass.async_block_till_done()
    assert rig.entity._route_refresh_task is None
    assert rig.binds == []


async def test_another_provider_is_off_before_its_unregister_returns(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = rig_patches["rig"] = _Rig(hass, route="local")
    rig.provider.domain = "other"
    await rig.entity.async_refresh_providers()
    assert rig.entity._cloud_webrtc is True
    # A player can offer again while the call runs.
    rig.provider.unregister_gate.clear()
    rig.entity._fall_back_to_cloud("test")
    assert rig.binds[-1] == ("unregister",)
    assert rig.entity._webrtc_provider is None
    assert rig.entity.extra_state_attributes == {"stream_route": "cloud"}
    rig.provider.unregister_gate.set()
    await hass.async_block_till_done()
    assert [event[0] for event in rig.binds] == ["register", "unregister"]


async def test_a_local_pick_by_core_overtaken_by_a_missed_trial_gets_webrtc_back(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    entity = rig.entity
    trial_over = asyncio.Event()
    entity._local_trial_task = hass.async_create_task(trial_over.wait())  # type: ignore[assignment]
    rig.local.cooldown_until = 0.0
    # Core refreshes, so no route task is about to pick again.
    refresh = hass.async_create_task(entity.async_refresh_providers())
    await asyncio.sleep(0)
    assert entity._provider_lock.locked()
    entity._fall_back_to_cloud("test")
    assert entity._route_refresh_task is None or entity._route_refresh_task.done()
    trial_over.set()
    await refresh
    await hass.async_block_till_done()
    assert _real(entity) is rig.provider
    assert entity._route_settled("cloud")


async def test_a_wake_during_the_first_register_registers_once_more(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = rig_patches["rig"] = _Rig(hass, preload=True)
    _set_on(rig, True)
    rig.provider.register_gate.clear()
    refresh = hass.async_create_task(rig.entity.async_refresh_providers())
    while ("register", "cloud") not in rig.events:
        await asyncio.sleep(0)
    # A nap while core registers it: what registers may have read the old source.
    _set_on(rig, False)
    _set_on(rig, True)
    rig.provider.register_gate.set()
    await refresh
    await hass.async_block_till_done()
    assert [event[0] for event in rig.binds] == ["register", "unregister", "register"]
    assert rig.entity._route_settled("cloud")


async def test_only_a_wake_registers_again(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = await _attached(rig_patches, hass)
    rig.events.clear()
    # The first update after startup is no wake, and falling asleep isn't either.
    for on in (True, False, False):
        _set_on(rig, on)
        await hass.async_block_till_done()
        assert rig.binds == []
    assert _real(rig.entity) is rig.provider


async def test_a_wake_on_the_local_route_never_reports_cloud(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, route="local")
    _set_on(rig, True)
    _set_on(rig, False)
    rig.events.clear()
    _set_on(rig, True)
    await hass.async_block_till_done()
    assert rig.binds == [("unregister",), ("register", "local")]
    assert [event for event in rig.events if event[0] == "write" and event[1] != "local"] == []


@pytest.mark.parametrize("why", ["old go2rtc", "local"])
async def test_a_renewal_asks_go2rtc_only_when_it_can_be_on_cloud(
    hass: HomeAssistant, rig_patches: Any, why: str
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    if why == "old go2rtc":
        rig.entity._cloud_webrtc = False
    else:
        rig.entity._registered_route = "local"
    # An answer that never comes must not keep the source from being dropped.
    rig.api.error = TimeoutError()
    _expire(rig)
    await hass.async_block_till_done()
    assert rig.api.stream_reads == []
    assert rig.entity._cached_stream_source is None


async def test_a_reset_registers_again_before_the_old_stream_has_stopped(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.entity.stream = stream = _watched_stream()
    stopped = asyncio.Event()
    stream.stop.side_effect = stopped.wait
    reset = hass.async_create_task(rig.entity.async_reset_stream())
    await asyncio.sleep(0)
    # Later, it would close a player that opened during the stop.
    assert rig.binds == [("unregister",), ("register", "cloud")]
    stopped.set()
    await reset


@pytest.mark.parametrize("fails", ["url", "put"])
async def test_a_failed_renewal_is_tried_again_for_go2rtc(
    hass: HomeAssistant, rig_patches: Any, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    monkeypatch.setattr(camera_module, "_STREAM_RETRY_DELAY", 0.0)
    rig = await _attached(rig_patches, hass, preload=True)
    await _viewed(rig, hass)
    _renew_to(rig, NEW_URL)
    get_url, start = rig.camera.async_get_stream_rtmps_url, rig.camera.async_start_streaming
    if fails == "url":
        rig.camera.async_get_stream_rtmps_url = AsyncMock(side_effect=RuntimeError)
    else:
        rig.camera.async_start_streaming = AsyncMock(side_effect=RuntimeError)
    _expire(rig)
    await hass.async_block_till_done()
    # Nothing is dropped: a Preload would never ask for a source again.
    assert rig.binds == []
    assert rig.entity._cached_stream_source == CLOUD_URL
    assert rig.entity._cancel_stream_keepalive_timer is not None
    assert rig.entity._renewal_retry_at == pytest.approx(time.monotonic() + 300, abs=5)
    rig.camera.async_get_stream_rtmps_url, rig.camera.async_start_streaming = get_url, start
    _expire(rig)
    await hass.async_block_till_done()
    assert rig.provider.preload_source == NEW_URL
    assert rig.entity._cached_stream_source == NEW_URL


def _set_connected(rig: _Rig, connected: bool) -> None:
    state = ConnectionState.CONNECTED if connected else ConnectionState.DISCONNECTED
    data = _camera_state()
    data = replace(data, connection=replace(data.connection, state=state))
    rig.entity.coordinator.data = data
    rig.entity._handle_coordinator_update()


async def test_only_the_first_try_of_a_renewal_may_reconnect(
    hass: HomeAssistant, rig_patches: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(camera_module, "_STREAM_RETRY_DELAY", 0.0)
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    start = rig.camera.async_start_streaming = AsyncMock(side_effect=RuntimeError)
    for reconnect in (True, False, False):
        start.reset_mock()
        _expire(rig)
        await hass.async_block_till_done()
        assert start.await_count == 3
        assert start.await_args.kwargs.get("reconnect_on_failure", True) is reconnect


async def test_a_renewal_on_a_reconnect_does_not_reconnect_again(
    hass: HomeAssistant, rig_patches: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed send that reconnects would come straight back here."""
    monkeypatch.setattr(camera_module, "_STREAM_RETRY_DELAY", 0.0)
    rig = await _attached(rig_patches, hass)
    _set_connected(rig, True)
    await _viewed(rig, hass)
    _age_source(rig)
    start = rig.camera.async_start_streaming = AsyncMock(side_effect=RuntimeError)
    _expire(rig)
    await hass.async_block_till_done()
    assert "reconnect_on_failure" not in start.await_args.kwargs
    for _ in range(2):
        start.reset_mock()
        _set_connected(rig, False)
        _set_connected(rig, True)
        await hass.async_block_till_done()
        assert start.await_count == 3
        assert start.await_args.kwargs["reconnect_on_failure"] is False


async def test_a_fresh_source_gets_a_first_try_again(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.entity._schedule_renewal_retry(300)
    rig.entity._cache_cloud_source(NEW_URL)
    assert rig.entity._renewal_retry_at < rig.entity._stream_source_started_at


async def test_a_route_seen_first_during_a_core_refresh_is_followed_up(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    rig.entity._seen_route = None
    rig.entity._registered_route = "local"
    rig.provider.register_gate.clear()
    refresh = hass.async_create_task(rig.entity.async_refresh_providers())
    await asyncio.sleep(0)
    # Counted, and with no route task to follow it up yet.
    with patch.object(rig.entity, "_ensure_route_task"):
        rig.entity._write_route_state()
    rig.provider.register_gate.set()
    await refresh
    await hass.async_block_till_done()
    assert rig.entity._registered_route == "cloud"
    assert rig.entity._route_settled("cloud")


async def test_an_unreachable_camera_is_left_alone_until_it_is_back(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, preload=True)
    _set_connected(rig, True)
    await _viewed(rig, hass)
    _renew_to(rig, NEW_URL)
    _set_connected(rig, False)
    rig.entity._handle_stream_keepalive()
    _expire(rig)
    await hass.async_block_till_done()
    assert rig.puts == []
    rig.camera.async_get_stream_rtmps_url.assert_not_awaited()
    assert rig.entity._cached_stream_source == CLOUD_URL
    assert rig.entity._cancel_stream_expiry_timer is not None
    _set_connected(rig, True)
    await hass.async_block_till_done()
    assert rig.puts == [("put", CLOUD_URL)]
    _expire(rig)
    await hass.async_block_till_done()
    assert rig.provider.preload_source == NEW_URL


@pytest.mark.parametrize("cached", [False, True])
async def test_a_preload_whose_start_failed_is_set_up_once_the_camera_is_back(
    hass: HomeAssistant, rig_patches: Any, monkeypatch: pytest.MonkeyPatch, cached: bool
) -> None:
    monkeypatch.setattr(camera_module, "_STREAM_RETRY_DELAY", 0.0)
    rig = await _attached(rig_patches, hass, route="local", preload=True)
    start = rig.camera.async_start_streaming
    if cached:
        rig.entity._cache_cloud_source(CLOUD_URL)
    _set_connected(rig, False)
    rig.camera.async_start_streaming = AsyncMock(side_effect=RuntimeError)
    rig.entity._fall_back_to_cloud("test")
    await hass.async_block_till_done()
    assert rig.provider.preload_source is None
    rig.camera.async_start_streaming = start
    # Not while it is still away.
    rig.events.clear()
    rig.entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    assert rig.binds == []
    _set_connected(rig, True)
    await hass.async_block_till_done()
    assert rig.provider.preload_source == CLOUD_URL
    assert rig.entity._rebind_due is False


@pytest.mark.parametrize("fails", ["url", "put"])
async def test_a_preload_whose_start_failed_is_tried_again_while_connected(
    hass: HomeAssistant, rig_patches: Any, monkeypatch: pytest.MonkeyPatch, fails: str
) -> None:
    monkeypatch.setattr(camera_module, "_STREAM_RETRY_DELAY", 0.0)
    rig = await _attached(rig_patches, hass, route="local", preload=True)
    name = "async_get_stream_rtmps_url" if fails == "url" else "async_start_streaming"
    working = getattr(rig.camera, name)
    setattr(rig.camera, name, AsyncMock(side_effect=RuntimeError))
    rig.entity._fall_back_to_cloud("test")
    await hass.async_block_till_done()
    assert rig.provider.preload_source is None
    if fails == "put":
        # Nobody asked for this start, so it must not reconnect.
        failed = rig.camera.async_start_streaming
        assert failed.await_args.kwargs["reconnect_on_failure"] is False
    # Nothing else is cached or due, so this timer is all that brings it back.
    assert rig.entity._cancel_stream_keepalive_timer is not None
    setattr(rig.camera, name, working)
    rig.entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    assert rig.provider.preload_source == CLOUD_URL


async def test_a_failed_register_with_a_cached_source(
    hass: HomeAssistant, rig_patches: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(camera_module, "_STREAM_RETRY_DELAY", 0.0)
    rig = await _attached(rig_patches, hass, preload=True)
    await _viewed(rig, hass)
    start = rig.camera.async_start_streaming = AsyncMock(side_effect=RuntimeError)
    with patch.object(camera_module, "async_call_later") as later:
        rig.entity._request_rebind()
        await hass.async_block_till_done()
    assert start.await_count == 3
    assert all(c.kwargs["reconnect_on_failure"] is False for c in start.await_args_list)
    # The keepalive already running is what brings the Preload back.
    later.assert_not_called()
    assert rig.entity._rebind_due is True


def _tick(rig: _Rig) -> None:
    """Fire the keepalive timer now."""
    assert rig.entity._cancel_stream_keepalive_timer is not None
    rig.entity._handle_stream_keepalive()


@pytest.mark.parametrize("route", ["local", "cloud"])
async def test_a_failed_register_is_tried_again(
    hass: HomeAssistant, rig_patches: Any, caplog: pytest.LogCaptureFixture, route: str
) -> None:
    rig = await _attached(rig_patches, hass, route="cloud" if route == "local" else "local")
    _set_preload(rig, True)
    register = rig.provider.async_register_camera
    failing = AsyncMock(side_effect=aiohttp.ClientError("src=secret-token"))
    rig.provider.async_register_camera = failing  # type: ignore[method-assign]
    _move(rig, route)
    await hass.async_block_till_done()
    assert rig.provider.preload_source is None
    # go2rtc stays down. Each tick tries once, and nothing runs in between.
    for attempt in (1, 2, 3):
        assert failing.await_count == attempt
        assert rig.entity._route_refresh_task.done()
        _tick(rig)
        await hass.async_block_till_done()
    assert caplog.text.count("Error registering WebRTC again for camera.nursery: ClientError") == 4
    assert "secret-token" not in caplog.text
    rig.provider.async_register_camera = register  # type: ignore[method-assign]
    rig.events.clear()
    _tick(rig)
    await hass.async_block_till_done()
    assert rig.binds == [("unregister",), ("register", route)]
    assert rig.provider.preload_source == (FLV_URL if route == "local" else CLOUD_URL)
    # Done, so the next one leaves it alone.
    rig.events.clear()
    rig.entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    assert rig.binds == []


async def test_a_failed_unregister_is_tried_again(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = await _attached(rig_patches, hass)
    _set_preload(rig, True)
    failing = AsyncMock(side_effect=aiohttp.ClientError())
    with patch.object(rig.provider, "async_unregister_camera", failing):
        rig.entity._request_rebind()
        await hass.async_block_till_done()
    # The register after it went well, and may have left the Preload as it was.
    failing.assert_awaited_once()
    assert rig.binds[-1] == ("register", "cloud")
    rig.events.clear()
    _tick(rig)
    await hass.async_block_till_done()
    assert rig.binds == [("unregister",), ("register", "cloud")]


@pytest.mark.parametrize("preload", [False, True])
async def test_a_viewer_is_kept_while_the_register_keeps_failing(
    hass: HomeAssistant, rig_patches: Any, preload: bool
) -> None:
    rig = await _attached(rig_patches, hass)
    _set_preload(rig, preload)
    viewer = await _open(rig)

    async def fails(_camera: Any) -> None:
        # Waits for go2rtc's preloads, and never gets to read the source.
        await asyncio.sleep(0)
        raise RuntimeError

    with patch.object(rig.provider, "async_register_camera", fails):
        rig.entity._request_rebind()
        await hass.async_block_till_done()
        for _ in range(5):
            rig.events.clear()
            _tick(rig)
            await hass.async_block_till_done()
            assert rig.puts == [("put", CLOUD_URL)]
    assert viewer.errors == []


async def test_a_register_core_ran_that_failed_is_tried_again(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    _set_preload(rig, True)
    _set_on(rig, True)
    _set_on(rig, False)
    await rig.entity.async_refresh_providers()
    assert rig.entity._webrtc_provider is None
    rig.provider.error = RuntimeError()
    _set_on(rig, True)
    await hass.async_block_till_done()
    assert _real(rig.entity) is rig.provider
    assert rig.provider.preload_source is None
    rig.provider.error = None
    _tick(rig)
    await hass.async_block_till_done()
    assert rig.provider.preload_source == CLOUD_URL


@pytest.mark.parametrize("dropped_by", ["expiry", "sleep"])
async def test_a_register_due_survives_a_dropped_source(
    hass: HomeAssistant, rig_patches: Any, dropped_by: str
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    _set_preload(rig, True)
    _set_on(rig, True)
    rig.provider.error = RuntimeError()
    rig.entity._request_rebind()
    await hass.async_block_till_done()
    if dropped_by == "expiry":
        rig.entity._expire_stream_source()
        rig.provider.error = None
    else:
        _set_on(rig, False)
        await rig.entity.async_refresh_providers()
        rig.provider.error = None
        # Not while it sleeps. At the wake core only registers, which leaves a
        # Preload that go2rtc still has on its old source.
        rig.events.clear()
        _tick(rig)
        await hass.async_block_till_done()
        assert rig.binds == []
        assert rig.entity._cancel_stream_keepalive_timer is None
        # The wake plans the next one, before anything reads a source.
        with patch.object(rig.entity, "_ensure_route_task"):
            _set_on(rig, True)
        assert rig.entity._cancel_stream_keepalive_timer is not None
        rig.entity._ensure_route_task()
        await hass.async_block_till_done()
        assert rig.binds == [("register", "cloud")]
    rig.events.clear()
    _tick(rig)
    await hass.async_block_till_done()
    assert rig.binds == [("unregister",), ("register", "cloud")]
    assert rig.provider.preload_source == CLOUD_URL


@pytest.mark.parametrize("ending", ["removal", "shutdown"])
async def test_a_register_failing_at_the_end_plans_nothing(
    hass: HomeAssistant, rig_patches: Any, ending: str
) -> None:
    rig = await _attached(rig_patches, hass)
    rig.provider.register_gate.clear()
    rig.entity._request_rebind()
    await asyncio.sleep(0)
    rig.provider.error = RuntimeError()
    end = hass.async_create_task(
        rig.entity.async_will_remove_from_hass()
        if ending == "removal"
        else rig.entity.async_stop_pushes_on_shutdown()
    )
    await asyncio.sleep(0)
    rig.provider.register_gate.set()
    await end
    await hass.async_block_till_done()
    assert ("register", "cloud") in rig.binds
    assert rig.entity._rebind_due is False
    assert rig.entity._cancel_stream_keepalive_timer is None


async def test_a_register_that_replaces_the_source_is_enough(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, preload=True)
    await _viewed(rig, hass)
    _age_source(rig)
    _renew_to(rig, NEW_URL)
    rig.entity._request_rebind()
    await hass.async_block_till_done()
    assert rig.provider.preload_source == NEW_URL
    assert rig.entity._rebind_due is False


async def test_another_readers_failure_during_a_register_is_not_the_registers(
    hass: HomeAssistant, rig_patches: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(camera_module, "_STREAM_RETRY_DELAY", 0.0)
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.provider.register_gate.clear()
    rig.entity._request_rebind()
    start = rig.camera.async_start_streaming = AsyncMock(side_effect=RuntimeError)
    assert await rig.entity.stream_source() is None
    # A viewer's own start may reconnect, and it asks again by itself.
    assert start.await_args.kwargs.get("reconnect_on_failure", True) is True
    assert rig.entity._rebind_due is False
    rig.provider.register_gate.set()
    await hass.async_block_till_done()


async def test_a_reconnect_only_renews_after_a_failed_renewal(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    rig.entity._cloud_webrtc = False
    _set_connected(rig, True)
    rig.entity._cache_cloud_source(CLOUD_URL)
    rig.entity.stream = _watched_stream()
    _age_source(rig)
    with (
        patch.object(rig.entity, "_invalidate_stream_if_expired"),
        patch.object(rig.entity, "_handle_stream_keepalive") as keepalive,
        patch.object(rig.entity, "_refresh_or_expire_stream_source") as renew,
    ):
        _set_connected(rig, False)
        _set_connected(rig, True)
    keepalive.assert_called_once()
    renew.assert_not_called()


async def test_a_preload_due_on_a_reconnect_comes_back_with_the_same_source(
    hass: HomeAssistant, rig_patches: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(camera_module, "_STREAM_RETRY_DELAY", 0.0)
    rig = await _attached(rig_patches, hass, preload=True)
    _set_connected(rig, True)
    await _viewed(rig, hass)
    start = rig.camera.async_start_streaming
    rig.camera.async_start_streaming = AsyncMock(side_effect=RuntimeError)
    _age_source(rig)
    _expire(rig)
    await hass.async_block_till_done()
    rig.entity._request_rebind()
    await hass.async_block_till_done()
    assert rig.provider.preload_source is None
    rig.camera.async_start_streaming = start
    _set_connected(rig, False)
    _set_connected(rig, True)
    await hass.async_block_till_done()
    assert rig.provider.preload_source == CLOUD_URL


async def test_a_reader_plans_a_keepalive_when_none_runs(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.entity._cancel_stream_keepalive_timer()
    rig.entity._cancel_stream_keepalive_timer = None
    rig.entity._rebind_due = True
    await rig.entity.stream_source()
    assert rig.entity._cancel_stream_keepalive_timer is not None


async def test_a_readers_failed_start_cuts_no_viewer_later(
    hass: HomeAssistant, rig_patches: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(camera_module, "_STREAM_RETRY_DELAY", 0.0)
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    start = rig.camera.async_start_streaming
    rig.camera.async_start_streaming = AsyncMock(side_effect=RuntimeError)
    assert await rig.entity.stream_source() is None
    rig.camera.async_start_streaming = start
    rig.entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    assert rig.binds == []


async def test_a_reconnect_renews_an_overdue_source(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = await _attached(rig_patches, hass, preload=True)
    _set_connected(rig, True)
    await _viewed(rig, hass)
    _age_source(rig)
    _set_connected(rig, False)
    await hass.async_block_till_done()
    assert rig.entity._cached_stream_source == CLOUD_URL
    _renew_to(rig, NEW_URL)
    rig.events.clear()
    _set_connected(rig, True)
    await hass.async_block_till_done()
    # The old URL, whose token may be dead by now, is not sent first.
    assert ("put", CLOUD_URL) not in rig.puts
    assert rig.provider.preload_source == NEW_URL


@pytest.mark.parametrize("move", ["local", "sleep", "removal"])
async def test_a_due_register_does_not_outlive_what_it_was_for(
    hass: HomeAssistant, rig_patches: Any, move: str
) -> None:
    rig = await _attached(rig_patches, hass)
    _set_on(rig, True)
    rig.entity._rebind_due = True
    if move == "local":
        rig.local.channel.publish_started(1, "192.0.2.7", lambda: None)
    elif move == "sleep":
        _set_on(rig, False)
        _set_on(rig, True)
    else:
        await rig.entity.async_will_remove_from_hass()
    await hass.async_block_till_done()
    assert rig.entity._rebind_due is False


async def test_an_unchanged_overdue_source_cuts_nobody(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    _age_source(rig)
    assert await rig.entity.stream_source() == CLOUD_URL
    rig.entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    assert rig.binds == []


async def test_hls_is_renewed_as_before_while_disconnected(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    _set_connected(rig, True)
    await _viewed(rig, hass)
    rig.entity.stream = stream = _watched_stream()
    _renew_to(rig, NEW_URL)
    _set_connected(rig, False)
    _expire(rig)
    await hass.async_block_till_done()
    stream.update_source.assert_called_once_with(NEW_URL)


async def test_without_camera_data_the_keepalive_is_sent(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.entity.coordinator.data = None
    rig.entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    assert rig.puts == [("put", CLOUD_URL)]


async def test_an_offer_that_replaces_the_source_brings_the_others_along(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, preload=True)
    await _viewed(rig, hass)
    # The renewal failed, so the source is kept past its age.
    _age_source(rig)
    _renew_to(rig, NEW_URL)
    with patch.object(camera_module, "async_call_later") as later:
        assert await rig.entity.stream_source() == NEW_URL
        await hass.async_block_till_done()
        # Nor put off by the next reader.
        assert await rig.entity.stream_source() == NEW_URL
    # Not at once: it would close the session this offer is about to open.
    assert rig.binds == []
    assert later.call_args.args[1:] == (10.0, rig.entity._handle_stream_keepalive)
    rig.entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    assert rig.binds == [("unregister",), ("register", "cloud")]
    assert rig.provider.preload_source == NEW_URL
    rig.events.clear()
    rig.entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    assert rig.binds == []


async def test_a_replaced_source_without_go2rtc_keeps_the_usual_keepalive(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.entity._cloud_webrtc = False
    _age_source(rig)
    _renew_to(rig, NEW_URL)
    with patch.object(camera_module, "async_call_later") as later:
        assert await rig.entity.stream_source() == NEW_URL
    assert later.call_args.args[1] == 300


async def test_no_renewal_is_planned_while_home_assistant_stops(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    _renew_to(rig, NEW_URL)
    await rig.entity.async_stop_pushes_on_shutdown()
    _age_source(rig)
    rig.entity._handle_coordinator_update()
    await hass.async_block_till_done()
    assert rig.puts == []
    assert rig.entity._cancel_stream_expiry_timer is None


async def test_two_unregisters_of_a_detached_provider_never_overlap(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    rig.events.clear()
    rig.provider.unregister_gate.clear()
    rig.entity._detach(rig.provider)
    calls = [hass.async_create_task(rig.entity._async_unregister_detached()) for _ in range(2)]
    await asyncio.sleep(0)
    assert rig.binds == [("unregister",)]
    rig.provider.unregister_gate.set()
    await asyncio.gather(*calls)
    assert rig.binds == [("unregister",)]


async def test_a_renewal_failing_after_a_sleep_is_not_tried_again(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    _set_on(rig, True)
    await _viewed(rig, hass)

    async def asleep() -> str:
        _set_on(rig, False)
        return NEW_URL

    rig.camera.async_get_stream_rtmps_url = AsyncMock(side_effect=asleep)
    _expire(rig)
    await hass.async_block_till_done()
    assert rig.entity._cached_stream_source is None
    assert rig.entity._cancel_stream_expiry_timer is None


async def test_a_failed_renewal_for_hls_alone_drops_the_source(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.api.consumers = []
    rig.entity.stream = _watched_stream()
    rig.camera.async_get_stream_rtmps_url = AsyncMock(side_effect=RuntimeError)
    _expire(rig)
    await hass.async_block_till_done()
    assert rig.entity._cached_stream_source is None
    assert rig.entity._cancel_stream_expiry_timer is None


# ----------------------------------------------------------------------
# Tracking WebRTC viewers and moving them
# ----------------------------------------------------------------------


class _Viewer:
    """A browser that offered, and what Home Assistant sent it."""

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        self.messages: list[Any] = []

    @property
    def sources(self) -> list[str]:
        return [m.answer for m in self.messages if isinstance(m, WebRTCAnswer)]

    @property
    def errors(self) -> list[str]:
        return [m.code for m in self.messages if isinstance(m, WebRTCError)]


MOVED = ["nanit_webrtc_moved"]


def _set_preload(
    rig: _Rig, preload: bool | None, orientation: Orientation = Orientation.NO_TRANSFORM
) -> AsyncMock:
    """Set the camera's preload preference, or have reading it fail with None."""
    rig.provider.preload = bool(preload)
    settings = SimpleNamespace(preload_stream=preload, orientation=orientation)
    read = AsyncMock(return_value=settings)
    if preload is None:
        read.side_effect = RuntimeError("secret-token")
    rig.hass.data[DATA_CAMERA_PREFS] = SimpleNamespace(  # type: ignore[assignment]
        get_dynamic_stream_settings=read
    )
    return read


def _rotate(rig: _Rig, orientation: Orientation) -> None:
    """Rotate the picture as Home Assistant's settings update does."""
    rig.entity.registry_entry = SimpleNamespace(  # type: ignore[assignment]
        options={"camera": {"orientation": orientation}}
    )
    rig.entity.async_registry_entry_updated()


async def _waiting(rig: _Rig, session_id: str = "waiting") -> _Viewer:
    """Open a view that has its source and no answer yet."""

    async def offer(camera: Any, _sdp: str, _session_id: str, _send_message: Any) -> None:
        await camera.stream_source()

    with patch.object(rig.provider, "async_handle_async_webrtc_offer", offer):
        return await _open(rig, session_id)


async def _open(rig: _Rig, session_id: str = "one") -> _Viewer:
    viewer = _Viewer(session_id)
    await rig.entity.async_handle_async_webrtc_offer("offer", session_id, viewer.messages.append)
    return viewer


def _tracked(rig: _Rig) -> TrackedProvider:
    tracked = rig.entity._tracked_provider
    assert tracked is not None
    return tracked


def _move(rig: _Rig, route: str) -> None:
    if route == "cloud":
        rig.entity._fall_back_to_cloud("test")
    else:
        # The camera publishes locally, so no trial comes first.
        rig.local.channel.publish_started(1, "192.0.2.7", lambda: None)


async def test_a_view_is_tracked_until_it_closes(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = await _attached(rig_patches, hass)
    viewer = await _open(rig)
    assert viewer.sources == [CLOUD_URL]
    session = _tracked(rig).sessions["one"]
    assert (session.route, session.source, session.offer_task) == ("cloud", CLOUD_URL, None)
    assert CLOUD_URL not in repr(session)
    # What anyone else reads later isn't taken for its source.
    rig.entity._cached_stream_source = None
    _renew_to(rig, NEW_URL)
    session.source = "kept"
    with patch.object(rig.entity, "_tell_viewers"):
        await rig.entity.stream_source()
    assert session.source == "kept"
    rig.entity.close_webrtc_session("one")
    assert _tracked(rig).sessions == {}
    assert rig.provider.closed == ["one"]


async def test_a_view_closed_without_a_provider_is_forgotten(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _open(rig)
    # A refresh while asleep takes the provider off.
    rig.entity._webrtc_provider = None
    rig.entity.close_webrtc_session("one")
    assert _tracked(rig).sessions == {}
    # In go2rtc's provider too, which core can't reach then.
    assert rig.provider.closed == ["one"]


async def test_the_wrapper_passes_everything_else_on_and_stays_the_same(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    tracked = rig.entity._webrtc_provider
    assert isinstance(tracked, TrackedProvider)
    assert tracked.domain == "go2rtc"
    rig.provider.async_on_webrtc_candidate.reset_mock()
    await tracked.async_on_webrtc_candidate("one", "candidate")
    rig.provider.async_on_webrtc_candidate.assert_awaited_once_with("one", "candidate")
    with pytest.raises(AttributeError):
        _ = tracked.no_such_thing
    same: Any = tracked
    assert tracked == same
    assert tracked != TrackedProvider(rig.provider, set())
    await _open(rig)
    tracked.async_close_session("one")
    assert tracked.sessions == {}
    assert rig.provider.closed == ["one"]
    rig.events.clear()
    await rig.entity.async_refresh_providers()
    assert rig.entity._webrtc_provider is tracked
    assert rig.events == []


async def test_a_reloaded_go2rtc_integration_keeps_the_views(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    viewer = await _open(rig)
    old, rig.provider = rig.entity._webrtc_provider, _Go2rtc(rig.events)
    await rig.entity.async_refresh_providers()
    assert rig.entity._webrtc_provider != old
    assert _real(rig.entity) is rig.provider
    assert rig.entity._cloud_viewers() == 1
    assert viewer.errors == []


async def test_an_offer_go2rtc_refused_is_not_told_again(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, route="local")
    with patch.object(rig.entity, "stream_source", AsyncMock(return_value=None)):
        viewer = await _open(rig)
    assert _tracked(rig).sessions == {}
    _move(rig, "cloud")
    await hass.async_block_till_done()
    assert viewer.errors == ["go2rtc_webrtc_offer_failed"]


async def test_a_cancelled_offer_is_forgotten(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = await _attached(rig_patches, hass)
    rig.camera.async_start_streaming = AsyncMock(side_effect=asyncio.Event().wait)
    offer = hass.async_create_task(_open(rig))
    await asyncio.sleep(0)
    assert list(_tracked(rig).sessions) == ["one"]
    offer.cancel()
    await asyncio.wait((offer,))
    assert offer.cancelled()
    assert _tracked(rig).sessions == {}


async def test_two_offers_at_once_are_told_apart(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = await _attached(rig_patches, hass)
    start, release = rig.camera.async_start_streaming, asyncio.Event()
    rig.camera.async_start_streaming = AsyncMock(side_effect=release.wait)
    first = hass.async_create_task(_open(rig, "first"))
    await asyncio.sleep(0)
    rig.camera.async_start_streaming = start
    await _open(rig, "second")
    sessions = _tracked(rig).sessions
    assert (sessions["first"].source, sessions["second"].source) == (None, CLOUD_URL)
    release.set()
    await first
    assert sessions["first"].source == CLOUD_URL


async def test_the_answer_and_every_candidate_reach_the_viewer(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    messages = [
        WebRTCAnswer("sdp"),
        WebRTCCandidate(RTCIceCandidateInit("one")),
        WebRTCCandidate(RTCIceCandidateInit("two")),
    ]
    later: list[Any] = []

    async def offer(_camera: Any, _sdp: str, _session_id: str, send_message: Any) -> None:
        send_message(messages[0])
        later.append(send_message)

    rig.provider.async_handle_async_webrtc_offer = offer  # type: ignore[method-assign]
    viewer = await _open(rig)
    for message in messages[1:]:
        later[0](message)
    assert viewer.messages == messages


async def test_an_offer_that_raised_is_forgotten(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = await _attached(rig_patches, hass)
    with (
        patch.object(rig.entity, "stream_source", AsyncMock(side_effect=RuntimeError)),
        pytest.raises(RuntimeError),
    ):
        await _open(rig)
    assert _tracked(rig).sessions == {}


async def test_only_the_offers_own_answer_reaches_a_told_viewer(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    late: list[Any] = []

    async def offer(_camera: Any, _sdp: str, _session_id: str, send_message: Any) -> None:
        late.append(send_message)

    rig.provider.async_handle_async_webrtc_offer = offer  # type: ignore[method-assign]
    viewer = await _open(rig)
    _tracked(rig).async_tell(lambda _session: True)
    late[0](WebRTCError("go2rtc_webrtc_offer_failed", "late"))
    late[0](WebRTCAnswer("late"))
    assert viewer.errors == MOVED
    assert viewer.sources == []


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        (
            "rtmps://media-secured.nanit.com/nanit/baby1.eyJhbGci.TOKEN_part-2",
            "rtmps://media-secured.nanit.com/nanit/baby1.***",
        ),
        (
            "http://127.0.0.1:8123/nanit/cam_1.flv?k=TOKEN",
            "http://127.0.0.1:8123/nanit/cam_1.flv?k=***",
        ),
    ],
)
async def test_an_error_reaches_the_browser_without_the_token(
    hass: HomeAssistant, rig_patches: Any, url: str, shown: str
) -> None:
    rig = await _attached(rig_patches, hass)

    async def offer(_camera: Any, _sdp: str, _session_id: str, send_message: Any) -> None:
        send_message(WebRTCError("go2rtc_webrtc_offer_failed", f"exec: {url}: I/O error"))

    with patch.object(rig.provider, "async_handle_async_webrtc_offer", offer):
        viewer = await _open(rig)
    assert viewer.messages == [
        WebRTCError("go2rtc_webrtc_offer_failed", f"exec: {shown}: I/O error")
    ]


@pytest.mark.parametrize("start", ["local", "cloud"])
async def test_a_route_change_tells_each_viewer_once(
    hass: HomeAssistant, rig_patches: Any, start: str
) -> None:
    rig = await _attached(rig_patches, hass, route=start)
    old, new = (FLV_URL, CLOUD_URL) if start == "local" else (CLOUD_URL, FLV_URL)
    other = "cloud" if start == "local" else "local"
    viewers = [await _open(rig, name) for name in ("one", "two")]
    assert [viewer.sources for viewer in viewers] == [[old], [old]]
    order: list[Any] = rig.events
    order.clear()
    for viewer in viewers:
        _tracked(rig).sessions[viewer.session_id].send_message = lambda m, v=viewer: (
            v.messages.append(m),
            order.append(("told", v.session_id)),
        )
    _move(rig, other)
    await hass.async_block_till_done()
    assert [event for event in order if event[0] not in ("put", "stop")] == [
        ("write", other, rig.provider),
        ("told", "one"),
        ("told", "two"),
        ("unregister",),
        ("register", other),
    ]
    assert [viewer.errors for viewer in viewers] == [MOVED, MOVED]
    assert _tracked(rig).sessions == {}
    assert (await _open(rig, "again")).sources == [new]


async def test_a_viewer_that_cannot_be_told_stops_nothing(
    hass: HomeAssistant, rig_patches: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.nanit.go2rtc")
    rig = await _attached(rig_patches, hass, route="local")
    first, gone, last = [await _open(rig, name) for name in ("first", "gone", "last")]
    send = MagicMock(side_effect=RuntimeError("secret-token"))
    _tracked(rig).sessions["gone"].send_message = send
    _move(rig, "cloud")
    await hass.async_block_till_done()
    send.assert_called_once()
    assert [first.errors, gone.errors, last.errors] == [MOVED, [], MOVED]
    assert rig.binds[-2:] == [("unregister",), ("register", "cloud")]
    assert rig.entity._route_settled("cloud")
    assert "Could not tell WebRTC session gone: RuntimeError" in caplog.text
    assert "secret-token" not in caplog.text


@pytest.mark.parametrize(
    "why", ["renewed the same", "registered again", "gate off", "removal", "stop"]
)
async def test_nobody_is_told_without_a_reason(
    hass: HomeAssistant, rig_patches: Any, why: str
) -> None:
    rig = await _attached(rig_patches, hass)
    entity = rig.entity
    viewer = await _open(rig)
    if why == "renewed the same":
        _expire(rig)
    elif why == "registered again":
        entity._request_rebind()
    else:
        if why == "gate off":
            entity._cloud_webrtc = entity._tracks_views = False
        elif why == "removal":
            await entity.async_will_remove_from_hass()
        else:
            await entity.async_stop_pushes_on_shutdown()
        entity._cache_cloud_source(NEW_URL)
        entity._tell_viewers(lambda _session: True)
    await hass.async_block_till_done()
    assert viewer.errors == []


async def test_go2rtc_is_not_tracked_with_the_gate_off(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = rig_patches["rig"] = _Rig(hass, route="local")
    rig.api.version = "1.9.14"
    await rig.entity.async_refresh_providers()
    assert _real(rig.entity) is rig.provider
    assert rig.entity._tracked_provider is None
    viewer = await _open(rig)
    _move(rig, "cloud")
    await hass.async_block_till_done()
    assert viewer.errors == []


# An old go2rtc, a provider that isn't go2rtc, and that one with a go2rtc that
# plays the cloud stream.
_LOCAL_ONLY = [("go2rtc", "1.9.14"), ("other", "1.9.14"), ("other", "1.10.0")]


@pytest.mark.parametrize(("domain", "version"), _LOCAL_ONLY)
@pytest.mark.parametrize("call", ["offer", "async_on_camera_prefs_update", "async_get_image"])
async def test_a_call_overtaken_by_a_fallback_gets_no_cloud_url(
    hass: HomeAssistant, rig_patches: Any, call: str, domain: str, version: str
) -> None:
    rig = rig_patches["rig"] = _Rig(hass, route="local")
    rig.provider.domain, rig.api.version = domain, version
    given: list[str | None] = []

    async def reads_later(camera: Any, *_args: Any, **_kwargs: Any) -> None:
        # As go2rtc's provider does after it asked go2rtc for its preloads.
        await asyncio.sleep(0)
        given.append(await camera.stream_source())

    name = "async_handle_async_webrtc_offer" if call == "offer" else call
    setattr(rig.provider, name, reads_later)
    await rig.entity.async_refresh_providers()
    trial = asyncio.Event()

    async def wait(_timeout: float) -> None:
        if asyncio.current_task() is pending:
            await trial.wait()

    with patch.object(rig.entity, "_async_wait_for_local_trial", wait):
        if call == "offer":
            pending = hass.async_create_task(_open(rig))
        else:
            pending = hass.async_create_task(getattr(rig.entity._webrtc_provider, call)(rig.entity))
        for _ in range(3):
            await asyncio.sleep(0)
        rig.entity._fall_back_to_cloud("test")
        # HLS isn't refused while the call waits, nor is a plain reader.
        assert await hass.async_create_task(rig.entity.stream_source()) == CLOUD_URL
        assert await rig.entity.stream_source() == CLOUD_URL
        assert rig.entity._local_only_tasks == {pending}
        rig.events.clear()
        trial.set()
        await pending
        assert given == [None]
        assert rig.puts == []
    assert rig.entity._local_only_tasks == set()
    await hass.async_block_till_done()


@pytest.mark.parametrize("cancelled", [False, True])
async def test_a_guarded_call_that_ends_badly_is_forgotten(
    hass: HomeAssistant, rig_patches: Any, cancelled: bool
) -> None:
    rig = rig_patches["rig"] = _Rig(hass, route="local")
    rig.api.version = "1.9.14"
    await rig.entity.async_refresh_providers()
    release = asyncio.Event()

    async def fails(_camera: Any) -> None:
        await release.wait()
        raise RuntimeError

    rig.provider.async_get_image = fails  # type: ignore[attr-defined]
    provider: Any = rig.entity._webrtc_provider
    # In a task of its own, so that it can be told apart from this one.
    pending = hass.async_create_task(provider.async_get_image(rig.entity))
    await asyncio.sleep(0)
    assert rig.entity._local_only_tasks == {pending}
    if cancelled:
        pending.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError if cancelled else RuntimeError):
        await pending
    assert rig.entity._local_only_tasks == set()


async def test_a_local_only_provider_is_passed_everything(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = rig_patches["rig"] = _Rig(hass, route="local")
    rig.api.version = "1.9.14"
    await rig.entity.async_refresh_providers()
    provider: Any = rig.entity._webrtc_provider
    assert isinstance(provider, LocalOnlyProvider)
    # Not a coroutine, so core gets its effect at once.
    provider.async_close_session("one")
    assert rig.provider.closed == ["one"]
    image = AsyncMock(return_value=b"image")
    rig.provider.async_get_image = image  # type: ignore[attr-defined]
    assert await provider.async_get_image(rig.entity, width=640, height=None) == b"image"
    image.assert_awaited_once_with(rig.entity, width=640, height=None)


async def test_a_local_only_offer_masks_the_secret_and_nothing_else(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = rig_patches["rig"] = _Rig(hass, route="local")
    rig.api.version = "1.9.14"
    await rig.entity.async_refresh_providers()
    candidate = WebRTCCandidate(RTCIceCandidateInit("candidate"))
    url = "http://127.0.0.1:8123/nanit/cam_1.flv?k="

    given: list[tuple[Any, ...]] = []

    async def offer(*args: Any) -> None:
        *rest, send_message = args
        given.append(tuple(rest))
        send_message(WebRTCAnswer("answer"))
        send_message(candidate)
        # Each one is passed on, as without the wrapper.
        for _ in range(2):
            send_message(WebRTCError("go2rtc_webrtc_offer_failed", f"exec: {url}TOKEN: I/O error"))

    rig.provider.async_handle_async_webrtc_offer = offer  # type: ignore[method-assign]
    viewer = await _open(rig)
    error = WebRTCError("go2rtc_webrtc_offer_failed", f"exec: {url}***: I/O error")
    assert viewer.messages == [WebRTCAnswer("answer"), candidate, error, error]
    assert given == [(rig.entity, "offer", "one")]


async def test_a_local_pick_overtaken_by_a_fallback_starts_no_cloud_push(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    """The pick reads the source outside any call to a provider."""
    rig = rig_patches["rig"] = _Rig(hass, route="local")
    rig.api.version = "1.9.14"
    trial = asyncio.Event()

    async def wait(_timeout: float) -> None:
        await trial.wait()

    with patch.object(rig.entity, "_async_wait_for_local_trial", wait):
        refresh = hass.async_create_task(rig.entity.async_refresh_providers())
        while rig.entity._local_register_task is None:
            await asyncio.sleep(0)
        rig.entity._fall_back_to_cloud("test")
        trial.set()
        await refresh
        await hass.async_block_till_done()
    assert rig.puts == []
    assert rig.binds == []
    assert rig.entity._webrtc_provider is None


async def test_a_call_to_a_replaced_provider_gets_no_cloud_url(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = rig_patches["rig"] = _Rig(hass, route="local")
    rig.api.version = "1.9.14"
    release = asyncio.Event()
    given: list[str | None] = []

    async def reads_later(camera: Any, *_args: Any) -> None:
        await release.wait()
        given.append(await camera.stream_source())

    rig.provider.async_handle_async_webrtc_offer = reads_later  # type: ignore[method-assign]
    await rig.entity.async_refresh_providers()
    pending = hass.async_create_task(_open(rig))
    await asyncio.sleep(0)
    # go2rtc's integration is reloaded before the camera falls back.
    rig.provider = _Go2rtc(rig.events)
    await rig.entity.async_refresh_providers()
    assert _real(rig.entity) is rig.provider
    rig.entity._fall_back_to_cloud("test")
    release.set()
    await pending
    assert given == [None]
    await hass.async_block_till_done()


async def test_a_local_only_provider_is_registered_once(
    hass: HomeAssistant, rig_patches: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = rig_patches["rig"] = _Rig(hass, route="local")
    rig.api.version = "1.9.14"
    await rig.entity.async_refresh_providers()
    provider = rig.entity._webrtc_provider
    assert isinstance(provider, LocalOnlyProvider)
    await rig.entity.async_refresh_providers()
    assert rig.entity._webrtc_provider is provider
    assert rig.binds == [("register", "local")]
    # A hook an older Home Assistant doesn't have is still missing.
    monkeypatch.delattr(_Go2rtc, "async_unregister_camera")
    assert not hasattr(provider, "async_unregister_camera")


async def test_a_new_url_tells_the_viewers_on_the_old_one(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    viewer = await _open(rig)
    # go2rtc doesn't list it any more, and the renewal counts it all the same.
    assert rig.api.consumers == []
    _renew_to(rig, NEW_URL)
    _expire(rig)
    await hass.async_block_till_done()
    assert viewer.errors == MOVED
    assert rig.entity._cached_stream_source == NEW_URL
    assert (await _open(rig, "again")).sources == [NEW_URL]


async def test_an_offer_that_renews_the_source_tells_the_others(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    old = await _open(rig, "old")
    _age_source(rig)
    _renew_to(rig, NEW_URL)
    new = await _open(rig, "new")
    assert old.errors == MOVED
    assert (new.sources, new.errors) == ([NEW_URL], [])


async def test_an_offer_overtaken_by_a_new_url_is_told(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)

    async def renewed(**_kwargs: Any) -> None:
        rig.entity._cache_cloud_source(NEW_URL)

    rig.camera.async_start_streaming = AsyncMock(side_effect=renewed)
    viewer = await _open(rig)
    # It was handed the old URL, which a new offer would no longer get.
    assert viewer.errors == MOVED
    assert viewer.sources == []


async def test_an_offer_without_a_source_yet_is_told_before_the_unregister(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    release = asyncio.Event()

    async def slow(**_kwargs: Any) -> None:
        await release.wait()

    rig.camera.async_start_streaming = AsyncMock(side_effect=slow)
    viewer = _Viewer("one")
    offer = hass.async_create_task(
        rig.entity.async_handle_async_webrtc_offer("offer", "one", viewer.messages.append)
    )
    await asyncio.sleep(0)
    assert _tracked(rig).sessions["one"].source is None
    rig.entity._request_rebind()
    await asyncio.sleep(0)
    assert viewer.errors == MOVED
    release.set()
    await offer
    await hass.async_block_till_done()
    assert (viewer.errors, viewer.sources) == (MOVED, [])
    # go2rtc may have opened a session for it after the unregister.
    assert rig.provider.closed == ["one"]


async def test_only_an_unanswered_view_is_told_when_go2rtc_registers_again(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    answered = await _open(rig, "answered")
    late: list[Any] = []

    async def offer(camera: Any, _sdp: str, _session_id: str, send_message: Any) -> None:
        await camera.stream_source()
        late.append(send_message)

    rig.provider.async_handle_async_webrtc_offer = offer  # type: ignore[method-assign]
    waiting = await _open(rig, "waiting")
    # Without an unregister its answer still comes, so it is left alone.
    rig.entity._cache_cloud_source(CLOUD_URL)
    assert waiting.messages == []
    rig.entity._request_rebind()
    await hass.async_block_till_done()
    late[0](WebRTCAnswer("late"))
    assert (waiting.errors, waiting.sources) == (MOVED, [])
    assert answered.errors == []
    assert list(_tracked(rig).sessions) == ["answered"]


async def test_a_browser_is_moved_through_the_offer_command(
    hass: HomeAssistant, rig_patches: Any, socket_enabled: None, hass_ws_client: Any
) -> None:
    """What the frontend sends and gets, over Home Assistant's websocket."""
    rig = await _attached(rig_patches, hass, route="local")
    assert await async_setup_component(hass, "websocket_api", {})
    camera_webrtc.async_register_ws(hass)
    client = await hass_ws_client(hass)

    async def offer() -> tuple[int, str, str]:
        await client.send_json_auto_id(
            {"type": "camera/webrtc/offer", "entity_id": "camera.nursery", "offer": "sdp"}
        )
        result = await client.receive_json()
        assert result["success"]
        session = (await client.receive_json())["event"]
        assert session["type"] == "session"
        answer = (await client.receive_json())["event"]
        assert answer["type"] == "answer"
        return result["id"], session["session_id"], answer["answer"]

    with patch.object(camera_webrtc, "get_camera_from_entity_id", return_value=rig.entity):
        subscription, session_id, source = await offer()
        assert source == FLV_URL
        _move(rig, "cloud")
        async with asyncio.timeout(5):
            told = await client.receive_json()
        assert (told["id"], told["event"]["type"]) == (subscription, "error")
        assert told["event"]["code"] == MOVED[0]
        # The player drops the old session and offers again.
        await client.send_json_auto_id({"type": "unsubscribe_events", "subscription": subscription})
        # The next message is this answer, so there was only one error.
        assert (await client.receive_json())["success"]
        assert rig.provider.closed == [session_id]
        assert (await offer())[2] == CLOUD_URL
    assert rig.entity._cloud_viewers() == 1
    # A browser that goes away closes its views too.
    await client.close()
    await hass.async_block_till_done()
    assert rig.entity._cloud_viewers() == 0


@pytest.mark.parametrize("start", ["local", "cloud"])
async def test_an_offer_during_a_move_gets_the_new_source_and_is_left_alone(
    hass: HomeAssistant, rig_patches: Any, start: str
) -> None:
    rig = await _attached(rig_patches, hass, route=start)
    old = await _open(rig, "old")
    rig.events.clear()
    rig.provider.unregister_gate.clear()
    _move(rig, "cloud" if start == "local" else "local")
    while ("unregister",) not in rig.events:
        await asyncio.sleep(0)
    new = await _open(rig, "new")
    rig.provider.unregister_gate.set()
    await hass.async_block_till_done()
    assert old.errors == MOVED
    assert (new.sources, new.errors) == ([CLOUD_URL if start == "local" else FLV_URL], [])


async def test_two_moves_in_quick_succession(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = await _attached(rig_patches, hass, route="local")
    stayed = await _open(rig, "stayed")
    rig.events.clear()
    rig.provider.unregister_gate.clear()
    _move(rig, "cloud")
    while ("unregister",) not in rig.events:
        await asyncio.sleep(0)
    again = await _open(rig, "again")
    assert again.sources == [CLOUD_URL]
    # Back while the first move still runs.
    _move(rig, "local")
    third = await _open(rig, "third")
    rig.provider.unregister_gate.set()
    await hass.async_block_till_done()
    assert (stayed.errors, again.errors) == (MOVED, MOVED)
    assert (third.sources, third.errors) == ([FLV_URL], [])
    assert list(_tracked(rig).sessions) == ["third"]
    assert rig.entity._registered_route == "local"
    assert rig.entity.extra_state_attributes == {"stream_route": "local"}


async def test_a_viewer_go2rtc_no_longer_lists_keeps_the_camera_pushing(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    """The first of two viewers is hidden once the second has offered."""
    rig = await _attached(rig_patches, hass)
    await _open(rig, "hidden")
    await _open(rig, "listed")
    rig.api.consumers = []
    rig.entity.close_webrtc_session("listed")
    rig.events.clear()
    rig.entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    assert rig.puts == [("put", CLOUD_URL)]
    rig.entity.close_webrtc_session("hidden")
    rig.events.clear()
    rig.entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    assert rig.puts == []
    # A Preload is still counted by go2rtc.
    rig.api.consumers = [{"format_name": "preload"}]
    rig.entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    assert rig.puts == [("put", CLOUD_URL)]


async def test_a_viewer_on_the_local_stream_does_not_keep_the_cloud_push(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, route="local")
    await _open(rig)
    assert rig.entity._cloud_viewers() == 0
    rig.entity._cache_cloud_source(CLOUD_URL)
    rig.entity._registered_route = "cloud"
    rig.entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    assert rig.puts == []


@pytest.mark.parametrize("url", [CLOUD_URL, NEW_URL])
@pytest.mark.parametrize("how", ["reset", "turn_on"])
async def test_a_dropped_source_is_read_again_for_a_viewer(
    hass: HomeAssistant, rig_patches: Any, how: str, url: str
) -> None:
    rig = await _attached(rig_patches, hass)
    _set_on(rig, True)
    viewer = await _open(rig)
    _renew_to(rig, url)
    rig.events.clear()
    if how == "reset":
        await rig.entity.async_reset_stream()
    else:
        rig.camera.async_set_settings = AsyncMock()
        await rig.entity.async_turn_on()
    await hass.async_block_till_done()
    assert rig.puts == [("put", url)]
    # Nobody waits for this one, so it must not reconnect.
    assert rig.camera.async_start_streaming.await_args.kwargs["reconnect_on_failure"] is False
    assert rig.entity._cached_stream_source == url
    assert rig.entity._cancel_stream_keepalive_timer is not None
    assert viewer.errors == ([] if url == CLOUD_URL else MOVED)
    if url == CLOUD_URL:
        # And the keepalive goes on for it.
        rig.events.clear()
        rig.entity._handle_stream_keepalive()
        await hass.async_block_till_done()
        assert rig.puts == [("put", CLOUD_URL)]


@pytest.mark.parametrize("preload", [True, False, None])
@pytest.mark.parametrize(
    "move", ["to cloud", "to local", "new url", "same url", "reset", "turn_on"]
)
async def test_only_a_preload_is_unregistered_for_a_move(
    hass: HomeAssistant, rig_patches: Any, move: str, preload: bool | None
) -> None:
    rig = await _attached(rig_patches, hass, route="local" if move == "to cloud" else "cloud")
    _set_preload(rig, preload)
    answered, waiting = await _open(rig), await _waiting(rig)
    rig.events.clear()
    if move.startswith("to "):
        _move(rig, move[3:])
    elif move.endswith("url"):
        _renew_to(rig, NEW_URL if move == "new url" else CLOUD_URL)
        _expire(rig)
    elif move == "reset":
        await rig.entity.async_reset_stream()
    else:
        rig.camera.async_set_settings = AsyncMock()
        await rig.entity.async_turn_on()
    await hass.async_block_till_done()
    moved = move in ("to cloud", "to local", "new url")
    # Not being able to tell counts as a Preload.
    again = preload is not False and move != "same url"
    route = "local" if move == "to local" else "cloud"
    unregister, register = [("unregister",)] if again else [], [("register", route)]
    assert rig.binds == ([] if move == "same url" else unregister + register)
    assert answered.errors == (MOVED if moved else [])
    # Only an unregister cuts off a view that waits for its answer.
    assert waiting.errors == (MOVED if moved or again else [])
    assert rig.entity._route_settled(route)
    if not moved:
        assert rig.entity._cached_stream_source == CLOUD_URL
        assert rig.entity._cancel_stream_keepalive_timer is not None


@pytest.mark.parametrize("fails", [False, True])
async def test_a_register_without_a_preload_holds_up_nobody(
    hass: HomeAssistant, rig_patches: Any, fails: bool
) -> None:
    """go2rtc may take its time to answer it, or fail to."""
    rig = await _attached(rig_patches, hass, route="local")
    _set_preload(rig, False)
    viewer = await _open(rig)
    rig.events.clear()
    rig.provider.register_gate.clear()
    rig.provider.error = RuntimeError() if fails else None
    _move(rig, "cloud")
    async with asyncio.timeout(1):
        while ("register", "cloud") not in rig.events:
            await asyncio.sleep(0)
    assert viewer.errors == MOVED
    assert rig.entity.extra_state_attributes == {"stream_route": "cloud"}
    # Nobody watches the cloud yet, so the camera isn't asked for anything.
    rig.provider.register_gate.set()
    await hass.async_block_till_done()
    assert rig.puts == []
    assert rig.provider.closed == []
    assert rig.entity._route_settled("cloud")


async def test_a_failed_read_of_the_preference_logs_no_text(
    hass: HomeAssistant, rig_patches: Any, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    rig = await _attached(rig_patches, hass)
    _set_preload(rig, None)
    assert await go2rtc_module.async_go2rtc_preloads(hass, rig.entity) is True
    assert "Could not read the camera's preload setting: RuntimeError" in caplog.text
    assert "secret-token" not in caplog.text


async def test_an_offer_while_the_preference_is_read_is_not_cut_off_silently(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    release = asyncio.Event()

    async def slow(_entity_id: str) -> Any:
        await release.wait()
        return SimpleNamespace(preload_stream=True)

    read = _set_preload(rig, True)
    read.side_effect = slow
    rig.entity._request_rebind()
    await asyncio.sleep(0)
    # Each source given out reads them too, which isn't what this is about.
    with patch.object(camera_module, "async_go2rtc_rotates", AsyncMock(return_value=False)):
        waiting = await _waiting(rig)
        assert rig.binds[-1] != ("unregister",)
        release.set()
        await hass.async_block_till_done()
    assert waiting.errors == MOVED
    # Read again after telling, it would leave room for another such offer.
    read.assert_awaited_once()


async def test_core_dropping_the_provider_while_the_preference_is_read(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    rig.events.clear()

    async def dropped(_entity_id: str) -> Any:
        rig.entity._webrtc_provider = None
        return SimpleNamespace(preload_stream=True)

    _set_preload(rig, True).side_effect = dropped
    await rig.entity._async_rebind_provider("cloud")
    assert rig.binds == []


async def test_nothing_is_published_or_told_on_a_removed_entity(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, route="local")
    viewer = await _open(rig)
    rig.events.clear()
    with patch.object(rig.entity, "_ensure_route_task"):
        rig.entity._fall_back_to_cloud("test")
    rig.entity._removed = True
    await rig.entity._async_rebind_provider("cloud")
    assert not [event for event in rig.events if event[0] == "write"]
    assert viewer.errors == []


async def test_a_register_with_a_source_cached_asks_the_camera_nothing(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    _set_preload(rig, False)
    await _open(rig)
    rig.events.clear()
    rig.entity._request_rebind()
    await hass.async_block_till_done()
    assert rig.puts == []


@pytest.mark.parametrize("preload", [True, False])
@pytest.mark.parametrize("refreshed", [False, True])
@pytest.mark.parametrize("url", [CLOUD_URL, NEW_URL])
@pytest.mark.parametrize("start", ["local", "cloud"])
@pytest.mark.parametrize("flips", [False, True])
async def test_a_wake_tells_each_view_once(
    hass: HomeAssistant,
    rig_patches: Any,
    start: str,
    flips: bool,
    url: str,
    refreshed: bool,
    preload: bool,
) -> None:
    """Also with nothing changed: go2rtc may wait a minute to try the camera again."""
    rig = await _attached(rig_patches, hass, route=start)
    _set_preload(rig, preload)
    _set_on(rig, True)
    viewers = [await _open(rig, name) for name in ("one", "two")]
    _set_on(rig, False)
    await hass.async_block_till_done()
    end = start
    if flips:
        # A cooldown that ends or starts while it sleeps.
        end = "cloud" if start == "local" else "local"
        if end == "cloud":
            rig.entity._fall_back_to_cloud("test")
        else:
            rig.local.cooldown_until = 0.0
            rig.entity._handle_local_cooldown_end()
        await hass.async_block_till_done()
    if refreshed:
        await rig.entity.async_refresh_providers()
    if flips or refreshed:
        assert rig.entity._webrtc_provider is None
    assert [viewer.errors for viewer in viewers] == [[], []]
    _renew_to(rig, url)
    rig.events.clear()
    _set_on(rig, True)
    await hass.async_block_till_done()
    assert [viewer.errors for viewer in viewers] == [MOVED, MOVED]
    assert rig.entity._route_settled(end)
    # What offers after the wake is left alone by later updates.
    again = await _open(rig, "again")
    assert again.sources == [FLV_URL if end == "local" else url]
    _set_on(rig, True)
    await rig.entity.async_refresh_providers()
    await hass.async_block_till_done()
    assert again.errors == []


@pytest.mark.parametrize("preload", [True, False])
async def test_a_view_still_waiting_at_a_wake_is_told_too(
    hass: HomeAssistant, rig_patches: Any, preload: bool
) -> None:
    rig = await _attached(rig_patches, hass)
    _set_preload(rig, preload)
    _set_on(rig, True)
    waiting = await _waiting(rig)
    _set_on(rig, False)
    _set_on(rig, True)
    await hass.async_block_till_done()
    assert waiting.errors == MOVED


async def test_a_refresh_that_may_not_write_the_state_leaves_that_to_core(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    """Core adds an entity that way, and writes its state once it is added."""
    rig = await _attached(rig_patches, hass, route="local")
    viewer = await _open(rig)
    rig.provider = _Go2rtc(rig.events)
    with patch.object(rig.entity, "_ensure_route_task"):
        rig.entity._fall_back_to_cloud("test")
        rig.events.clear()
        await rig.entity.async_refresh_providers(write_state=False)
    assert not [event for event in rig.events if event[0] == "write"]
    assert viewer.errors == MOVED
    assert rig.entity.extra_state_attributes == {"stream_route": "cloud"}


@pytest.mark.parametrize("start", ["local", "cloud"])
async def test_a_go2rtc_reload_during_a_flip_moves_the_views(
    hass: HomeAssistant, rig_patches: Any, start: str
) -> None:
    rig = await _attached(rig_patches, hass, route=start)
    _set_preload(rig, False)
    answered, waiting = await _open(rig), await _waiting(rig)
    rig.provider = _Go2rtc(rig.events)
    rig.events.clear()
    order = rig.events
    session = _tracked(rig).sessions["one"]
    session.send_message = lambda m: (answered.messages.append(m), order.append(("told",)))
    other = "cloud" if start == "local" else "local"
    _move(rig, other)
    await hass.async_block_till_done()
    assert _real(rig.entity) is rig.provider
    assert (answered.errors, waiting.errors) == (MOVED, MOVED)
    # Published before, and once.
    seen = [event for event in order if event[0] in ("write", "told")]
    assert seen == [("write", other, rig.provider), ("told",)]


async def test_a_flip_while_go2rtc_is_gone_is_told_once_it_is_back(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, route="local")
    viewer = await _open(rig)
    rig.provider = None  # type: ignore[assignment]
    _move(rig, "cloud")
    await hass.async_block_till_done()
    assert rig.entity._webrtc_provider is None
    # Its player would only be refused.
    assert viewer.errors == []
    rig.provider = _Go2rtc(rig.events)
    await rig.entity.async_refresh_providers()
    assert viewer.errors == MOVED


async def test_a_go2rtc_reload_tells_only_views_it_cut_off(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    answered, waiting = await _open(rig), await _waiting(rig)
    rig.provider = _Go2rtc(rig.events)
    await rig.entity.async_refresh_providers()
    assert (answered.errors, waiting.errors) == ([], MOVED)


@pytest.mark.parametrize("fails", [True, False])
async def test_a_failed_turn_off_reads_the_source_again(
    hass: HomeAssistant, rig_patches: Any, fails: bool
) -> None:
    rig = await _attached(rig_patches, hass)
    _set_preload(rig, False)
    viewer = await _open(rig)
    rig.events.clear()
    rig.camera.async_set_settings = AsyncMock(side_effect=RuntimeError if fails else None)
    with pytest.raises(RuntimeError) if fails else contextlib.nullcontext():
        await rig.entity.async_turn_off()
    await hass.async_block_till_done()
    # One that worked sends nothing, though the camera hasn't said so yet.
    assert rig.puts == ([("put", CLOUD_URL)] if fails else [])
    assert rig.entity._cached_stream_source == (CLOUD_URL if fails else None)
    assert viewer.errors == []


async def test_a_failed_turn_off_leaves_it_to_one_still_running(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _open(rig)
    rig.events.clear()
    rig.camera.async_set_settings = AsyncMock(side_effect=RuntimeError)
    rig.entity._turn_offs = 1
    with pytest.raises(RuntimeError):
        await rig.entity.async_turn_off()
    await hass.async_block_till_done()
    assert rig.events == []


@pytest.mark.parametrize("why", ["expired", "asleep", "removed"])
async def test_a_source_dropped_during_an_offers_start_is_kept_for_its_view(
    hass: HomeAssistant, rig_patches: Any, why: str
) -> None:
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    rig.api.consumers = []
    release = asyncio.Event()
    start = rig.camera.async_start_streaming
    rig.camera.async_start_streaming = AsyncMock(side_effect=release.wait)
    offer = hass.async_create_task(_open(rig))
    await asyncio.sleep(0)
    # Nobody is counted yet, so the renewal drops it.
    _expire(rig)
    async with asyncio.timeout(1):
        while rig.entity._cached_stream_source is not None:
            await asyncio.sleep(0)
    rig.camera.async_start_streaming = start
    if why == "asleep":
        rig.entity.coordinator.data = _camera_state(sleep_mode=True)
    elif why == "removed":
        rig.entity._removed = True
    release.set()
    viewer = await offer
    kept = why == "expired"
    assert viewer.sources == [CLOUD_URL]
    assert viewer.errors == []
    assert rig.entity._cached_stream_source == (CLOUD_URL if kept else None)
    assert rig.entity._cancel_stream_keepalive_timer is not None
    assert (rig.entity._cancel_stream_expiry_timer is not None) is kept


@pytest.mark.parametrize("url", [CLOUD_URL, NEW_URL])
async def test_a_source_kept_for_a_view_is_renewed_soon(
    hass: HomeAssistant, rig_patches: Any, url: str
) -> None:
    """Its expiry was due, so its token may be close to its end."""
    rig = await _attached(rig_patches, hass)
    await _viewed(rig, hass)
    entity, start = rig.entity, rig.camera.async_start_streaming

    async def dropped(**_kwargs: Any) -> None:
        entity._expire_stream_source()

    rig.camera.async_start_streaming = AsyncMock(side_effect=dropped)
    with patch.object(camera_module, "async_call_later") as later:
        viewer = await _open(rig)
    assert entity._cached_stream_source == CLOUD_URL
    # The last of each timer is the one that counts.
    assert {call.args[2].__name__: call.args[1] for call in later.call_args_list} == {
        "_handle_stream_expiry": 60.0,
        "_handle_stream_keepalive": 300,
    }
    rig.camera.async_start_streaming = start
    _renew_to(rig, url)
    rig.events.clear()
    entity._handle_stream_expiry()
    await hass.async_block_till_done()
    assert rig.puts[0] == ("put", url)
    assert entity._cached_stream_source == url
    assert viewer.errors == ([] if url == CLOUD_URL else MOVED)


async def _opened_after_a_lapse(rig: _Rig) -> _Viewer:
    """Open a view once the cooldown ran out by the clock, with its timer still to fire."""
    rig.local.cooldown_until = 0.0
    viewer = await _open(rig, "lapsed")
    assert viewer.sources == [FLV_URL]
    return viewer


async def test_a_view_from_a_lapsed_cooldown_is_told_when_local_fails_again(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    cloud, lapsed = await _open(rig), await _opened_after_a_lapse(rig)
    rig.events.clear()
    # Nothing to move for the provider, which was on cloud all along.
    rig.entity._fall_back_to_cloud("test")
    await hass.async_block_till_done()
    assert rig.binds == []
    assert (cloud.errors, lapsed.errors) == ([], MOVED)


async def test_a_source_reset_in_a_lapsed_cooldown_is_read_again_when_local_fails(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    viewer = await _open(rig)
    rig.local.cooldown_until = 0.0
    await rig.entity.async_reset_stream()
    await hass.async_block_till_done()
    # The route reads local by now, so nothing asked for the cloud source.
    assert rig.entity._cached_stream_source is None
    rig.entity._fall_back_to_cloud("test")
    await hass.async_block_till_done()
    assert rig.entity._cached_stream_source == CLOUD_URL
    assert rig.entity._cancel_stream_keepalive_timer is not None
    assert viewer.errors == []


async def test_a_view_from_a_lapsed_cooldown_is_told_after_a_sleep(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    _set_on(rig, True)
    lapsed = await _opened_after_a_lapse(rig)
    _set_on(rig, False)
    rig.entity._fall_back_to_cloud("test")
    await hass.async_block_till_done()
    # Its player would only be refused.
    assert lapsed.errors == []
    _set_on(rig, True)
    await hass.async_block_till_done()
    assert lapsed.errors == MOVED


async def test_a_view_from_a_lapsed_cooldown_waits_for_a_register_under_way(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    rig.entity._write_route_state()
    rig.provider.register_gate.clear()
    rig.entity._request_rebind()
    while rig.binds[-1] != ("register", "cloud"):
        await asyncio.sleep(0)
    lapsed = await _opened_after_a_lapse(rig)
    rig.entity._fall_back_to_cloud("test")
    await asyncio.sleep(0.01)
    assert lapsed.errors == []
    rig.provider.register_gate.set()
    await hass.async_block_till_done()
    assert lapsed.errors == MOVED


async def test_a_reset_with_nobody_watching_asks_nothing_of_the_camera(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _open(rig)
    rig.entity.close_webrtc_session("one")
    rig.events.clear()
    await rig.entity.async_reset_stream()
    await hass.async_block_till_done()
    assert rig.puts == []
    assert rig.entity._cached_stream_source is None


async def test_a_removal_during_a_reset_starts_no_push(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    await _open(rig)
    rig.events.clear()
    rig.provider.register_gate.clear()
    reset = hass.async_create_task(rig.entity.async_reset_stream())
    await asyncio.sleep(0)
    removal = hass.async_create_task(rig.entity.async_will_remove_from_hass())
    await asyncio.sleep(0)
    rig.provider.register_gate.set()
    await asyncio.gather(reset, removal)
    assert rig.puts == []


async def test_a_reset_whose_read_failed_is_made_up_for(
    hass: HomeAssistant, rig_patches: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(camera_module, "_STREAM_RETRY_DELAY", 0.0)
    rig = await _attached(rig_patches, hass)
    viewer = await _open(rig)
    start = rig.camera.async_start_streaming
    rig.camera.async_start_streaming = AsyncMock(side_effect=RuntimeError)
    await rig.entity.async_reset_stream()
    await hass.async_block_till_done()
    assert rig.entity._cached_stream_source is None
    assert rig.entity._cancel_stream_keepalive_timer is not None
    rig.camera.async_start_streaming = start
    rig.entity._handle_stream_keepalive()
    await hass.async_block_till_done()
    assert rig.entity._cached_stream_source == CLOUD_URL
    assert viewer.errors == []


# ----------------------------------------------------------------------
# A camera that is rotated or mirrored in Home Assistant
# ----------------------------------------------------------------------


async def test_a_rotation_takes_cloud_views_off_go2rtc_at_once(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass)
    viewer = await _open(rig)
    rig.events.clear()
    _rotate(rig, Orientation.MIRROR)
    # Before Home Assistant goes on to tell the provider of the new setting.
    assert viewer.errors == MOVED
    assert rig.entity._webrtc_provider is None
    assert StreamType.WEB_RTC not in rig.entity.camera_capabilities.frontend_stream_types
    await hass.async_block_till_done()
    assert rig.binds == [("unregister",)]
    assert rig.entity._webrtc_provider is None
    # HLS still gets it.
    assert await rig.entity.stream_source() == CLOUD_URL
    # And WebRTC is back without the rotation.
    _rotate(rig, Orientation.NO_TRANSFORM)
    await hass.async_block_till_done()
    assert (await _open(rig, "again")).sources == [CLOUD_URL]
    assert viewer.errors == MOVED


async def test_a_start_with_a_rotated_camera_gives_go2rtc_no_cloud(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = rig_patches["rig"] = _Rig(hass, preload=True)
    # As Home Assistant loads it from disk, with no update to hear of.
    rig.entity.registry_entry = SimpleNamespace(  # type: ignore[assignment]
        options={"camera": {"orientation": 3}}
    )
    await rig.entity.async_refresh_providers()
    await hass.async_block_till_done()
    assert rig.entity._webrtc_provider is None
    assert rig.binds == []
    assert await rig.entity.stream_source() == CLOUD_URL


async def test_a_rotation_while_go2rtc_is_still_being_told(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, preload=True)
    rig.provider.unregister_gate.clear()
    _rotate(rig, Orientation.MIRROR)
    assert rig.entity._webrtc_provider is None
    rig.provider.unregister_gate.set()
    await hass.async_block_till_done()
    rig.provider.register_gate.clear()
    rig.events.clear()
    _rotate(rig, Orientation.NO_TRANSFORM)
    async with asyncio.timeout(5):
        while ("register", "cloud") not in rig.events:
            await asyncio.sleep(0)
    _rotate(rig, Orientation.MIRROR)
    rig.provider.register_gate.set()
    await hass.async_block_till_done()
    assert ("preload", CLOUD_URL) not in rig.events
    assert rig.entity._webrtc_provider is None


async def test_a_rotated_camera_has_local_webrtc_after_a_sleep(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, route="local")
    viewer = await _open(rig, "before")
    _set_on(rig, False)
    _rotate(rig, Orientation.MIRROR)
    await hass.async_block_till_done()
    # The pick found no source.
    assert rig.entity._webrtc_provider is None
    _set_on(rig, True)
    await hass.async_block_till_done()
    assert viewer.errors == MOVED
    assert (await _open(rig)).sources == [FLV_URL]


async def test_a_rotated_camera_that_falls_back_asleep_tells_its_view_at_the_wake(
    hass: HomeAssistant, rig_patches: Any
) -> None:
    rig = await _attached(rig_patches, hass, route="local")
    _rotate(rig, Orientation.MIRROR)
    await hass.async_block_till_done()
    viewer = await _open(rig)
    _set_on(rig, True)
    _set_on(rig, False)
    _move(rig, "cloud")
    await hass.async_block_till_done()
    assert viewer.errors == []
    _set_on(rig, True)
    await hass.async_block_till_done()
    assert viewer.errors == MOVED


async def test_another_registry_change_moves_nobody(hass: HomeAssistant, rig_patches: Any) -> None:
    rig = await _attached(rig_patches, hass)
    viewer = await _open(rig)
    rig.events.clear()
    _rotate(rig, Orientation.NO_TRANSFORM)
    await hass.async_block_till_done()
    assert rig.events == []
    assert viewer.errors == []


# ----------------------------------------------------------------------
# Logs
# ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["homeassistant.components.camera", "homeassistant.components.camera.webrtc"]
)
def test_a_failed_register_logs_no_token(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, name: str
) -> None:
    async_install_stream_token_filter(hass, "entry")
    try:
        try:
            raise aiohttp.ClientError(
                "url='http://localhost:11984/api/streams?name=x&"
                "src=rtmps%3A%2F%2Fmedia-secured.nanit.com%2Fnanit%2Fbaby1.eyJhbGci.TOKEN_part-2'"
            )
        except aiohttp.ClientError:
            logging.getLogger(name).exception("Unexpected error registering")
    finally:
        async_remove_stream_token_filter(hass, "entry")
    assert "baby1.***" in caplog.text
    assert "TOKEN" not in caplog.text
    assert "eyJhbGci" not in caplog.text
