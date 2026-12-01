"""The camera's firmware and hardware versions on its device."""

from __future__ import annotations

import dataclasses
import sys
from collections.abc import Callable
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from aionanit.models import Baby, CameraEvent, CameraEventKind, CameraState, StatusState
from custom_components.nanit.const import DOMAIN
from custom_components.nanit.device_links import async_get_device

from .conftest import MOCK_EMAIL, mock_entry_data_v2
from .harness import MockConfigEntry

_ = sys.modules.setdefault("turbojpeg", MagicMock(TurboJPEG=MagicMock()))

BABY = Baby(uid="baby_v", name="Nursery", camera_uid="cam_v")


class _Camera:
    """What the test needs of the camera: its state and its subscriber."""

    def __init__(self) -> None:
        self.mock = MagicMock()
        self.mock.uid = BABY.camera_uid
        self.mock.baby_uid = BABY.uid
        self.mock.connected = True
        self.mock.state = CameraState()
        self.mock.subscribe = MagicMock(side_effect=self._subscribe)
        # The camera asks for its status as it starts, before the device exists.
        self.mock.async_start = AsyncMock(
            side_effect=lambda: self.push(
                CameraEventKind.STATUS_UPDATE, firmware_version="4.1.0", hardware_version="N301"
            )
        )
        self.mock.async_stop = AsyncMock()
        self.callbacks: list[Callable[[CameraEvent], None]] = []

    def _subscribe(self, callback: Callable[[CameraEvent], None]) -> Callable[[], None]:
        self.callbacks.append(callback)
        return lambda: None

    def push(self, kind: CameraEventKind, **status: str | None) -> None:
        self.mock.state = dataclasses.replace(self.mock.state, status=StatusState(**status))
        for callback in self.callbacks:
            callback(CameraEvent(kind=kind, state=self.mock.state))


@pytest.fixture
def camera(platform_client) -> _Camera:
    cam = _Camera()
    platform_client.async_get_babies.return_value = [BABY]
    platform_client.camera.side_effect = lambda **_kw: cam.mock
    return cam


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, data=mock_entry_data_v2(), version=2, minor_version=3, unique_id=MOCK_EMAIL
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _device(hass: HomeAssistant, entry: MockConfigEntry) -> dr.DeviceEntry:
    device = async_get_device(dr.async_get(hass), (DOMAIN, BABY.camera_uid), entry.entry_id)
    assert device is not None
    return device


async def test_versions_reported_at_start_reach_a_new_device(
    hass: HomeAssistant, camera: _Camera
) -> None:
    entry = await _setup(hass)

    device = _device(hass, entry)
    assert device.sw_version == "4.1.0"
    assert device.hw_version == "N301"
    assert device.identifiers == {(DOMAIN, BABY.camera_uid)}

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_firmware_update_reaches_the_device(hass: HomeAssistant, camera: _Camera) -> None:
    entry = await _setup(hass)

    camera.push(CameraEventKind.STATUS_UPDATE, firmware_version="4.2.0")
    await hass.async_block_till_done()

    device = _device(hass, entry)
    assert device.sw_version == "4.2.0"
    # The status left the hardware out, so the device keeps it.
    assert device.hw_version == "N301"

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_only_a_status_update_touches_the_device(
    hass: HomeAssistant, camera: _Camera
) -> None:
    entry = await _setup(hass)

    camera.push(CameraEventKind.SENSOR_UPDATE, firmware_version="9.9.9")
    await hass.async_block_till_done()

    assert _device(hass, entry).sw_version == "4.1.0"

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_a_repeated_status_writes_nothing(hass: HomeAssistant, camera: _Camera) -> None:
    entry = await _setup(hass)
    updates: list[object] = []
    hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, updates.append)

    # The health check asks for the status every few minutes: no registry write each time.
    for _ in range(2):
        camera.push(
            CameraEventKind.STATUS_UPDATE, firmware_version="4.1.0", hardware_version="N301"
        )
        await hass.async_block_till_done()

    assert updates == []

    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_an_unusable_version_is_not_written(hass: HomeAssistant, camera: _Camera) -> None:
    entry = await _setup(hass)

    camera.push(CameraEventKind.STATUS_UPDATE, firmware_version="4.3\x00", hardware_version=" ")
    await hass.async_block_till_done()

    device = _device(hass, entry)
    assert device.sw_version == "4.1.0"
    assert device.hw_version == "N301"

    assert await hass.config_entries.async_unload(entry.entry_id)
