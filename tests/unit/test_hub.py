from __future__ import annotations

import asyncio
import importlib
import sys
from contextlib import suppress
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ACCESS_TOKEN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.util import dt as dt_util

from aionanit.auth import TokenManager
from aionanit.models import Baby, CareLogFetch, NetworkInfo
from aionanit.rest import NanitRestClient
from custom_components.nanit.aionanit_sl import transport as sl_transport
from custom_components.nanit.const import CONF_CAMERA_IPS, CONF_REFRESH_TOKEN, DOMAIN
from custom_components.nanit.coordinator import NanitCareLogCoordinator, NanitNetworkCoordinator
from custom_components.nanit.hub import NanitHub

from .conftest import (
    MOCK_ACCESS_TOKEN,
    MOCK_BABY_1,
    MOCK_BABY_2,
    MOCK_BABY_3,
    MOCK_EMAIL,
    mock_entry_data_v2,
)
from .harness import MockConfigEntry, async_fire_time_changed

# A full entry setup imports the camera platform, which pulls in turbojpeg:
# stub it like test_read_only.py does.
_ = sys.modules.setdefault("turbojpeg", MagicMock(TurboJPEG=MagicMock()))


def _make_entry(hass: HomeAssistant, options: dict[str, object] | None = None) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=mock_entry_data_v2(),
        version=2,
        unique_id=MOCK_EMAIL,
        options=options or {},
    )
    entry.add_to_hass(hass)
    return entry


def _make_mock_camera(uid: str, baby_uid: str) -> MagicMock:
    cam = MagicMock()
    cam.uid = uid
    cam.baby_uid = baby_uid
    cam.connected = True
    cam.state = MagicMock()
    cam.subscribe = MagicMock(return_value=lambda: None)
    cam.async_start = AsyncMock()
    cam.async_stop = AsyncMock()
    return cam


aionanit = importlib.import_module("aionanit")
NanitAuthError = aionanit.NanitAuthError
NanitConnectionError = aionanit.NanitConnectionError


async def test_setup_single_baby(hass: HomeAssistant, mock_nanit_client) -> None:
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        await hub.async_setup()

    assert len(hub.camera_data) == 1
    assert MOCK_BABY_1.camera_uid in hub.camera_data


async def test_setup_multiple_babies(hass: HomeAssistant, mock_nanit_client) -> None:
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_1, MOCK_BABY_2, MOCK_BABY_3]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])

    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        await hub.async_setup()

    assert len(hub.camera_data) == 3
    assert set(hub.camera_data) == {"cam_1", "cam_2", "cam_3"}


async def test_setup_zero_babies(hass: HomeAssistant, mock_nanit_client) -> None:
    mock_nanit_client.async_get_babies.return_value = []
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    await hub.async_setup()
    assert hub.camera_data == {}


async def test_setup_auth_error_propagates(hass: HomeAssistant, mock_nanit_client) -> None:
    mock_nanit_client.async_get_babies.side_effect = NanitAuthError("expired")
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    try:
        await hub.async_setup()
        raise AssertionError("Expected NanitAuthError")
    except NanitAuthError:
        pass


async def test_setup_partial_failure(hass: HomeAssistant, mock_nanit_client) -> None:
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_1, MOCK_BABY_2]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])

    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
    ):

        def push_factory(_hass, _entry, camera, _baby):
            mock = MagicMock()
            if camera.uid == MOCK_BABY_1.camera_uid:
                mock.async_setup = AsyncMock(side_effect=NanitConnectionError("unreachable"))
            else:
                mock.async_setup = AsyncMock()
            return mock

        push_cls.side_effect = push_factory
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        await hub.async_setup()

    assert len(hub.camera_data) == 1
    assert MOCK_BABY_2.camera_uid in hub.camera_data
    await hub.async_close()  # stops the failed camera check


async def test_setup_all_cameras_fail_raises(hass: HomeAssistant, mock_nanit_client) -> None:
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_1, MOCK_BABY_2]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])

    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls:
        push_cls.return_value = MagicMock(
            async_setup=AsyncMock(side_effect=NanitConnectionError("unreachable"))
        )
        try:
            await hub.async_setup()
            raise AssertionError("Expected NanitConnectionError")
        except NanitConnectionError:
            pass


async def test_cameras_never_try_a_local_connection(hass: HomeAssistant, mock_nanit_client) -> None:
    """Cameras use the relay even if an old camera IP is still saved (#176)."""
    entry = _make_entry(hass, options={CONF_CAMERA_IPS: {"cam_1": "10.0.0.8"}})
    hub = NanitHub(hass, MagicMock(), entry)

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        await hub.async_setup()

    mock_nanit_client.camera.assert_called_once_with(
        uid="cam_1", baby_uid="baby_1", prefer_local=False
    )


async def test_camera_connection_failure_creates_repair_issue(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.ir.async_create_issue") as mock_create_issue,
    ):
        push_cls.return_value = MagicMock(
            async_setup=AsyncMock(side_effect=NanitConnectionError("unreachable"))
        )

        try:
            await hub.async_setup()
            raise AssertionError("Expected NanitConnectionError")
        except NanitConnectionError:
            pass

    mock_create_issue.assert_called_once()
    call_args = mock_create_issue.call_args
    assert call_args.args[0] is hass
    assert call_args.args[1] == DOMAIN
    assert call_args.args[2] == f"camera_connection_failed_{MOCK_BABY_1.camera_uid}"
    assert call_args.kwargs["is_fixable"] is False
    assert call_args.kwargs["is_persistent"] is False
    assert call_args.kwargs["translation_key"] == "camera_connection_failed"
    assert call_args.kwargs["translation_placeholders"] == {
        "camera_name": MOCK_BABY_1.name,
        "error": "unreachable",
    }


async def test_repair_issue_escapes_markdown_in_the_camera_name(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    # The issue description is Markdown, and the name comes from the Nanit app.
    baby = Baby(uid="baby_1", name="Emma [Fix now](https://attacker.example)", camera_uid="cam_1")
    mock_nanit_client.async_get_babies.return_value = [baby]
    hub = NanitHub(hass, MagicMock(), _make_entry(hass))

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.ir.async_create_issue") as mock_create_issue,
        pytest.raises(NanitConnectionError),
    ):
        push_cls.return_value = MagicMock(
            async_setup=AsyncMock(side_effect=NanitConnectionError("unreachable"))
        )
        await hub.async_setup()

    placeholders = mock_create_issue.call_args.kwargs["translation_placeholders"]
    assert placeholders["camera_name"] == (r"Emma \[Fix now\]\(https\:\/\/attacker\.example\)")


async def test_successful_camera_setup_deletes_repair_issue(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
        patch("custom_components.nanit.hub.ir.async_delete_issue") as mock_delete_issue,
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        await hub.async_setup()

    mock_delete_issue.assert_called_once_with(
        hass, DOMAIN, f"camera_connection_failed_{MOCK_BABY_1.camera_uid}"
    )


async def test_async_close(hass: HomeAssistant, mock_nanit_client) -> None:
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        await hub.async_setup()

    assert hub.camera_data
    await hub.async_close()
    mock_nanit_client.async_close.assert_awaited_once()
    assert hub.camera_data == {}


async def test_token_refresh_callback(hass: HomeAssistant, mock_nanit_client) -> None:
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        await hub.async_setup()

    callback = mock_nanit_client.token_manager.on_tokens_refreshed.call_args.args[0]
    callback("new_access", "new_refresh")

    assert entry.data[CONF_ACCESS_TOKEN] == "new_access"
    assert entry.data[CONF_REFRESH_TOKEN] == "new_refresh"


async def test_close_persists_a_refresh_a_stopped_device_left_running(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """Nanit rotates the pair on every refresh, so close waits to persist it."""
    started = asyncio.Event()
    release = asyncio.Event()

    async def gated(*_args: object) -> dict[str, str]:
        started.set()
        await release.wait()
        return {"access_token": "new_access", "refresh_token": "new_refresh"}

    rest = MagicMock(async_refresh_token=AsyncMock(side_effect=gated))
    tm = TokenManager(rest, MOCK_ACCESS_TOKEN, "old_refresh")
    mock_nanit_client.token_manager = tm
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        await hub.async_setup()

    # A device stopping during close cancels its caller mid refresh.
    caller = asyncio.create_task(tm.async_force_refresh())
    await started.wait()
    caller.cancel()
    with suppress(asyncio.CancelledError):
        await caller

    close = asyncio.create_task(hub.async_close())
    await asyncio.wait([close], timeout=0.1)
    assert not close.done()
    release.set()
    await close

    assert entry.data[CONF_ACCESS_TOKEN] == "new_access"
    assert entry.data[CONF_REFRESH_TOKEN] == "new_refresh"


async def test_setup_camera_timeout_treated_as_connection_failure(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """Camera that hangs during setup is treated like a connection failure.

    Regression for issue #80: an unreachable camera (travel camera powered
    off) could block the entire integration indefinitely.
    """
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_1, MOCK_BABY_2]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])

    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
        patch("custom_components.nanit.hub._CAMERA_SETUP_TIMEOUT", 0.01),
    ):

        async def _hang_forever():
            await asyncio.sleep(3600)

        def push_factory(_hass, _entry, camera, _baby):
            mock = MagicMock()
            if camera.uid == MOCK_BABY_1.camera_uid:
                mock.async_setup = _hang_forever
            else:
                mock.async_setup = AsyncMock()
            return mock

        push_cls.side_effect = push_factory
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        await hub.async_setup()

    assert len(hub.camera_data) == 1
    assert MOCK_BABY_2.camera_uid in hub.camera_data
    await hub.async_close()  # stops the failed camera check


@pytest.mark.parametrize(
    ("camera_connected", "connects"),
    [(False, False), (True, True), (None, True)],
)
async def test_offline_camera_gets_a_shorter_setup_wait(
    hass: HomeAssistant, mock_nanit_client, camera_connected: bool | None, connects: bool
) -> None:
    """A camera the cloud reports offline doesn't hold up setup for the full wait (#170)."""
    from aionanit.models import Baby

    baby = Baby(
        uid=MOCK_BABY_1.uid,
        name=MOCK_BABY_1.name,
        camera_uid=MOCK_BABY_1.camera_uid,
        camera_connected=camera_connected,
    )
    mock_nanit_client.async_get_babies.return_value = [baby, MOCK_BABY_2]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])

    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    async def _slow_connect() -> None:
        await asyncio.sleep(0.2)

    def push_factory(_hass, _entry, camera, _baby):
        mock = MagicMock()
        mock.async_setup = _slow_connect if camera.uid == baby.camera_uid else AsyncMock()
        return mock

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator", side_effect=push_factory),
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
        patch("custom_components.nanit.hub._CAMERA_SETUP_TIMEOUT", 5.0),
        patch("custom_components.nanit.hub._OFFLINE_CAMERA_SETUP_TIMEOUT", 0.01),
    ):
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        await hub.async_setup()

    assert (baby.camera_uid in hub.camera_data) is connects
    assert (baby.camera_uid in hub.failed_camera_uids) is not connects
    assert MOCK_BABY_2.camera_uid in hub.camera_data
    await hub.async_close()  # stops the failed camera check


async def _setup_with_failed_camera(
    hass: HomeAssistant,
    mock_nanit_client: MagicMock,
    *,
    network_starts: bool,
    entry: MockConfigEntry | None = None,
    failing: frozenset[str] = frozenset({MOCK_BABY_1.camera_uid}),
) -> NanitHub:
    """Set up three cameras where the ``failing`` ones fail to connect."""
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_1, MOCK_BABY_2, MOCK_BABY_3]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])
    hub = NanitHub(hass, MagicMock(), entry or _make_entry(hass))

    def push_factory(_hass, _entry, camera, _baby):
        mock = MagicMock()
        if camera.uid in failing:
            mock.async_setup = AsyncMock(side_effect=NanitConnectionError("offline"))
        else:
            mock.async_setup = AsyncMock()
        return mock

    network_refresh = (
        AsyncMock() if network_starts else AsyncMock(side_effect=ConfigEntryNotReady("down"))
    )
    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator", side_effect=push_factory),
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
    ):
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=network_refresh)
        await hub.async_setup()
    assert hub.failed_camera_uids == failing
    return hub


def _online(baby: Baby) -> Baby:
    return Baby(uid=baby.uid, name=baby.name, camera_uid=baby.camera_uid, camera_connected=True)


async def test_failed_camera_is_checked_without_a_network_coordinator(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """The hub checks failed cameras itself, even with no network coordinator (#170)."""
    hub = await _setup_with_failed_camera(hass, mock_nanit_client, network_starts=False)
    fetch = AsyncMock(return_value=[_online(MOCK_BABY_1), MOCK_BABY_2])
    with (
        patch.object(hub, "async_get_babies_tolerant", fetch),
        patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload,
    ):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
        await hass.async_block_till_done()
        fetch.assert_awaited_once()
        reload.assert_awaited_once()
    await hub.async_close()


async def test_failed_camera_check_waits_for_the_failed_camera(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """No reload while the failed camera is still offline, whatever the healthy one reports."""
    hub = await _setup_with_failed_camera(hass, mock_nanit_client, network_starts=False)
    offline = Baby(
        uid=MOCK_BABY_1.uid,
        name=MOCK_BABY_1.name,
        camera_uid=MOCK_BABY_1.camera_uid,
        camera_connected=False,
    )
    fetch = AsyncMock(return_value=[offline, _online(MOCK_BABY_2)])
    try:
        with (
            patch.object(hub, "async_get_babies_tolerant", fetch),
            patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload,
        ):
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
            await hass.async_block_till_done()
            fetch.assert_awaited_once()
            reload.assert_not_awaited()
    finally:
        await hub.async_close()


async def test_failed_camera_check_starts_reauth_on_auth_error(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """An expired login found by the check prompts reauth and stops the poll."""
    hub = await _setup_with_failed_camera(hass, mock_nanit_client, network_starts=False)
    fetch = AsyncMock(side_effect=NanitAuthError("expired"))
    try:
        with (
            patch.object(hub, "async_get_babies_tolerant", fetch),
            patch.object(hub._entry, "async_start_reauth") as reauth,
        ):
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
            await hass.async_block_till_done()
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=12))
            await hass.async_block_till_done()
        reauth.assert_called_once_with(hass)
        fetch.assert_awaited_once()
    finally:
        await hub.async_close()


async def test_failed_camera_check_skipped_after_its_reload(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """A camera that already had its one reload this run gets no further polling."""
    entry = _make_entry(hass)
    hass.data.setdefault(DOMAIN, {})[f"auto_reload_attempted_{entry.entry_id}"] = {
        MOCK_BABY_1.camera_uid
    }
    hub = await _setup_with_failed_camera(
        hass, mock_nanit_client, network_starts=False, entry=entry
    )
    fetch = AsyncMock(return_value=[])
    with patch.object(hub, "async_get_babies_tolerant", fetch):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
        await hass.async_block_till_done()
    fetch.assert_not_awaited()
    await hub.async_close()


async def test_failed_camera_check_keeps_polling_the_camera_not_yet_reloaded(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """With two failed cameras and one already reloaded, the other is still checked."""
    entry = _make_entry(hass)
    hass.data.setdefault(DOMAIN, {})[f"auto_reload_attempted_{entry.entry_id}"] = {
        MOCK_BABY_1.camera_uid
    }
    hub = await _setup_with_failed_camera(
        hass,
        mock_nanit_client,
        network_starts=False,
        entry=entry,
        failing=frozenset({MOCK_BABY_1.camera_uid, MOCK_BABY_2.camera_uid}),
    )
    fetch = AsyncMock(return_value=[_online(MOCK_BABY_2)])
    try:
        with (
            patch.object(hub, "async_get_babies_tolerant", fetch),
            patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload,
        ):
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
            await hass.async_block_till_done()
            fetch.assert_awaited_once()
            reload.assert_awaited_once()
    finally:
        await hub.async_close()


@pytest.mark.parametrize("auth_fails", [False, True])
async def test_failed_camera_check_ignores_a_fetch_that_outlives_the_hub(
    hass: HomeAssistant, mock_nanit_client, auth_fails: bool
) -> None:
    """A fetch still running when the hub closes neither reloads nor starts reauth."""
    hub = await _setup_with_failed_camera(hass, mock_nanit_client, network_starts=False)
    gate = asyncio.Event()

    async def _slow_fetch() -> list[Baby]:
        await gate.wait()
        if auth_fails:
            raise NanitAuthError("expired")
        return [_online(MOCK_BABY_1), MOCK_BABY_2]

    with (
        patch.object(hub, "async_get_babies_tolerant", side_effect=_slow_fetch) as fetch,
        patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload,
        patch.object(hub._entry, "async_start_reauth") as reauth,
    ):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
        await asyncio.sleep(0)
        assert fetch.called
        await hub.async_close()
        gate.set()
        await hass.async_block_till_done()
    reload.assert_not_awaited()
    reauth.assert_not_called()


async def test_entry_unload_stops_the_failed_camera_check(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """The poll is also tied to the entry, in case setup fails after the hub is up."""
    hub = await _setup_with_failed_camera(hass, mock_nanit_client, network_starts=False)
    await hub._entry._async_process_on_unload(hass)  # what HA runs when setup fails
    fetch = AsyncMock(return_value=[])
    with patch.object(hub, "async_get_babies_tolerant", fetch):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
        await hass.async_block_till_done()
    fetch.assert_not_awaited()
    await hub.async_close()


async def test_failed_camera_is_checked_alongside_network_coordinators(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """The hub checks failed cameras even when other cameras' coordinators are running.

    A network coordinator only polls while one of its sensors is enabled, so it
    can't be relied on for this.
    """
    hub = await _setup_with_failed_camera(hass, mock_nanit_client, network_starts=True)
    fetch = AsyncMock(return_value=[_online(MOCK_BABY_1), MOCK_BABY_2])
    try:
        with (
            patch.object(hub, "async_get_babies_tolerant", fetch),
            patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload,
        ):
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
            await hass.async_block_till_done()
            fetch.assert_awaited_once()
            reload.assert_awaited_once()
    finally:
        await hub.async_close()


async def test_failed_camera_check_survives_a_fetch_error(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """A failed device list fetch skips that check and the next one still runs."""
    hub = await _setup_with_failed_camera(hass, mock_nanit_client, network_starts=False)
    fetch = AsyncMock(
        side_effect=[NanitConnectionError("blip"), [_online(MOCK_BABY_1), MOCK_BABY_2]]
    )
    with (
        patch.object(hub, "async_get_babies_tolerant", fetch),
        patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload,
    ):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
        await hass.async_block_till_done()
        reload.assert_not_awaited()
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=12))
        await hass.async_block_till_done()
        reload.assert_awaited_once()
    await hub.async_close()


async def test_close_stops_the_failed_camera_check(hass: HomeAssistant, mock_nanit_client) -> None:
    """Closing the hub cancels its failed camera poll."""
    hub = await _setup_with_failed_camera(hass, mock_nanit_client, network_starts=False)
    await hub.async_close()
    fetch = AsyncMock(return_value=[])
    with patch.object(hub, "async_get_babies_tolerant", fetch):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
        await hass.async_block_till_done()
    fetch.assert_not_awaited()


async def test_failed_camera_uids_populated(hass: HomeAssistant, mock_nanit_client) -> None:
    """Cameras that fail to connect are tracked in failed_camera_uids."""
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_1, MOCK_BABY_2]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])

    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
    ):

        def push_factory(_hass, _entry, camera, _baby):
            mock = MagicMock()
            if camera.uid == MOCK_BABY_1.camera_uid:
                mock.async_setup = AsyncMock(side_effect=NanitConnectionError("unreachable"))
            else:
                mock.async_setup = AsyncMock()
            return mock

        push_cls.side_effect = push_factory
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        await hub.async_setup()

    assert MOCK_BABY_1.camera_uid in hub.failed_camera_uids
    assert MOCK_BABY_2.camera_uid not in hub.failed_camera_uids
    await hub.async_close()  # stops the failed camera check


async def test_failed_camera_uid_logs_cloud_status(
    hass: HomeAssistant, mock_nanit_client, caplog: pytest.LogCaptureFixture
) -> None:
    """Log message includes cloud connected=False when camera is known offline."""
    from aionanit.models import Baby

    offline_baby = Baby(
        uid=MOCK_BABY_1.uid,
        name=MOCK_BABY_1.name,
        camera_uid=MOCK_BABY_1.camera_uid,
        camera_connected=False,
    )
    mock_nanit_client.async_get_babies.return_value = [offline_baby]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])

    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator"),
        patch("custom_components.nanit.hub.NanitNetworkCoordinator"),
        caplog.at_level("WARNING", logger="custom_components.nanit.hub"),
    ):
        push_cls.return_value = MagicMock(
            async_setup=AsyncMock(side_effect=NanitConnectionError("unreachable"))
        )
        with suppress(NanitConnectionError):
            await hub.async_setup()

    assert "cloud reports connected=False" in caplog.text


async def test_failed_camera_logs_unknown_cloud_status_on_legacy_baby(
    hass: HomeAssistant, mock_nanit_client, caplog: pytest.LogCaptureFixture
) -> None:
    """A Baby from an aionanit wheel without camera_connected must not crash setup."""
    legacy_baby = SimpleNamespace(
        uid=MOCK_BABY_1.uid,
        name=MOCK_BABY_1.name,
        camera_uid=MOCK_BABY_1.camera_uid,
    )
    mock_nanit_client.async_get_babies.return_value = [legacy_baby]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])

    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator"),
        patch("custom_components.nanit.hub.NanitNetworkCoordinator"),
        caplog.at_level("WARNING", logger="custom_components.nanit.hub"),
    ):
        push_cls.return_value = MagicMock(
            async_setup=AsyncMock(side_effect=NanitConnectionError("unreachable"))
        )
        with suppress(NanitConnectionError):
            await hub.async_setup()

    assert "cloud connected status unknown" in caplog.text


# ---------------------------------------------------------------------------
# Standalone speaker setup (camera optional)
# ---------------------------------------------------------------------------

MOCK_BABY_BOTH = Baby(uid="baby_4", name="Nursery", camera_uid="cam_4", speaker_uid="spk_4")
MOCK_BABY_SPEAKER_ONLY = Baby(uid="baby_5", name="Den", camera_uid="", speaker_uid="spk_5")


def _speaker_patches():
    return (
        patch("custom_components.nanit.hub.NanitSoundLight"),
        patch("custom_components.nanit.hub.NanitSoundLightCoordinator"),
    )


async def test_setup_speaker_only_account(hass: HomeAssistant, mock_nanit_client) -> None:
    """An account whose baby has no camera still gets a working S&L entry."""
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_SPEAKER_ONLY]
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    sl_patch, coord_patch = _speaker_patches()
    with sl_patch, coord_patch as coord_cls:
        coord_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()

    assert hub.camera_data == {}
    assert set(hub.speaker_data) == {"spk_5"}
    assert hub.speaker_data["spk_5"].baby is MOCK_BABY_SPEAKER_ONLY
    assert coord_cls.call_args.kwargs["via_camera_uid"] is None
    mock_nanit_client.camera.assert_not_called()


async def test_setup_camera_and_speaker(hass: HomeAssistant, mock_nanit_client) -> None:
    """A baby with both devices gets a camera and a speaker, linked via_device."""
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_BOTH]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    sl_patch, coord_patch = _speaker_patches()
    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
        sl_patch,
        coord_patch as sl_coord_cls,
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        sl_coord_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()

    assert set(hub.camera_data) == {"cam_4"}
    assert set(hub.speaker_data) == {"spk_4"}
    assert sl_coord_cls.call_args.kwargs["via_camera_uid"] == "cam_4"
    assert hub.speaker_uid_map == {"baby_4": "spk_4"}


async def test_setup_speaker_only_failure_raises(hass: HomeAssistant, mock_nanit_client) -> None:
    """When the only device on the account fails, setup raises so HA retries."""
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_SPEAKER_ONLY]
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    sl_patch, coord_patch = _speaker_patches()
    with sl_patch, coord_patch as coord_cls:
        coord_cls.return_value = MagicMock(
            async_setup=AsyncMock(side_effect=NanitConnectionError("unreachable"))
        )
        with pytest.raises(NanitConnectionError):
            await hub.async_setup()

    assert hub.speaker_data == {}


async def test_setup_speaker_failure_keeps_camera(hass: HomeAssistant, mock_nanit_client) -> None:
    """A failing speaker must not take down a working camera."""
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_BOTH]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    sl_patch, coord_patch = _speaker_patches()
    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
        sl_patch,
        coord_patch as sl_coord_cls,
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        sl_coord_cls.return_value = MagicMock(async_setup=AsyncMock(side_effect=ValueError("boom")))
        await hub.async_setup()

    assert set(hub.camera_data) == {"cam_4"}
    assert hub.speaker_data == {}


async def test_setup_camera_failure_keeps_speaker(hass: HomeAssistant, mock_nanit_client) -> None:
    """A failing camera must not take down a working speaker (partial failure)."""
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_BOTH]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    sl_patch, coord_patch = _speaker_patches()
    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        sl_patch,
        coord_patch as sl_coord_cls,
    ):
        push_cls.return_value = MagicMock(
            async_setup=AsyncMock(side_effect=NanitConnectionError("unreachable"))
        )
        sl_coord_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()

    assert hub.camera_data == {}
    assert set(hub.speaker_data) == {"spk_4"}
    assert hub.failed_camera_uids == {"cam_4"}
    await hub.async_close()  # stops the failed camera check


async def test_get_babies_falls_back_to_raw_parse_on_keyerror(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """A /babies row without camera_uid breaks aionanit's parser; the raw parse covers it."""
    mock_nanit_client.async_get_babies.side_effect = KeyError("camera_uid")

    resp = MagicMock()
    resp.status = 200
    resp.raise_for_status = MagicMock()
    resp.json = AsyncMock(
        return_value={
            "babies": [
                {
                    "uid": "baby_5",
                    "name": "Den",
                    "speaker": {"speaker": {"uid": "spk_5"}},
                }
            ]
        }
    )
    resp_cm = MagicMock()
    resp_cm.__aenter__ = AsyncMock(return_value=resp)
    resp_cm.__aexit__ = AsyncMock(return_value=False)
    mock_nanit_client.rest_client.base_url = "https://api.example.invalid"
    mock_nanit_client.rest_client.session.get = MagicMock(return_value=resp_cm)

    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    sl_patch, coord_patch = _speaker_patches()
    with sl_patch, coord_patch as coord_cls:
        coord_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()

    assert hub.camera_data == {}
    assert set(hub.speaker_data) == {"spk_5"}
    assert hub.babies[0].camera_uid == ""
    assert hub.babies[0].speaker_uid == "spk_5"


async def test_legacy_camera_keyed_speaker_map_translates(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """A persisted speaker map keyed by camera_uid (old shape) still resolves."""
    baby = Baby(uid="baby_4", name="Nursery", camera_uid="cam_4", speaker_uid=None)
    mock_nanit_client.async_get_babies.return_value = [baby]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])

    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**mock_entry_data_v2(), "speaker_uid_map": {"cam_4": "spk_4"}},
        version=2,
        unique_id=MOCK_EMAIL,
    )
    entry.add_to_hass(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    sl_patch, coord_patch = _speaker_patches()
    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
        sl_patch,
        coord_patch as sl_coord_cls,
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        sl_coord_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()

    assert hub.speaker_uid_map == {"baby_4": "spk_4"}
    assert set(hub.speaker_data) == {"spk_4"}
    # The legacy pairing is retained for the identity migration; the
    # re-keyed map is persisted by the migration step, not the hub
    assert hub.camera_speaker_pairs == {"cam_4": "spk_4"}
    assert entry.data["speaker_uid_map"] == {"cam_4": "spk_4"}


async def test_legacy_camera_keyed_speaker_ip_still_applies(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """A speaker IP stored under the camera_uid (old shape) reaches the facade."""
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_BOTH]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])
    entry = _make_entry(hass, options={"speaker_ips": {"cam_4": "192.168.1.60"}})
    hub = NanitHub(hass, MagicMock(), entry)

    sl_patch, coord_patch = _speaker_patches()
    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
        sl_patch as sl_cls,
        coord_patch as sl_coord_cls,
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        sl_coord_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()

    assert sl_cls.call_args.kwargs["device_ip"] == "192.168.1.60"


async def test_setup_babies_without_devices_raises(hass: HomeAssistant, mock_nanit_client) -> None:
    """Babies with no cameras and no resolvable speakers must retry, not load empty."""
    mock_nanit_client.async_get_babies.return_value = [
        Baby(uid="baby_7", name="Nook", camera_uid="", speaker_uid=None)
    ]
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with pytest.raises(NanitConnectionError):
        await hub.async_setup()


async def test_raw_parse_skips_malformed_rows(hass: HomeAssistant, mock_nanit_client) -> None:
    """Rows with bad shapes or hostile uid values are dropped, not fatal."""
    mock_nanit_client.async_get_babies.side_effect = KeyError("camera_uid")

    resp = MagicMock()
    resp.status = 200
    resp.raise_for_status = MagicMock()
    resp.json = AsyncMock(
        return_value={
            "babies": [
                "not-a-dict",
                {"name": "no uid"},
                {"uid": "../../evil", "speaker": {"speaker": {"uid": "spk_ok"}}},
                {"uid": "baby_8", "name": 42, "speaker": "not-a-dict"},
                {"uid": "baby_9", "name": "Den", "speaker": {"speaker": {"uid": "bad/uid"}}},
                {"uid": "baby_10", "name": "Loft", "speaker": {"speaker": {"uid": "spk_10"}}},
            ]
        }
    )
    resp_cm = MagicMock()
    resp_cm.__aenter__ = AsyncMock(return_value=resp)
    resp_cm.__aexit__ = AsyncMock(return_value=False)
    mock_nanit_client.rest_client.base_url = "https://api.example.invalid"
    mock_nanit_client.rest_client.session.get = MagicMock(return_value=resp_cm)

    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    sl_patch, coord_patch = _speaker_patches()
    with sl_patch, coord_patch as coord_cls:
        coord_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()

    assert {baby.uid for baby in hub.babies} == {"baby_8", "baby_9", "baby_10"}
    # Only the row with a clean speaker uid produced a speaker
    assert set(hub.speaker_data) == {"spk_10"}


async def test_a_baby_row_without_a_string_uid_never_stops_its_siblings(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """The library skips a camera-less row with a numeric uid; the healthy camera sets up.

    The rows go through aionanit's real /babies parser, and the real care
    log readers run, which build the baby's code from its uid.
    """
    rows = {
        "babies": [
            {"uid": 12345, "name": "Number"},
            {"uid": "", "name": "Empty", "camera_uid": "cam_empty"},
            {"uid": "baby_1", "name": "Nursery", "camera_uid": "cam_1"},
        ]
    }
    resp = MagicMock(status=200, ok=True)
    resp.raise_for_status = MagicMock()
    resp.json = AsyncMock(return_value=rows)
    session = MagicMock()
    session.get = AsyncMock(return_value=resp)
    rest = NanitRestClient(session)

    async def get_babies() -> list[Baby]:
        return await rest.async_get_babies("token")

    mock_nanit_client.async_get_babies.side_effect = get_babies
    mock_nanit_client.async_get_calendar_result = AsyncMock(
        side_effect=lambda _uid, start, end: CareLogFetch(logs=(), start=start, end=end, dropped=0)
    )
    entry = _make_entry(hass)

    with patch("custom_components.nanit.hub.NanitCareLogCoordinator", NanitCareLogCoordinator):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    hub = entry.runtime_data.hub
    assert [baby.uid for baby in hub.babies] == ["baby_1"]
    assert set(hub.camera_data) == {"cam_1"}
    assert set(hub.care_log_coordinators) == {"baby_1"}
    assert hub.care_log_coordinators["baby_1"].last_update_success
    assert await hass.config_entries.async_unload(entry.entry_id)


_ROW_1 = {"uid": "baby_1", "name": "Nursery", "camera_uid": "cam_1"}
_ROW_2 = {"uid": "baby_2", "name": "Bedroom", "camera_uid": "cam_2"}


def _answer_babies(client: MagicMock, body: object, *, fallback: bool) -> None:
    """Answer the hub's /babies fetch with this body, through the real parse.

    ``fallback`` sends it down the hub's own raw parse instead of the library's.
    """
    resp = MagicMock(status=200, ok=True)
    resp.raise_for_status = MagicMock()
    resp.json = AsyncMock(return_value=body)
    if fallback:
        client.async_get_babies.side_effect = KeyError("camera_uid")
        client.async_get_babies_result.side_effect = KeyError("camera_uid")
        resp_cm = MagicMock()
        resp_cm.__aenter__ = AsyncMock(return_value=resp)
        resp_cm.__aexit__ = AsyncMock(return_value=False)
        client.rest_client.base_url = "https://api.example.invalid"
        client.rest_client.session.get = MagicMock(return_value=resp_cm)
        return
    session = MagicMock()
    session.get = AsyncMock(return_value=resp)
    rest = NanitRestClient(session)

    async def get_babies() -> list[Baby]:
        return await rest.async_get_babies("token")

    async def get_babies_result() -> object:
        return await rest.async_get_babies_result("token")

    client.async_get_babies.side_effect = get_babies
    client.async_get_babies_result.side_effect = get_babies_result


async def _set_up_twice(
    hass: HomeAssistant, client: MagicMock, rows: list[object], *, fallback: bool
) -> set[str]:
    """Set up with both cameras, then again with these /babies rows; return the cameras left."""
    from homeassistant.helpers import device_registry as dr

    client.async_get_babies.return_value = [MOCK_BABY_1, MOCK_BABY_2]
    client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])
    entry = _make_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    dev_reg = dr.async_get(hass)

    def cameras() -> set[str]:
        return {
            identifier[1]
            for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
            for identifier in device.identifiers
            if identifier[0] == DOMAIN
        }

    assert cameras() == {"cam_1", "cam_2"}
    assert await hass.config_entries.async_unload(entry.entry_id)

    _answer_babies(client, {"babies": rows}, fallback=fallback)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert set(entry.runtime_data.hub.camera_data) == {"cam_1"}
    left = cameras()
    assert await hass.config_entries.async_unload(entry.entry_id)
    return left


@pytest.mark.parametrize("fallback", [False, True], ids=["library", "fallback"])
@pytest.mark.parametrize(
    "unreadable",
    [
        None,
        {**_ROW_2, "uid": 12345},
        {**_ROW_2, "camera_uid": {"uid": "cam_2"}},
        {**_ROW_2, "uid": "../baby_2"},
        {**_ROW_2, "camera_uid": "cam_2/../x"},
    ],
    ids=["null_row", "numeric_uid", "object_camera_uid", "bad_uid", "bad_camera_uid"],
)
async def test_an_unreadable_baby_row_keeps_its_registered_device(
    hass: HomeAssistant, mock_nanit_client, unreadable: object, fallback: bool
) -> None:
    """A /babies answer with a row it could not read is not the whole account.

    The readable baby sets up; the other one's camera stays registered.
    """
    left = await _set_up_twice(hass, mock_nanit_client, [_ROW_1, unreadable], fallback=fallback)

    assert left == {"cam_1", "cam_2"}


@pytest.mark.parametrize("fallback", [False, True], ids=["library", "fallback"])
async def test_a_complete_babies_answer_without_a_camera_removes_it(
    hass: HomeAssistant, mock_nanit_client, fallback: bool
) -> None:
    """When every row was read, a camera missing from them is removed as before."""
    left = await _set_up_twice(hass, mock_nanit_client, [_ROW_1], fallback=fallback)

    assert left == {"cam_1"}


@pytest.mark.parametrize("fallback", [False, True], ids=["library", "fallback"])
async def test_an_unreadable_baby_row_keeps_its_saved_speaker_pairing(
    hass: HomeAssistant, mock_nanit_client, fallback: bool
) -> None:
    """A baby whose row could not be read keeps its saved Sound & Light pairing.

    The saved map is the fallback for a later /babies answer that leaves the
    speaker out, so a setup that saw only part of the account must not shrink it.
    """
    from custom_components.nanit import _async_migrate_sl_identities

    stored = {"baby_1": "spk_1", "baby_2": "spk_2"}
    rows = [{**_ROW_1, "speaker": {"speaker": {"uid": "spk_1"}}}, {**_ROW_2, "uid": 12345}]
    _answer_babies(mock_nanit_client, {"babies": rows}, fallback=fallback)
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**mock_entry_data_v2(), "speaker_uid_map": stored},
        version=2,
        unique_id=MOCK_EMAIL,
    )
    entry.add_to_hass(hass)
    hub = NanitHub(hass, MagicMock(), entry)
    sl_patch, coord_patch = _speaker_patches()
    with sl_patch, coord_patch as coord_cls:
        coord_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()

    assert hub.babies_complete is False
    assert hub.speaker_uid_map == {"baby_1": "spk_1"}
    await _async_migrate_sl_identities(hass, entry, hub)

    assert entry.data["speaker_uid_map"] == stored
    await hub.async_close()


_INCOMPLETE_WARNING = "Part of Nanit's list of babies could not be read"
_UNREADABLE_ROWS = [_ROW_1, {**_ROW_2, "uid": 12345}]


@pytest.mark.parametrize("fallback", [False, True], ids=["library", "fallback"])
@pytest.mark.parametrize(
    ("at_setup", "later", "warnings"),
    [
        (_UNREADABLE_ROWS, _UNREADABLE_ROWS, 1),
        ([_ROW_1, _ROW_2], [_ROW_1, _ROW_2], 0),
        ([_ROW_1, _ROW_2], _UNREADABLE_ROWS, 0),
    ],
    ids=["unreadable_at_setup", "complete", "unreadable_only_later"],
)
async def test_an_unreadable_baby_row_at_setup_is_warned_about_once(
    hass: HomeAssistant,
    mock_nanit_client,
    caplog: pytest.LogCaptureFixture,
    at_setup: list[object],
    later: list[object],
    warnings: int,
    fallback: bool,
) -> None:
    """Only the setup read decides removal, so only it warns, and without the row.

    Later reads of /babies (the network and failed-camera checks) never warn.
    """
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])
    _answer_babies(mock_nanit_client, {"babies": at_setup}, fallback=fallback)
    entry = _make_entry(hass)

    with caplog.at_level("WARNING", logger="custom_components.nanit.hub"):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        hub = entry.runtime_data.hub
        _answer_babies(mock_nanit_client, {"babies": later}, fallback=fallback)
        for _ in range(3):
            babies = await hub.async_get_babies_tolerant()
            assert len(babies) == (1 if later is _UNREADABLE_ROWS else 2)

    assert hub.babies_complete is (at_setup is not _UNREADABLE_ROWS)
    records = [r for r in caplog.records if _INCOMPLETE_WARNING in r.getMessage()]
    assert len(records) == warnings
    for record in records:
        assert record.levelname == "WARNING"
        message = record.getMessage()
        assert "(unreadable entries: 1)" in message
        for detail in ("12345", "baby_", "cam_", "Bedroom", "Nursery", MOCK_EMAIL):
            assert detail not in message
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("fallback", [False, True], ids=["library", "fallback"])
@pytest.mark.parametrize("body", [{"babies": None}, {}, []], ids=["null_list", "no_list", "list"])
async def test_a_babies_answer_of_the_wrong_shape_fails_setup(
    hass: HomeAssistant, mock_nanit_client, body: object, fallback: bool
) -> None:
    """An answer without a list of babies is a failed request, not an empty account."""
    _answer_babies(mock_nanit_client, body, fallback=fallback)
    hub = NanitHub(hass, MagicMock(), _make_entry(hass))

    with pytest.raises(NanitConnectionError, match="no babies list"):
        await hub.async_setup()


async def test_raw_parse_keeps_the_dates_of_a_valid_baby_beside_a_malformed_one(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """One bad row sends /babies down the raw parse; the good rows keep every field."""
    mock_nanit_client.async_get_babies.side_effect = KeyError("uid")

    resp = MagicMock()
    resp.status = 200
    resp.raise_for_status = MagicMock()
    resp.json = AsyncMock(
        return_value={
            "babies": [
                {"name": "no uid", "birthdate": "2024-01-01"},
                {
                    "uid": "baby_11",
                    "name": "Loft",
                    "camera_uid": "cam_11",
                    "birthdate": "2025-06-01",
                    "created_at": "2025-06-02T08:00:00+00:00",
                    "speaker": {"speaker": {"uid": "spk_11"}},
                },
            ]
        }
    )
    resp_cm = MagicMock()
    resp_cm.__aenter__ = AsyncMock(return_value=resp)
    resp_cm.__aexit__ = AsyncMock(return_value=False)
    mock_nanit_client.rest_client.base_url = "https://api.example.invalid"
    mock_nanit_client.rest_client.session.get = MagicMock(return_value=resp_cm)
    hub = NanitHub(hass, MagicMock(), _make_entry(hass))

    (baby,) = await hub.async_get_babies_tolerant()

    assert baby == Baby(
        uid="baby_11",
        name="Loft",
        camera_uid="cam_11",
        speaker_uid="spk_11",
        birth_date=date(2025, 6, 1),
        created_at=datetime(2025, 6, 2, 8, tzinfo=UTC).timestamp(),
    )


async def test_via_device_cleared_when_camera_fails(hass: HomeAssistant, mock_nanit_client) -> None:
    """A speaker must not reference a camera device that never registered."""
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_BOTH]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    sl_patch, coord_patch = _speaker_patches()
    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        sl_patch,
        coord_patch as sl_coord_cls,
    ):
        push_cls.return_value = MagicMock(
            async_setup=AsyncMock(side_effect=NanitConnectionError("unreachable"))
        )
        coordinator = MagicMock(async_setup=AsyncMock())
        coordinator.via_camera_uid = "cam_4"
        sl_coord_cls.return_value = coordinator
        await hub.async_setup()

    assert hub.speaker_data["spk_4"].coordinator.via_camera_uid is None
    await hub.async_close()  # stops the failed camera check


async def test_cloud_coordinator_failure_degrades_not_blocks(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """A failing optional cloud coordinator disables its sensors, not the entry.

    first_refresh surfaces failure as ConfigEntryNotReady; letting it escape
    _setup_camera would retry-loop the whole entry forever (regression test
    for the mixed-account setup loop).
    """
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        cloud_cls.return_value = MagicMock(
            async_config_entry_first_refresh=AsyncMock(side_effect=ConfigEntryNotReady())
        )
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        await hub.async_setup()

    data = hub.camera_data[MOCK_BABY_1.camera_uid]
    assert data.cloud_coordinator is None
    assert data.network_coordinator is not None


async def test_network_coordinator_failure_degrades_not_blocks(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """A failing optional network coordinator disables its sensors, not the entry."""
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(
            async_config_entry_first_refresh=AsyncMock(side_effect=ConfigEntryNotReady())
        )
        await hub.async_setup()

    data = hub.camera_data[MOCK_BABY_1.camera_uid]
    assert data.cloud_coordinator is not None
    assert data.network_coordinator is None


async def test_first_refresh_auth_failure_propagates(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """ConfigEntryAuthFailed from a coordinator must still reach HA setup."""
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        cloud_cls.return_value = MagicMock(
            async_config_entry_first_refresh=AsyncMock(side_effect=ConfigEntryAuthFailed())
        )
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        with pytest.raises(ConfigEntryAuthFailed):
            await hub.async_setup()


async def test_network_coordinator_survives_camera_less_row(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """The network coordinator polls via the hub's tolerant fetch.

    A camera-less baby row on a mixed account must not blow up the poll
    (regression test for the mixed-account setup loop: the coordinator
    previously used aionanit's strict parser, which raised KeyError).
    """
    net = NetworkInfo(ssid="wifi", frequency_mhz=5200, signal_dbm=-50)
    cam_baby = Baby(uid="baby_1", name="Nursery", camera_uid="cam_1", network=net)
    speaker_baby = Baby(uid="baby_9", name="Mae", camera_uid="", speaker_uid="spk_9")

    hub = MagicMock()
    hub.async_get_babies_tolerant = AsyncMock(return_value=[cam_baby, speaker_baby])
    hub.failed_camera_uids = set()
    entry = _make_entry(hass)

    coordinator = NanitNetworkCoordinator(hass, entry, hub, cam_baby)
    assert await coordinator._async_update_data() is net


async def test_camera_stopped_when_setup_times_out(hass: HomeAssistant, mock_nanit_client) -> None:
    """A camera whose setup times out must be stopped, not left running.

    Before the fix, the wait_for cancellation orphaned the half-started
    camera: its sockets and refresh loops ran for the entry's lifetime
    with no entities attached.
    """
    cams: dict[str, MagicMock] = {}

    def _factory(**kw):
        cam = _make_mock_camera(kw["uid"], kw["baby_uid"])
        cams[kw["uid"]] = cam
        return cam

    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_1, MOCK_BABY_2]
    mock_nanit_client.camera.side_effect = _factory

    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
        patch("custom_components.nanit.hub._CAMERA_SETUP_TIMEOUT", 0.01),
    ):

        async def _hang_forever():
            await asyncio.sleep(3600)

        def push_factory(_hass, _entry, camera, _baby):
            mock = MagicMock()
            if camera.uid == MOCK_BABY_1.camera_uid:
                mock.async_setup = _hang_forever
            else:
                mock.async_setup = AsyncMock()
            return mock

        push_cls.side_effect = push_factory
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        await hub.async_setup()

    cams[MOCK_BABY_1.camera_uid].async_stop.assert_awaited_once()
    cams[MOCK_BABY_2.camera_uid].async_stop.assert_not_awaited()
    assert MOCK_BABY_2.camera_uid in hub.camera_data
    await hub.async_close()  # stops the failed camera check


async def test_camera_stopped_when_setup_fails(hass: HomeAssistant, mock_nanit_client) -> None:
    """A camera whose coordinator setup fails must be stopped too."""
    cams: dict[str, MagicMock] = {}

    def _factory(**kw):
        cam = _make_mock_camera(kw["uid"], kw["baby_uid"])
        cams[kw["uid"]] = cam
        return cam

    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_1, MOCK_BABY_2]
    mock_nanit_client.camera.side_effect = _factory

    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as net_cls,
    ):

        def push_factory(_hass, _entry, camera, _baby):
            mock = MagicMock()
            if camera.uid == MOCK_BABY_1.camera_uid:
                mock.async_setup = AsyncMock(side_effect=NanitConnectionError("unreachable"))
            else:
                mock.async_setup = AsyncMock()
            return mock

        push_cls.side_effect = push_factory
        cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        await hub.async_setup()

    cams[MOCK_BABY_1.camera_uid].async_stop.assert_awaited_once()
    assert MOCK_BABY_1.camera_uid in hub.failed_camera_uids
    assert MOCK_BABY_2.camera_uid in hub.camera_data
    await hub.async_close()  # stops the failed camera check


async def _setup_with_failing_speaker(hass, mock_nanit_client, speaker_setup):
    """Set up MOCK_BABY_BOTH with a working camera and the given speaker setup."""
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_BOTH]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)

    sl_patch, coord_patch = _speaker_patches()
    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        sl_patch as sl_cls,
        coord_patch as sl_coord_cls,
        patch("custom_components.nanit.hub._SPEAKER_SETUP_TIMEOUT", 0.01),
    ):
        sl_cls.side_effect = lambda **_kw: MagicMock(async_stop=AsyncMock())
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        sl_coord_cls.return_value = MagicMock(async_setup=speaker_setup)
        await hub.async_setup()
        stopped = sl_coord_cls.call_args.args[2]
        # A later lookup builds a fresh instance instead of the stopped one.
        fresh = hub.get_sound_light("spk_4")
    return hub, stopped, fresh


async def test_speaker_stopped_when_setup_times_out(
    hass: HomeAssistant, mock_nanit_client, caplog: pytest.LogCaptureFixture
) -> None:
    """A speaker whose setup times out is stopped and dropped, not left reconnecting."""

    async def _hang_forever():
        await asyncio.sleep(3600)

    with caplog.at_level("WARNING", logger="custom_components.nanit.hub"):
        hub, stopped, fresh = await _setup_with_failing_speaker(
            hass, mock_nanit_client, _hang_forever
        )

    stopped.async_stop.assert_awaited_once()
    assert fresh is not stopped
    assert hub.speaker_data == {}
    assert set(hub.camera_data) == {"cam_4"}
    assert "disabled until the integration is reloaded: TimeoutError" in caplog.text
    await hub.async_close()


async def test_speaker_stopped_when_setup_fails(hass: HomeAssistant, mock_nanit_client) -> None:
    """A speaker whose coordinator setup fails is stopped and dropped too."""
    hub, stopped, fresh = await _setup_with_failing_speaker(
        hass, mock_nanit_client, AsyncMock(side_effect=ValueError("boom"))
    )

    stopped.async_stop.assert_awaited_once()
    assert fresh is not stopped
    assert hub.speaker_data == {}
    assert set(hub.camera_data) == {"cam_4"}
    await hub.async_close()


async def test_timed_out_speaker_leaves_no_reconnect_loop(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """With the real S&L transport, nothing keeps connecting after a setup timeout.

    The relay accepts the connection and stalls, so each connect fails late
    and the start runs past the setup timeout.
    """
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_BOTH]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])
    entry = _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)
    attempts = 0

    async def _slow_fail(*_args, **_kwargs):
        nonlocal attempts
        attempts += 1
        await asyncio.sleep(0.05)
        raise TimeoutError("timed out during opening handshake")

    async def _no_lan_host(_uid: str) -> None:
        return None

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub._SPEAKER_SETUP_TIMEOUT", 0.1),
        patch(
            "custom_components.nanit.hub.make_local_host_resolver",
            return_value=_no_lan_host,
        ),
        patch.object(sl_transport.websockets, "connect", _slow_fail),
        patch.object(sl_transport, "_reconnect_backoff", lambda _r: 0.05),
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()
        before = attempts
        await asyncio.sleep(0.3)

    assert before > 0
    assert attempts == before
    assert hub.speaker_data == {}
    await hub.async_close()


async def _setup_moved_speaker(hass, mock_nanit_client, stored_map):
    """Speaker spk_7 moved from Den (baby_a) to Nursery (baby_b) in the app."""
    mock_nanit_client.async_get_babies.return_value = [
        Baby(uid="baby_a", name="Den", camera_uid="", speaker_uid=None),
        Baby(uid="baby_b", name="Nursery", camera_uid="", speaker_uid="spk_7"),
    ]
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**mock_entry_data_v2(), "speaker_uid_map": stored_map},
        version=2,
        unique_id=MOCK_EMAIL,
    )
    entry.add_to_hass(hass)
    hub = NanitHub(hass, MagicMock(), entry)
    sl_patch, coord_patch = _speaker_patches()
    with sl_patch, coord_patch as coord_cls:
        coord_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()
    return hub, coord_cls


async def test_speaker_moved_between_babies_is_set_up_once(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """The live row wins, so the stale stored pairing doesn't set the speaker up again."""
    hub, coord_cls = await _setup_moved_speaker(hass, mock_nanit_client, {"baby_a": "spk_7"})

    assert hub.speaker_uid_map == {"baby_b": "spk_7"}
    assert coord_cls.call_count == 1
    assert hub.speaker_data["spk_7"].baby.uid == "baby_b"


async def test_speaker_moved_from_a_legacy_camera_keyed_entry_is_set_up_once(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """Same for the old camera-keyed shape, whose pairing the migration still needs."""
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])
    mock_nanit_client.async_get_babies.return_value = [
        Baby(uid="baby_a", name="Den", camera_uid="cam_a", speaker_uid=None),
        Baby(uid="baby_b", name="Nursery", camera_uid="", speaker_uid="spk_7"),
    ]
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**mock_entry_data_v2(), "speaker_uid_map": {"cam_a": "spk_7"}},
        version=2,
        unique_id=MOCK_EMAIL,
    )
    entry.add_to_hass(hass)
    hub = NanitHub(hass, MagicMock(), entry)
    sl_patch, coord_patch = _speaker_patches()
    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        sl_patch,
        coord_patch as coord_cls,
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        coord_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()

    assert hub.speaker_uid_map == {"baby_b": "spk_7"}
    assert coord_cls.call_count == 1
    assert hub.camera_speaker_pairs == {"cam_a": "spk_7"}


async def test_stored_pairings_still_fill_in_for_a_missing_row(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """A stored pairing is still used when no live row claims its speaker."""
    hub, coord_cls = await _setup_moved_speaker(
        hass, mock_nanit_client, {"baby_a": "spk_8", "baby_b": "spk_7"}
    )

    assert hub.speaker_uid_map == {"baby_a": "spk_8", "baby_b": "spk_7"}
    assert coord_cls.call_count == 2


async def test_map_saved_with_the_speaker_under_both_babies_sets_it_up_once(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """Main persisted both pairings after a move, and the first stored one wins."""
    mock_nanit_client.async_get_babies.return_value = [
        Baby(uid="baby_a", name="Den", camera_uid="", speaker_uid=None),
        Baby(uid="baby_b", name="Nursery", camera_uid="", speaker_uid=None),
    ]
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**mock_entry_data_v2(), "speaker_uid_map": {"baby_b": "spk_7", "baby_a": "spk_7"}},
        version=2,
        unique_id=MOCK_EMAIL,
    )
    entry.add_to_hass(hass)
    hub = NanitHub(hass, MagicMock(), entry)
    sl_patch, coord_patch = _speaker_patches()
    with sl_patch, coord_patch as coord_cls:
        coord_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()

    assert hub.speaker_uid_map == {"baby_b": "spk_7"}
    assert coord_cls.call_count == 1


# ---------------------------------------------------------------------------
# Unpaired speakers (no baby paired, found via the app's pairing view)
# ---------------------------------------------------------------------------


def _candidate(uid: str, status: str, name: str = "Living Room"):
    from aionanit.models import SpeakerCandidate

    return SpeakerCandidate(uid=uid, name=name, status=status)


async def _setup_with_candidates(hass, mock_nanit_client, candidates, entry=None):
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_SPEAKER_ONLY]
    if isinstance(candidates, BaseException):
        mock_nanit_client.async_get_speaker_candidates.side_effect = candidates
    else:
        mock_nanit_client.async_get_speaker_candidates.return_value = candidates
    entry = entry or _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)
    sl_patch, coord_patch = _speaker_patches()
    with sl_patch, coord_patch as coord_cls:
        coord_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()
    return hub, coord_cls


async def test_unpaired_speaker_is_set_up(hass: HomeAssistant, mock_nanit_client) -> None:
    """An available speaker gets its own device next to the paired one."""
    hub, coord_cls = await _setup_with_candidates(
        hass,
        mock_nanit_client,
        [_candidate("spk_5", "currently-coupled", "Den"), _candidate("spk_9", "available")],
    )

    mock_nanit_client.async_get_speaker_candidates.assert_awaited_once_with("baby_5")
    assert set(hub.speaker_data) == {"spk_5", "spk_9"}
    placeholder = hub.speaker_data["spk_9"].baby
    assert (placeholder.uid, placeholder.name, placeholder.camera_uid) == ("", "Living Room", "")
    assert hub.unpaired_speakers == {"spk_9": "Living Room"}
    assert "spk_9" in hub.live_device_uids
    vias = [call.kwargs["via_camera_uid"] for call in coord_cls.call_args_list]
    assert vias == [None, None]


async def test_speakers_paired_elsewhere_are_ignored(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """Only "available" speakers are unpaired, and a baby's own speaker is never doubled."""
    hub, _ = await _setup_with_candidates(
        hass,
        mock_nanit_client,
        [_candidate("spk_7", "already-coupled"), _candidate("spk_5", "available")],
    )

    assert set(hub.speaker_data) == {"spk_5"}
    assert hub.unpaired_speakers == {}


async def test_manual_speaker_set_up_on_an_account_with_no_babies(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """A Sound + Light app-only account reports no babies; a hand-added speaker still works."""
    mock_nanit_client.async_get_babies.return_value = []
    entry = _make_entry(
        hass,
        options={
            "manual_speakers": {"L151ABC1234567": "Nursery", "../bad": "Bad"},
            "speaker_ips": {"L151ABC1234567": "192.168.1.72"},
        },
    )
    hub = NanitHub(hass, MagicMock(), entry)
    sl_patch, coord_patch = _speaker_patches()
    with sl_patch as sl_cls, coord_patch as coord_cls:
        coord_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()

    assert set(hub.speaker_data) == {"L151ABC1234567"}
    placeholder = hub.speaker_data["L151ABC1234567"].baby
    assert (placeholder.uid, placeholder.name) == ("", "Nursery")
    assert sl_cls.call_args.kwargs["device_ip"] == "192.168.1.72"
    assert hub.manual_speakers == {"L151ABC1234567": "Nursery"}


async def test_unnamed_manual_speaker_gets_a_clean_device_name(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """No name stored means the uid fallback, never an HTML-escaped "&amp;"."""
    from custom_components.nanit.sanitize import speaker_display_name

    mock_nanit_client.async_get_babies.return_value = []
    entry = _make_entry(hass, options={"manual_speakers": {"L151ABC1234567": ""}})
    hub = NanitHub(hass, MagicMock(), entry)
    sl_patch, coord_patch = _speaker_patches()
    with sl_patch, coord_patch as coord_cls:
        coord_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()

    placeholder = hub.speaker_data["L151ABC1234567"].baby
    assert speaker_display_name(placeholder.name, "L151ABC1234567") == "Sound & Light L151ABC1"


async def test_manual_speaker_already_reported_is_not_set_up_twice(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_SPEAKER_ONLY]
    mock_nanit_client.async_get_speaker_candidates.return_value = []
    entry = _make_entry(hass, options={"manual_speakers": {"spk_5": "Den"}})
    hub = NanitHub(hass, MagicMock(), entry)
    sl_patch, coord_patch = _speaker_patches()
    with sl_patch, coord_patch as coord_cls:
        coord_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()

    assert set(hub.speaker_data) == {"spk_5"}
    assert coord_cls.call_count == 1


async def test_manual_speaker_reported_as_unpaired_is_not_set_up_twice(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """The cloud's unpaired list also counts, compared regardless of case."""
    entry = _make_entry(hass, options={"manual_speakers": {"SPK_9": "Den"}})
    hub, coord_cls = await _setup_with_candidates(
        hass, mock_nanit_client, [_candidate("spk_9", "available")], entry=entry
    )

    assert set(hub.speaker_data) == {"spk_5", "spk_9"}
    assert coord_cls.call_count == 2


async def test_unpaired_lookup_failure_falls_back_to_stored(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """A failed lookup keeps the last known unpaired speakers and is never fatal."""
    entry = _make_entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "unpaired_speakers": {"spk_9": "Living Room"}}
    )
    hub, _ = await _setup_with_candidates(
        hass, mock_nanit_client, NanitConnectionError("HTTP 500"), entry=entry
    )

    assert set(hub.speaker_data) == {"spk_5", "spk_9"}
    assert hub.unpaired_speakers == {"spk_9": "Living Room"}
    # Not live: the account did not confirm it this boot.
    assert "spk_9" not in hub.live_device_uids


async def test_unpaired_lookup_auth_error_does_not_force_reauth(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    hub, _ = await _setup_with_candidates(hass, mock_nanit_client, NanitAuthError("nope"))

    assert set(hub.speaker_data) == {"spk_5"}
    assert hub.unpaired_speakers == {}


# ---------------------------------------------------------------------------
# Account-wide lookup (GET /speakers), for accounts with no baby to ask
# ---------------------------------------------------------------------------


def _account_speaker(uid: str, name: str = "Nursery", attached: bool = False):
    from aionanit.models import AccountSpeaker

    return AccountSpeaker(uid=uid, name=name, attached_to_baby=attached)


async def _setup_hub(hass, mock_nanit_client, entry=None):
    entry = entry or _make_entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)
    sl_patch, coord_patch = _speaker_patches()
    with sl_patch as sl_cls, coord_patch as coord_cls:
        coord_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()
    return hub, sl_cls


async def test_sound_light_only_account_is_discovered_without_babies(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """An account set up only in the Sound + Light app has no babies; /speakers finds it."""
    mock_nanit_client.async_get_babies.return_value = []
    mock_nanit_client.async_get_account_speakers.return_value = [
        _account_speaker("L151ABC1234567", "Nursery"),
        _account_speaker("spk_paired", "Den", attached=True),
    ]
    entry = _make_entry(hass, options={"speaker_ips": {"L151ABC1234567": "192.168.1.72"}})
    hub, sl_cls = await _setup_hub(hass, mock_nanit_client, entry)

    mock_nanit_client.async_get_speaker_candidates.assert_not_awaited()
    assert set(hub.speaker_data) == {"L151ABC1234567"}
    assert hub.speaker_data["L151ABC1234567"].baby.name == "Nursery"
    assert hub.unpaired_speakers == {"L151ABC1234567": "Nursery"}
    assert hub.unpaired_resolved
    assert "L151ABC1234567" in hub.live_device_uids
    assert sl_cls.call_args.kwargs["device_ip"] == "192.168.1.72"


async def test_account_lookup_is_the_fallback_when_the_pairing_view_fails(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    mock_nanit_client.async_get_account_speakers.return_value = [_account_speaker("spk_9")]
    hub, _ = await _setup_with_candidates(hass, mock_nanit_client, NanitConnectionError("500"))

    assert set(hub.speaker_data) == {"spk_5", "spk_9"}
    assert "spk_9" in hub.live_device_uids


async def test_account_lookup_not_used_when_the_pairing_view_answers(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    await _setup_with_candidates(hass, mock_nanit_client, [_candidate("spk_9", "available")])

    mock_nanit_client.async_get_account_speakers.assert_not_awaited()


async def test_manual_entry_for_a_discovered_machine_is_set_up_once(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """A machine added by hand before discovery existed keeps one device."""
    mock_nanit_client.async_get_babies.return_value = []
    mock_nanit_client.async_get_account_speakers.return_value = [
        _account_speaker("L151ABC1234567", "Nursery")
    ]
    entry = _make_entry(hass, options={"manual_speakers": {"L151ABC1234567": "My name"}})
    hub, sl_cls = await _setup_hub(hass, mock_nanit_client, entry)

    assert set(hub.speaker_data) == {"L151ABC1234567"}
    assert sl_cls.call_count == 1


async def test_failed_account_lookup_without_babies_uses_the_stored_list(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    mock_nanit_client.async_get_babies.return_value = []
    mock_nanit_client.async_get_account_speakers.side_effect = NanitAuthError("nope")
    entry = _make_entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "unpaired_speakers": {"L151ABC1234567": "Nursery"}}
    )
    hub, _ = await _setup_hub(hass, mock_nanit_client, entry)

    assert set(hub.speaker_data) == {"L151ABC1234567"}
    assert "L151ABC1234567" not in hub.live_device_uids


async def test_account_with_nothing_on_it_sets_nothing_up(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """Only attached machines (whose baby /babies didn't return) means nothing to set up."""
    mock_nanit_client.async_get_babies.return_value = []
    mock_nanit_client.async_get_account_speakers.return_value = [
        _account_speaker("spk_paired", attached=True)
    ]
    hub, sl_cls = await _setup_hub(hass, mock_nanit_client)

    assert hub.speaker_data == {}
    sl_cls.assert_not_called()


async def test_failed_account_lookup_with_nothing_stored_retries(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """No babies, nothing stored and a failed lookup: retry instead of loading empty."""
    mock_nanit_client.async_get_babies.return_value = []
    mock_nanit_client.async_get_account_speakers.side_effect = NanitConnectionError("HTTP 500")

    with pytest.raises(NanitConnectionError):
        await _setup_hub(hass, mock_nanit_client)


async def test_unpaired_speaker_failure_keeps_the_rest(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """An unpaired speaker that fails to start is non-fatal like any other."""
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_SPEAKER_ONLY]
    mock_nanit_client.async_get_speaker_candidates.return_value = [_candidate("spk_9", "available")]
    hub = NanitHub(hass, MagicMock(), _make_entry(hass))
    sl_patch, coord_patch = _speaker_patches()
    with sl_patch, coord_patch as coord_cls:

        def _make(*args, **kwargs):
            baby = args[3]
            fail = AsyncMock(side_effect=NanitConnectionError("down"))
            return MagicMock(async_setup=fail if not baby.uid else AsyncMock())

        coord_cls.side_effect = _make
        await hub.async_setup()

    assert set(hub.speaker_data) == {"spk_5"}


async def test_successful_lookup_merges_with_stored_list(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """One omission from a live lookup must not drop a known speaker."""
    entry = _make_entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "unpaired_speakers": {"spk_8": "Kitchen"}}
    )
    hub, _ = await _setup_with_candidates(
        hass, mock_nanit_client, [_candidate("spk_9", "available")], entry=entry
    )

    assert hub.unpaired_speakers == {"spk_8": "Kitchen", "spk_9": "Living Room"}
    assert set(hub.speaker_data) == {"spk_5", "spk_8", "spk_9"}
    # Only the live one counts as live, so the user can still delete spk_8.
    assert "spk_9" in hub.live_device_uids
    assert "spk_8" not in hub.live_device_uids


async def test_malformed_uids_are_ignored(hass: HomeAssistant, mock_nanit_client) -> None:
    """Uids become registry ids, file names and URL paths, so they are validated."""
    entry = _make_entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "unpaired_speakers": {"../etc": "Bad", "spk_8": "Kitchen"}}
    )
    hub, _ = await _setup_with_candidates(
        hass,
        mock_nanit_client,
        [_candidate("spk/9", "available"), _candidate("spk_9", "available")],
        entry=entry,
    )

    assert hub.unpaired_speakers == {"spk_8": "Kitchen", "spk_9": "Living Room"}


async def test_speaker_unpaired_in_the_app_leaves_the_stale_map(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """A speaker only the persisted map remembers moves to unpaired when the view says so."""
    entry = _make_entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "speaker_uid_map": {"baby_5": "spk_7"}}
    )
    mock_nanit_client.async_get_babies.return_value = [
        Baby(uid="baby_5", name="Den", camera_uid="", speaker_uid=None)
    ]
    mock_nanit_client.async_get_speaker_candidates.return_value = [
        _candidate("spk_7", "available", "Den machine")
    ]
    hub = NanitHub(hass, MagicMock(), entry)
    sl_patch, coord_patch = _speaker_patches()
    with sl_patch, coord_patch as coord_cls:
        coord_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()

    assert hub.speaker_uid_map == {}
    assert hub.unpaired_from_map == {"spk_7"}
    assert hub.unpaired_speakers == {"spk_7": "Den machine"}
    assert hub.speaker_data["spk_7"].baby.uid == ""


async def test_live_babies_row_wins_over_the_view(hass: HomeAssistant, mock_nanit_client) -> None:
    """A speaker a live /babies row claims stays paired even if the view disagrees."""
    hub, _ = await _setup_with_candidates(
        hass, mock_nanit_client, [_candidate("spk_5", "available")]
    )

    assert hub.speaker_uid_map == {"baby_5": "spk_5"}
    assert hub.unpaired_from_map == set()
    assert hub.unpaired_speakers == {}


async def test_lookup_tries_the_next_baby(hass: HomeAssistant, mock_nanit_client) -> None:
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_SPEAKER_ONLY, MOCK_BABY_BOTH]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_mock_camera(kw["uid"], kw["baby_uid"])
    mock_nanit_client.async_get_speaker_candidates.side_effect = [
        NanitConnectionError("HTTP 403"),
        [_candidate("spk_9", "available")],
    ]
    hub = NanitHub(hass, MagicMock(), _make_entry(hass))
    sl_patch, coord_patch = _speaker_patches()
    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        sl_patch,
        coord_patch as coord_cls,
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        coord_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()

    assert mock_nanit_client.async_get_speaker_candidates.await_count == 2
    assert hub.unpaired_speakers == {"spk_9": "Living Room"}
    assert "spk_9" in hub.live_device_uids


async def test_fallback_to_stored_list_warns(
    hass: HomeAssistant, mock_nanit_client, caplog: pytest.LogCaptureFixture
) -> None:
    entry = _make_entry(hass)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "unpaired_speakers": {"spk_9": "Living Room"}}
    )
    # Both lookups fail, so only the stored list is left.
    mock_nanit_client.async_get_account_speakers.side_effect = NanitConnectionError("HTTP 500")
    await _setup_with_candidates(
        hass, mock_nanit_client, NanitConnectionError("HTTP 500"), entry=entry
    )

    assert "using the 1 from the last lookup" in caplog.text


async def test_unnamed_unpaired_speaker_failure_logs_a_real_name(
    hass: HomeAssistant, mock_nanit_client, caplog: pytest.LogCaptureFixture
) -> None:
    mock_nanit_client.async_get_babies.return_value = [MOCK_BABY_SPEAKER_ONLY]
    mock_nanit_client.async_get_speaker_candidates.return_value = [
        _candidate("spk_9abcdefgh", "available", "")
    ]
    hub = NanitHub(hass, MagicMock(), _make_entry(hass))
    sl_patch, coord_patch = _speaker_patches()
    with sl_patch, coord_patch as coord_cls:

        def _make(*args, **kwargs):
            fail = AsyncMock(side_effect=NanitConnectionError("down"))
            return MagicMock(async_setup=fail if not args[3].uid else AsyncMock())

        coord_cls.side_effect = _make
        await hub.async_setup()

    assert "Sound & Light Machine for Sound & Light spk_9abc failed" in caplog.text
