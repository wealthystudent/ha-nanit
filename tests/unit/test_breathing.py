"""Tests for the read-only breathing entities (Nanit Breathing Wear)."""

from __future__ import annotations

import sys
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .harness import MockConfigEntry, async_fire_time_changed

_ = sys.modules.setdefault("turbojpeg", MagicMock(TurboJPEG=MagicMock()))

from aionanit.auth import TokenManager
from aionanit.camera import NanitCamera
from aionanit.models import (
    Baby,
    BreathingState,
    CameraEvent,
    CameraEventKind,
    CameraState,
    ConnectionInfo,
    ConnectionState,
)
from aionanit.proto import Message, MessageType, Request, RequestType, StingStatus
from aionanit.rest import NanitRestClient
from custom_components.nanit.binary_sensor import NanitBreathingAlertSensor
from custom_components.nanit.const import BREATHING_STALE_SECONDS
from custom_components.nanit.coordinator import NanitPushCoordinator
from custom_components.nanit.diagnostics import async_get_config_entry_diagnostics
from custom_components.nanit.sensor import BREATHING_SENSORS, NanitBreathingSensor

from .conftest import MOCK_BABY_1


def _breathing(**kwargs: Any) -> BreathingState:
    values: dict[str, Any] = {
        "session_state": "running",
        "breathing": "normal",
        "breaths_per_minute": 43,
        "alert_level": "green",
        "received_at": dt_util.utcnow(),
    }
    values.update(kwargs)
    return BreathingState(**values)


def _state(breathing: BreathingState) -> CameraState:
    return CameraState(
        connection=ConnectionInfo(state=ConnectionState.CONNECTED), breathing=breathing
    )


def _push_coordinator(
    state: CameraState | None, *, connected: bool = True, current: bool = True
) -> MagicMock:
    coordinator = MagicMock()
    coordinator.data = state
    coordinator.breathing_current = current
    coordinator.camera = MagicMock(uid="cam_1", baby_uid="baby_1")
    coordinator.baby = Baby(uid="baby_1", name="Nursery", camera_uid="cam_1")
    coordinator.last_update_success = True
    coordinator.connected = connected
    return coordinator


def _sensor(key: str, coordinator: MagicMock) -> NanitBreathingSensor:
    description = next(d for d in BREATHING_SENSORS if d.key == key)
    return NanitBreathingSensor(coordinator, description)


def _entities(coordinator: Any) -> list[Any]:
    return [
        _sensor("breathing_rate", coordinator),
        _sensor("breathing", coordinator),
        NanitBreathingAlertSensor(coordinator),
    ]


def test_running_session_values() -> None:
    coordinator = _push_coordinator(_state(_breathing()))
    rate, reading, alert = _entities(coordinator)

    assert [e.available for e in (rate, reading, alert)] == [True, True, True]
    assert rate.native_value == 43
    assert reading.native_value == "normal"
    assert alert.is_on is False


def test_descriptions() -> None:
    coordinator = _push_coordinator(_state(_breathing()))
    rate, reading, alert = _entities(coordinator)

    assert rate.unique_id == "cam_1_breathing_rate"
    assert rate.native_unit_of_measurement == "breaths/min"
    assert rate.state_class is None  # no long-term statistics of a baby's breathing
    assert reading.unique_id == "cam_1_breathing"
    assert reading.device_class == SensorDeviceClass.ENUM
    assert "no_breathing" in (reading.options or [])
    assert alert.unique_id == "cam_1_breathing_alert"
    # Not SAFETY, which would show "Safe" when off.
    assert alert.device_class is None
    # Off until enabled: without Breathing Wear they would never be available.
    assert not any(e.entity_registry_enabled_default for e in (rate, reading, alert))


@pytest.mark.parametrize(
    ("level", "expected"), [("red", True), ("yellow", False), ("green", False), (None, None)]
)
def test_alert_is_on_only_for_red(level: str | None, expected: bool | None) -> None:
    alert = NanitBreathingAlertSensor(_push_coordinator(_state(_breathing(alert_level=level))))

    assert alert.is_on is expected


def test_no_breathing_rate_reads_unknown() -> None:
    rate = _sensor("breathing_rate", _push_coordinator(_state(_breathing(breaths_per_minute=None))))

    assert rate.available is True
    assert rate.native_value is None


@pytest.mark.parametrize(
    "session_state", ["off", "initing", "paused", "completed", "aborted", "stale", None]
)
def test_unavailable_unless_running(session_state: str | None) -> None:
    coordinator = _push_coordinator(_state(_breathing(session_state=session_state)))

    assert not any(e.available for e in _entities(coordinator))


def test_unavailable_once_the_status_is_not_current() -> None:
    coordinator = _push_coordinator(_state(_breathing()), current=False)

    assert not any(e.available for e in _entities(coordinator))


def test_unavailable_without_any_status() -> None:
    coordinator = _push_coordinator(_state(BreathingState()))

    assert not any(e.available for e in _entities(coordinator))


def test_unavailable_when_the_camera_is_disconnected() -> None:
    coordinator = _push_coordinator(_state(_breathing()), connected=False)

    assert not any(e.available for e in _entities(coordinator))


def test_no_data() -> None:
    coordinator = _push_coordinator(None)
    rate, reading, alert = _entities(coordinator)

    assert not any(e.available for e in (rate, reading, alert))
    assert rate.native_value is None
    assert alert.is_on is None


def _coordinator(hass: HomeAssistant) -> NanitPushCoordinator:
    entry = MockConfigEntry(domain="nanit", data={}, version=2, unique_id="test@example.com")
    entry.add_to_hass(hass)
    camera = MagicMock(uid="cam_1", baby_uid="baby_1")
    camera.connected = True
    camera.subscribe = MagicMock(return_value=lambda: None)
    camera.async_stop = AsyncMock()
    return NanitPushCoordinator(hass, entry, camera, MOCK_BABY_1)


async def test_entities_go_unavailable_when_pushes_stop(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    coordinator = _coordinator(hass)
    entities = _entities(coordinator)
    updates: list[None] = []
    coordinator.async_add_listener(lambda: updates.append(None))

    coordinator._on_camera_event(
        CameraEvent(kind=CameraEventKind.BREATHING_UPDATE, state=_state(_breathing()))
    )
    assert all(e.available for e in entities)
    updates.clear()

    freezer.tick(timedelta(seconds=BREATHING_STALE_SECONDS - 1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert updates == []
    assert all(e.available for e in entities)

    freezer.tick(timedelta(seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(updates) == 1
    assert not any(e.available for e in entities)


async def test_each_push_restarts_the_wait(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass)
    event = CameraEvent(kind=CameraEventKind.BREATHING_UPDATE, state=_state(_breathing()))
    first, second = MagicMock(), MagicMock()

    with patch(
        "custom_components.nanit.coordinator.async_call_later", side_effect=[first, second]
    ) as call_later:
        coordinator._on_camera_event(event)
        coordinator._on_camera_event(event)

    assert [c.args[1] for c in call_later.call_args_list] == [BREATHING_STALE_SECONDS] * 2
    first.assert_called_once()
    second.assert_not_called()


async def test_other_events_leave_the_wait_alone(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass)

    with patch("custom_components.nanit.coordinator.async_call_later") as call_later:
        coordinator._on_camera_event(
            CameraEvent(kind=CameraEventKind.SENSOR_UPDATE, state=_state(BreathingState()))
        )

    call_later.assert_not_called()


async def test_shutdown_cancels_the_wait(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass)
    cancel = MagicMock()

    with patch("custom_components.nanit.coordinator.async_call_later", return_value=cancel):
        coordinator._on_camera_event(
            CameraEvent(kind=CameraEventKind.BREATHING_UPDATE, state=_state(_breathing()))
        )
    assert coordinator.breathing_current
    await coordinator.async_shutdown()

    cancel.assert_called_once()
    assert not coordinator.breathing_current


async def test_a_wall_clock_step_back_still_ends_the_reading(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A wall clock that steps back (NTP, a Pi without a clock) can't keep a reading showing."""
    coordinator = _coordinator(hass)
    entities = _entities(coordinator)
    pushed_at = dt_util.utcnow()
    coordinator._on_camera_event(
        CameraEvent(kind=CameraEventKind.BREATHING_UPDATE, state=_state(_breathing()))
    )
    assert all(e.available for e in entities)

    # The wait runs out on the loop's clock...
    freezer.tick(timedelta(seconds=BREATHING_STALE_SECONDS))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    # ...while the wall clock went back an hour, so the last status looks new by it.
    freezer.move_to(pushed_at - timedelta(hours=1) + timedelta(seconds=BREATHING_STALE_SECONDS))

    assert not any(e.available for e in entities)


async def test_diagnostics_redact_the_breathing_reading() -> None:
    reading = _breathing(breathing="low_bpm", breaths_per_minute=17, alert_level="red")
    push = MagicMock(
        last_update_success=True, last_exception=None, connected=True, data=_state(reading)
    )
    cam_data = MagicMock(
        baby=MOCK_BABY_1,
        push_coordinator=push,
        cloud_coordinator=None,
        care_log_coordinator=None,
        stream_still=MagicMock(last_taken=None),
    )
    entry = MagicMock(
        data={},
        options={},
        runtime_data=MagicMock(cameras={"cam_1": cam_data}, speakers={}),
    )

    result = await async_get_config_entry_diagnostics(MagicMock(), entry)

    data = result["cameras"]["camera_0"]["push_coordinator"]["data"]
    assert data["breathing"] == "**REDACTED**"
    # The rest of the camera state stays useful.
    assert data["connection"]["state"] == ConnectionState.CONNECTED
    text = str(result)
    for value in ("low_bpm", "breaths_per_minute", "alert_level"):
        assert value not in text


# A PUT_STING_STATUS payload captured from a Nanit Pro with Breathing Wear on,
# the same as in packages/aionanit/tests/test_sting.py (from AlexAbraham1/ha-nanit's
# tests, MIT, with its ids replaced). The app showed 43 breaths per minute.
_CAPTURED_FRAME = (
    b"\x08\x02\x10\x01\x18\x01 \x00*\x06\x08\xf3\x04\x10\xad\x032\x06\x08\xf3\x04"
    b"\x10\xad\x03@\xb0\xdb\xc2\xd2\x06J\x19CAMUID0000TEST_1783672150P+X\x00b\n"
    b"SESSION001h\x86\x04p\xd6\xda\xc2\xd2\x06\x88\x01\x00\x95\x01\xf8\xc1#@\x9d"
    b"\x01\x90\x1e{@"
)


async def test_captured_frame_reaches_the_entities(hass: HomeAssistant) -> None:
    """The real frame, through NanitCamera and the push coordinator, into the three states."""
    token_manager = MagicMock(spec=TokenManager)
    token_manager.async_get_access_token = AsyncMock(return_value="test_token")
    camera = NanitCamera(
        uid="cam_1",
        baby_uid="baby_1",
        token_manager=token_manager,
        rest_client=MagicMock(spec=NanitRestClient),
        session=MagicMock(spec=aiohttp.ClientSession),
    )
    camera._transport = MagicMock(connected=True, async_close=AsyncMock())
    entry = MockConfigEntry(domain="nanit", data={}, version=2, unique_id="test@example.com")
    entry.add_to_hass(hass)
    coordinator = NanitPushCoordinator(hass, entry, camera, MOCK_BABY_1)
    coordinator._unsubscribe = camera.subscribe(coordinator._on_camera_event)
    entities = _entities(coordinator)
    request = Request(
        id=7,
        type=RequestType.PUT_STING_STATUS,
        sting_status=StingStatus.FromString(_CAPTURED_FRAME),
    )

    camera._on_ws_message(Message(type=MessageType.REQUEST, request=request).SerializeToString())

    rate, reading, alert = entities
    assert all(e.available for e in entities)
    assert rate.native_value == 43
    assert reading.native_value == "normal"
    assert alert.is_on is False
    await coordinator.async_shutdown()
