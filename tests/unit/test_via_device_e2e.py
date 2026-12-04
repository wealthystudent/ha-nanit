"""End-to-end device linking through the real entity platforms.

Sets up a whole config entry with hass.config_entries (no patched
async_forward_entry_setups), so every platform adds its entities and HA's
own entity platform builds the device registry from their DeviceInfo.
"""

from __future__ import annotations

import logging
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from aionanit.exceptions import NanitConnectionError
from aionanit.models import (
    Baby,
    CameraState,
    ConnectionInfo,
    ConnectionState,
    ControlState,
    SensorState,
    SettingsState,
)
from custom_components.nanit.aionanit_sl.models import SoundLightFullState
from custom_components.nanit.const import DOMAIN
from custom_components.nanit.device_links import HAS_DEVICE_ID_LINKS, async_get_device

from .conftest import MOCK_EMAIL, mock_entry_data_v2
from .harness import MockConfigEntry

_ = sys.modules.setdefault("turbojpeg", MagicMock(TurboJPEG=MagicMock()))

BABY = Baby(uid="baby_4", name="Nursery", camera_uid="cam_4", speaker_uid="spk_4")
DEPRECATION = "Detected that custom integration 'nanit' calls"


def _camera_state() -> CameraState:
    return CameraState(
        sensors=SensorState(temperature=22.5, humidity=50.0, light=100),
        settings=SettingsState(volume=50, sleep_mode=False, night_vision=True),
        control=ControlState(),
        connection=ConnectionInfo(state=ConnectionState.CONNECTED),
    )


def _make_camera(uid: str, baby_uid: str, *, fail: bool) -> MagicMock:
    cam = MagicMock()
    cam.uid = uid
    cam.baby_uid = baby_uid
    cam.connected = True
    cam.state = _camera_state()
    cam.subscribe = MagicMock(return_value=lambda: None)
    cam.async_start = AsyncMock(
        side_effect=NanitConnectionError("camera unreachable") if fail else None
    )
    cam.async_stop = AsyncMock()
    return cam


def _make_sound_light(speaker_uid: str, **_kw: object) -> MagicMock:
    sl = MagicMock()
    sl.speaker_uid = speaker_uid
    sl.connected = True
    sl.connection_mode = "local"
    sl.state = SoundLightFullState(power_on=True, volume=0.5, brightness=0.5)
    sl.subscribe = MagicMock(return_value=lambda: None)
    sl.async_start = AsyncMock()
    sl.async_stop = AsyncMock()
    return sl


def _side_coordinator(args: tuple, *, data: object) -> MagicMock:
    baby = next(a for a in args if isinstance(a, Baby))
    return MagicMock(
        async_config_entry_first_refresh=AsyncMock(),
        async_refresh=AsyncMock(),
        data=data,
        baby=baby,
        last_update_success=True,
    )


@pytest.fixture
def camera_fails() -> list[bool]:
    return [False]


@pytest.fixture
def nanit_env(mock_nanit_client, camera_fails):
    mock_nanit_client.async_get_babies.return_value = [BABY]
    mock_nanit_client.camera.side_effect = lambda **kw: _make_camera(
        kw["uid"], kw["baby_uid"], fail=camera_fails[0]
    )
    with (
        patch(
            "custom_components.nanit.hub.NanitCloudCoordinator",
            side_effect=lambda *a, **_k: _side_coordinator(a, data=[]),
        ),
        patch(
            "custom_components.nanit.hub.NanitNetworkCoordinator",
            side_effect=lambda *a, **_k: _side_coordinator(a, data=None),
        ),
        patch(
            "custom_components.nanit.hub.NanitSoundLight",
            side_effect=lambda **kw: _make_sound_light(**kw),
        ),
    ):
        yield mock_nanit_client


def _entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, data=mock_entry_data_v2(), version=2, minor_version=2, unique_id=MOCK_EMAIL
    )
    entry.add_to_hass(hass)
    return entry


def _devices(hass: HomeAssistant, entry: MockConfigEntry):
    dev_reg = dr.async_get(hass)
    cam = async_get_device(dev_reg, (DOMAIN, "cam_4"), entry.entry_id)
    spk = async_get_device(dev_reg, (DOMAIN, "spk_4"), entry.entry_id)
    return cam, spk


def _speaker_entities(hass: HomeAssistant, entry: MockConfigEntry, device_id: str):
    return er.async_entries_for_device(er.async_get(hass), device_id)


def _log_text(caplog: pytest.LogCaptureFixture) -> str:
    """Return the captured log without asyncio's warnings.

    asyncio's slow callback warning names the running task, and with it this
    file, test_via_device_e2e.py, so a slow run would match "via_device".
    asyncio errors, such as a task exception that was never retrieved, stay.
    """
    fmt = logging.Formatter()
    return "\n".join(
        fmt.format(r) for r in caplog.records if r.name != "asyncio" or r.levelno >= logging.ERROR
    )


def _assert_clean_log(caplog: pytest.LogCaptureFixture) -> None:
    text = _log_text(caplog)
    assert DEPRECATION not in text, text
    assert "DeviceInfoError" not in text, text
    assert "via_device" not in text, text
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not errors, [r.getMessage() for r in errors]


def test_clean_log_ignores_asyncio_slow_callback_naming_this_file(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    logging.getLogger("asyncio").warning(
        "Executing <Task coro=<test_x() running at %s:1>> took 0.150 seconds", __file__
    )
    _assert_clean_log(caplog)

    logging.getLogger("homeassistant.helpers.device_registry").warning("bad via_device")
    with pytest.raises(AssertionError):
        _assert_clean_log(caplog)


def test_log_text_keeps_asyncio_errors(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    try:
        raise RuntimeError("DeviceInfoError: bad via_device")
    except RuntimeError:
        logging.getLogger("asyncio").exception("Task exception was never retrieved")

    assert "DeviceInfoError" in _log_text(caplog)
    with pytest.raises(AssertionError):
        _assert_clean_log(caplog)


async def test_camera_and_speaker_link_by_device_id(
    hass: HomeAssistant, nanit_env, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    entry = _entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    cam, spk = _devices(hass, entry)
    assert cam is not None and spk is not None
    assert spk.via_device_id == cam.id
    assert _speaker_entities(hass, entry, spk.id), "speaker device has no entities"
    assert _speaker_entities(hass, entry, cam.id), "camera device has no entities"
    _assert_clean_log(caplog)

    # (b) reload keeps the link
    caplog.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    cam2, spk2 = _devices(hass, entry)
    assert cam2.id == cam.id and spk2.id == spk.id
    assert spk2.via_device_id == cam.id
    _assert_clean_log(caplog)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_camera_failure_speaker_loads_unlinked(
    hass: HomeAssistant, nanit_env, camera_fails, caplog: pytest.LogCaptureFixture
) -> None:
    """(a) Camera fails to connect: hub clears via_camera_uid, speaker still loads."""
    camera_fails[0] = True
    caplog.set_level(logging.WARNING)
    entry = _entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    hub = entry.runtime_data.hub
    assert hub.camera_data == {}
    assert hub.speaker_data["spk_4"].coordinator.via_camera_uid is None

    cam, spk = _devices(hass, entry)
    assert cam is None
    assert spk is not None
    assert spk.via_device_id is None
    ents = _speaker_entities(hass, entry, spk.id)
    assert ents
    for ent in ents:
        state = hass.states.get(ent.entity_id)
        assert state is not None, ent.entity_id
    text = _log_text(caplog)
    assert DEPRECATION not in text
    assert "DeviceInfoError" not in text
    assert "via_device" not in text

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.skipif(not HAS_DEVICE_ID_LINKS, reason="the upgrade to device id links, HA 2026.8+")
@pytest.mark.parametrize("old_link", ["linked", "dangling_none"])
async def test_upgrade_from_via_device_identifier_form(
    hass: HomeAssistant, nanit_env, caplog: pytest.LogCaptureFixture, old_link: str
) -> None:
    """(c) Devices created by the old via_device=(DOMAIN, uid) code keep a correct link."""
    entry = _entry(hass)
    dev_reg = dr.async_get(hass)
    # What the pre-fix code left behind: a camera device and a speaker device
    # created from DeviceInfo carrying via_device=(DOMAIN, camera_uid).
    old_cam = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "cam_4")},
        name="Nursery",
        manufacturer="Nanit",
    )
    # The old via_device=(DOMAIN, "cam_4") is resolved by the registry into
    # via_device_id at write time, so storing the id directly yields the same
    # persisted state (the identifier form itself raises outside an
    # integration frame in tests).
    kwargs: dict = {}
    if old_link == "linked":
        kwargs["via_device_id"] = old_cam.id
    old_spk = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "spk_4")},
        name="Nursery Sound & Light",
        manufacturer="Nanit",
        model="Sound & Light Machine",
        **kwargs,
    )
    assert old_spk.via_device_id == (old_cam.id if old_link == "linked" else None)

    caplog.clear()
    caplog.set_level(logging.WARNING)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED

    cam, spk = _devices(hass, entry)
    assert cam.id == old_cam.id
    assert spk.id == old_spk.id
    assert spk.via_device_id == old_cam.id
    _assert_clean_log(caplog)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
