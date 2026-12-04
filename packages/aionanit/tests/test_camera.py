"""Tests for aionanit.camera — NanitCamera."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from aionanit.auth import TokenManager
from aionanit.camera import (
    STREAM_LIMIT_STATUS,
    NanitCamera,
    _parse_control,
    _parse_control_from_proto,
    _parse_sensor_data,
    _parse_settings,
    _parse_settings_from_proto,
    _parse_status,
    _parse_status_from_proto,
)
from aionanit.exceptions import (
    NanitCameraUnavailable,
    NanitRequestTimeout,
    NanitTransportError,
)
from aionanit.models import (
    CameraEventKind,
    CameraState,
    ConnectionState,
    ControlState,
    NightLightState,
    SensorState,
    SettingsState,
    StatusState,
    TransportKind,
)
from aionanit.proto import (
    Control,
    ControlNightLight,
    ControlSensorDataTransfer,
    GetStatus,
    Message,
    MessageType,
    MountingMode,
    Request,
    RequestType,
    Response,
    SensorData,
    Settings,
    SettingsWifiBand,
    Status,
    StatusConnectionToServer,
    StreamIdentifier,
    Streaming,
    StreamingStatus,
)
from aionanit.proto import (
    SensorType as ProtoSensorType,
)
from aionanit.rest import NANIT_API_HEADERS, NanitRestClient
from aionanit.ws.protocol import decode_message

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_camera(
    *,
    prefer_local: bool = False,
    local_ip: str | None = None,
) -> tuple[NanitCamera, MagicMock, MagicMock]:
    """Create a NanitCamera with mocked dependencies.

    Returns (camera, mock_token_manager, mock_session).
    """
    session = MagicMock(spec=aiohttp.ClientSession)
    rest = MagicMock(spec=NanitRestClient)
    tm = MagicMock(spec=TokenManager)
    tm.async_get_access_token = AsyncMock(return_value="test_token")
    tm.expires_in = 3600.0

    cam = NanitCamera(
        uid="cam_uid_1",
        baby_uid="baby_uid_1",
        token_manager=tm,
        rest_client=rest,
        session=session,
        prefer_local=prefer_local,
        local_ip=local_ip,
    )
    return cam, tm, session


# ---------------------------------------------------------------------------
# Properties
# ---------------------------------------------------------------------------


class TestProperties:
    def test_uid(self) -> None:
        cam, *_ = _make_camera()
        assert cam.uid == "cam_uid_1"

    def test_baby_uid(self) -> None:
        cam, *_ = _make_camera()
        assert cam.baby_uid == "baby_uid_1"

    def test_state_is_default(self) -> None:
        cam, *_ = _make_camera()
        assert cam.state == CameraState()

    def test_connected_initially_false(self) -> None:
        cam, *_ = _make_camera()
        assert cam.connected is False


# ---------------------------------------------------------------------------
# Subscriptions
# ---------------------------------------------------------------------------


class TestSubscriptions:
    def test_subscribe_and_receive_event(self) -> None:
        cam, *_ = _make_camera()
        events: list[object] = []
        cam.subscribe(lambda e: events.append(e))

        # Trigger a state change via internal method
        cam._notify_subscribers(CameraEventKind.SENSOR_UPDATE)

        assert len(events) == 1
        assert events[0].kind == CameraEventKind.SENSOR_UPDATE

    def test_unsubscribe(self) -> None:
        cam, *_ = _make_camera()
        events: list[object] = []
        unsub = cam.subscribe(lambda e: events.append(e))

        cam._notify_subscribers(CameraEventKind.SENSOR_UPDATE)
        assert len(events) == 1

        unsub()
        cam._notify_subscribers(CameraEventKind.STATUS_UPDATE)
        assert len(events) == 1  # no new event after unsub

    def test_multiple_subscribers(self) -> None:
        cam, *_ = _make_camera()
        events1: list[object] = []
        events2: list[object] = []
        cam.subscribe(lambda e: events1.append(e))
        cam.subscribe(lambda e: events2.append(e))

        cam._notify_subscribers(CameraEventKind.CONTROL_UPDATE)

        assert len(events1) == 1
        assert len(events2) == 1

    def test_subscriber_error_does_not_break_others(self) -> None:
        cam, *_ = _make_camera()
        events: list[object] = []

        def _bad_callback(_: object) -> None:
            raise ValueError("boom")

        cam.subscribe(_bad_callback)
        cam.subscribe(lambda e: events.append(e))

        cam._notify_subscribers(CameraEventKind.SENSOR_UPDATE)
        assert len(events) == 1  # second subscriber still called


# ---------------------------------------------------------------------------
# Connection change handling
# ---------------------------------------------------------------------------


class TestConnectionChange:
    def test_connected_updates_state(self) -> None:
        cam, *_ = _make_camera()
        cam._on_connection_change(ConnectionState.CONNECTED, TransportKind.CLOUD, None)
        assert cam.state.connection.state == ConnectionState.CONNECTED
        assert cam.state.connection.transport == TransportKind.CLOUD
        assert cam.state.connection.last_seen is not None
        assert cam.state.connection.reconnect_attempts == 0

    def test_reconnecting_increments_attempts(self) -> None:
        cam, *_ = _make_camera()
        cam._on_connection_change(ConnectionState.RECONNECTING, TransportKind.CLOUD, "err")
        assert cam.state.connection.reconnect_attempts == 1

        cam._on_connection_change(ConnectionState.RECONNECTING, TransportKind.CLOUD, "err2")
        assert cam.state.connection.reconnect_attempts == 2

    async def test_connected_resets_attempts(self) -> None:
        cam, *_ = _make_camera()
        cam._on_connection_change(ConnectionState.RECONNECTING, TransportKind.CLOUD, "err")
        cam._on_connection_change(ConnectionState.CONNECTED, TransportKind.CLOUD, None)
        assert cam.state.connection.reconnect_attempts == 0
        # CONNECTED after RECONNECTING spawns the re-init task, whose failed
        # inline reconnect schedules a transport recovery loop — stop the
        # camera so no background tasks outlive the test.
        await cam.async_stop()

    async def test_disconnected_cancels_pending(self) -> None:
        cam, *_ = _make_camera()
        future = cam._pending.track(cam._pending.next_id())

        cam._on_connection_change(ConnectionState.DISCONNECTED, TransportKind.NONE, "lost")

        assert future.done()

    def test_fires_subscriber(self) -> None:
        cam, *_ = _make_camera()
        events: list[object] = []
        cam.subscribe(lambda e: events.append(e))

        cam._on_connection_change(ConnectionState.CONNECTED, TransportKind.CLOUD, None)
        assert len(events) == 1
        assert events[0].kind == CameraEventKind.CONNECTION_CHANGE


# ---------------------------------------------------------------------------
# State update
# ---------------------------------------------------------------------------


class TestStateUpdate:
    def test_updates_sensors(self) -> None:
        cam, *_ = _make_camera()
        new_sensors = SensorState(temperature=23.5, humidity=45.0)
        cam._update_state(sensors=new_sensors, kind=CameraEventKind.SENSOR_UPDATE)

        assert cam.state.sensors.temperature == 23.5
        assert cam.state.sensors.humidity == 45.0

    def test_partial_update_preserves_other_state(self) -> None:
        cam, *_ = _make_camera()
        cam._update_state(
            sensors=SensorState(temperature=22.0),
            kind=CameraEventKind.SENSOR_UPDATE,
        )
        cam._update_state(
            settings=SettingsState(volume=50),
            kind=CameraEventKind.SETTINGS_UPDATE,
        )
        # Sensors should still be there
        assert cam.state.sensors.temperature == 22.0
        assert cam.state.settings.volume == 50


# ---------------------------------------------------------------------------
# Proto parsing helpers
# ---------------------------------------------------------------------------


class TestParseSensorData:
    def test_parses_temperature(self) -> None:
        data = [SensorData(sensor_type=ProtoSensorType.TEMPERATURE, value_milli=23500)]
        result = _parse_sensor_data(data, SensorState())
        assert result.temperature == 23.5

    def test_parses_humidity(self) -> None:
        data = [SensorData(sensor_type=ProtoSensorType.HUMIDITY, value_milli=55000)]
        result = _parse_sensor_data(data, SensorState())
        assert result.humidity == 55.0

    def test_parses_light(self) -> None:
        data = [SensorData(sensor_type=ProtoSensorType.LIGHT, value=120)]
        result = _parse_sensor_data(data, SensorState())
        assert result.light == 120

    def test_parses_sound_alert(self) -> None:
        data = [SensorData(sensor_type=ProtoSensorType.SOUND, is_alert=True)]
        result = _parse_sensor_data(data, SensorState())
        assert result.sound_alert is True

    def test_parses_motion_alert(self) -> None:
        data = [SensorData(sensor_type=ProtoSensorType.MOTION, is_alert=True)]
        result = _parse_sensor_data(data, SensorState())
        assert result.motion_alert is True

    def test_parses_night(self) -> None:
        data = [SensorData(sensor_type=ProtoSensorType.NIGHT, value=1)]
        result = _parse_sensor_data(data, SensorState())
        assert result.night is True

    def test_merges_with_existing_state(self) -> None:
        existing = SensorState(temperature=22.0, humidity=40.0)
        # Only update temperature
        data = [SensorData(sensor_type=ProtoSensorType.TEMPERATURE, value_milli=25000)]
        result = _parse_sensor_data(data, existing)
        assert result.temperature == 25.0
        assert result.humidity == 40.0  # preserved

    def test_empty_data_returns_current(self) -> None:
        existing = SensorState(temperature=22.0)
        result = _parse_sensor_data([], existing)
        assert result.temperature == 22.0

    def test_temperature_fallback_to_value(self) -> None:
        data = [SensorData(sensor_type=ProtoSensorType.TEMPERATURE, value=24)]
        result = _parse_sensor_data(data, SensorState())
        assert result.temperature == 24.0

    @pytest.mark.parametrize(
        "reading",
        [{"value_milli": -1000000}, {"value": -1000}],
        ids=["value_milli", "value"],
    )
    def test_no_reading_sentinel_is_unknown(self, reading: dict[str, int]) -> None:
        """#208: a camera with nothing to report sends -1000 for both."""
        existing = SensorState(temperature=22.0, humidity=40.0)
        data = [
            SensorData(sensor_type=ProtoSensorType.TEMPERATURE, **reading),
            SensorData(sensor_type=ProtoSensorType.HUMIDITY, **reading),
        ]
        result = _parse_sensor_data(data, existing)
        assert result.temperature is None
        assert result.humidity is None

    @pytest.mark.parametrize(
        ("sensor_type", "value_milli", "expected"),
        [
            (ProtoSensorType.TEMPERATURE, -40000, -40.0),
            (ProtoSensorType.TEMPERATURE, 85000, 85.0),
            (ProtoSensorType.TEMPERATURE, -40001, None),
            (ProtoSensorType.TEMPERATURE, 85001, None),
            (ProtoSensorType.HUMIDITY, 100000, 100.0),
            (ProtoSensorType.HUMIDITY, 100001, None),
            (ProtoSensorType.HUMIDITY, -1, None),
        ],
    )
    def test_readings_outside_the_sensor_range_are_unknown(
        self, sensor_type: int, value_milli: int, expected: float | None
    ) -> None:
        data = [SensorData(sensor_type=sensor_type, value_milli=value_milli)]
        result = _parse_sensor_data(data, SensorState(temperature=22.0, humidity=40.0))
        value = (
            result.temperature if sensor_type == ProtoSensorType.TEMPERATURE else result.humidity
        )
        assert value == expected

    @pytest.mark.parametrize("sensor_type", [ProtoSensorType.TEMPERATURE, ProtoSensorType.HUMIDITY])
    @pytest.mark.parametrize("fields", [{}, {"value_milli": 0}], ids=["unset", "zero"])
    def test_an_entry_with_no_value_keeps_the_reading(
        self, sensor_type: int, fields: dict[str, int]
    ) -> None:
        existing = SensorState(temperature=22.0, humidity=40.0)
        result = _parse_sensor_data([SensorData(sensor_type=sensor_type, **fields)], existing)
        assert (result.temperature, result.humidity) == (22.0, 40.0)

    def test_a_valid_reading_after_no_reading_comes_back(self) -> None:
        data = [SensorData(sensor_type=ProtoSensorType.HUMIDITY, value_milli=-1000000)]
        unknown = _parse_sensor_data(data, SensorState(humidity=40.0))
        data = [SensorData(sensor_type=ProtoSensorType.HUMIDITY, value_milli=45500)]
        assert _parse_sensor_data(data, unknown).humidity == 45.5

    @pytest.mark.parametrize("raw_type", [ProtoSensorType.CRY, 9], ids=["cry", "unknown"])
    def test_an_entry_of_another_type_is_not_a_sound_alert(self, raw_type: int) -> None:
        """A CRY (or unknown) entry must not set sound_alert or hide the frame's readings."""
        alert = SensorData(sensor_type=ProtoSensorType.SOUND, is_alert=True).SerializeToString()
        entry = SensorData.FromString(alert.replace(b"\x08\x00", bytes([0x08, raw_type]), 1))
        temperature = SensorData(sensor_type=ProtoSensorType.TEMPERATURE, value_milli=21500)
        sound = SensorData(sensor_type=ProtoSensorType.SOUND, is_alert=False)

        result = _parse_sensor_data([sound, entry, temperature], SensorState())

        assert result.sound_alert is False
        assert result.temperature == 21.5


class TestParseStatus:
    def test_empty_response(self) -> None:
        resp = Response()
        result = _parse_status(resp)
        assert result == StatusState()

    def test_parses_connected_status(self) -> None:
        proto_status = Status(
            connection_to_server=StatusConnectionToServer.CONNECTED,
            current_version="1.2.3",
            hardware_version="hw4",
            mode=MountingMode.STAND,
        )
        result = _parse_status_from_proto(proto_status)
        assert result.connected_to_server is True
        assert result.firmware_version == "1.2.3"
        assert result.hardware_version == "hw4"
        assert result.mounting_mode == "stand"

    def test_unset_connection_to_server_is_none(self) -> None:
        """Proto2 default (0=DISCONNECTED) should not be treated as explicitly set."""
        proto_status = Status(current_version="1.2.3")
        result = _parse_status_from_proto(proto_status)
        assert result.connected_to_server is None
        assert result.firmware_version == "1.2.3"

    def test_explicit_disconnected_is_false(self) -> None:
        """Explicitly set DISCONNECTED should parse as False."""
        proto_status = Status(
            connection_to_server=StatusConnectionToServer.DISCONNECTED,
        )
        result = _parse_status_from_proto(proto_status)
        assert result.connected_to_server is False

    def test_non_status_type_returns_default(self) -> None:
        result = _parse_status_from_proto("not_a_status")
        assert result == StatusState()


class TestParseSettings:
    def test_empty_response(self) -> None:
        resp = Response()
        result = _parse_settings(resp)
        assert result == SettingsState()

    def test_parses_all_fields(self) -> None:
        proto_settings = Settings(
            night_vision=True,
            volume=75,
            sleep_mode=False,
            status_light_on=True,
            mic_mute_on=False,
            wifi_band=SettingsWifiBand.FR5_0GHZ,
            mounting_mode=MountingMode.TRAVEL,
            night_light_brightness=60,
        )
        result = _parse_settings_from_proto(proto_settings)
        assert result.night_vision is True
        assert result.volume == 75
        assert result.sleep_mode is False
        assert result.status_light_on is True
        assert result.mic_mute_on is False
        assert result.wifi_band == "5ghz"
        assert result.mounting_mode == "travel"
        assert result.night_light_brightness == 60

    def test_non_settings_type_returns_default(self) -> None:
        result = _parse_settings_from_proto("not_settings")
        assert result == SettingsState()

    def test_partial_fields_leave_unset_as_none(self) -> None:
        """Settings with only volume set should leave other fields as None."""
        proto_settings = Settings(volume=42)
        result = _parse_settings_from_proto(proto_settings)
        assert result.volume == 42
        assert result.night_vision is None
        assert result.sleep_mode is None
        assert result.status_light_on is None
        assert result.mic_mute_on is None
        assert result.wifi_band is None
        assert result.mounting_mode is None
        assert result.night_light_brightness is None

    def test_sleep_mode_false_when_explicitly_set(self) -> None:
        """sleep_mode=False should be False, not None (it was explicitly set)."""
        proto_settings = Settings(sleep_mode=False)
        result = _parse_settings_from_proto(proto_settings)
        assert result.sleep_mode is False

    def test_bool_field_not_set_is_none(self) -> None:
        """A Settings proto with no sleep_mode should yield None, not False."""
        proto_settings = Settings(volume=10)
        result = _parse_settings_from_proto(proto_settings)
        assert result.sleep_mode is None

    def test_parses_night_light_brightness(self) -> None:
        """night_light_brightness is parsed when explicitly set."""
        proto_settings = Settings(night_light_brightness=75)
        result = _parse_settings_from_proto(proto_settings)
        assert result.night_light_brightness == 75

    def test_night_light_brightness_not_set_is_none(self) -> None:
        """Settings with no night_light_brightness yields None."""
        proto_settings = Settings(volume=42)
        result = _parse_settings_from_proto(proto_settings)
        assert result.night_light_brightness is None

    def test_night_light_brightness_clamped_above_100(self) -> None:
        proto_settings = Settings(night_light_brightness=200)
        result = _parse_settings_from_proto(proto_settings)
        assert result.night_light_brightness == 100

    def test_night_light_brightness_clamped_below_0(self) -> None:
        proto_settings = Settings(night_light_brightness=-5)
        result = _parse_settings_from_proto(proto_settings)
        assert result.night_light_brightness == 0

    def test_volume_clamped_above_100(self) -> None:
        proto_settings = Settings(volume=200)
        result = _parse_settings_from_proto(proto_settings)
        assert result.volume == 100

    def test_volume_clamped_below_0(self) -> None:
        proto_settings = Settings(volume=-5)
        result = _parse_settings_from_proto(proto_settings)
        assert result.volume == 0


class TestParseControl:
    def test_empty_response(self) -> None:
        resp = Response()
        result = _parse_control(resp)
        assert result == ControlState()

    def test_parses_night_light_on(self) -> None:
        proto_control = Control(night_light=ControlNightLight.LIGHT_ON)
        result = _parse_control_from_proto(proto_control)
        assert result.night_light == NightLightState.ON

    def test_parses_night_light_off(self) -> None:
        proto_control = Control(night_light=ControlNightLight.LIGHT_OFF)
        result = _parse_control_from_proto(proto_control)
        assert result.night_light == NightLightState.OFF

    def test_parses_sensor_transfer_enabled(self) -> None:
        proto_control = Control(
            sensor_data_transfer=ControlSensorDataTransfer(
                sound=True,
                motion=True,
                temperature=False,
                humidity=False,
                light=False,
                night=False,
            )
        )
        result = _parse_control_from_proto(proto_control)
        assert result.sensor_data_transfer_enabled is True

    def test_non_control_type_returns_default(self) -> None:
        result = _parse_control_from_proto("not_control")
        assert result == ControlState()

    def test_partial_control_leaves_unset_as_none(self) -> None:
        """Control with only night_light_timeout should leave night_light as None."""
        proto_control = Control(night_light_timeout=30)
        result = _parse_control_from_proto(proto_control)
        assert result.night_light is None
        assert result.night_light_timeout == 30
        assert result.sensor_data_transfer_enabled is None

    def test_night_light_off_when_explicitly_set(self) -> None:
        """night_light=LIGHT_OFF (enum value 0) should parse as OFF, not None."""
        proto_control = Control(night_light=ControlNightLight.LIGHT_OFF)
        result = _parse_control_from_proto(proto_control)
        assert result.night_light == NightLightState.OFF

    def test_night_light_not_set_is_none(self) -> None:
        """Control with no night_light field should yield night_light=None."""
        proto_control = Control(night_light_timeout=60)
        result = _parse_control_from_proto(proto_control)
        assert result.night_light is None


# ---------------------------------------------------------------------------
# Push event handling
# ---------------------------------------------------------------------------


class TestHandlePushEvent:
    def test_put_sensor_data(self) -> None:
        cam, *_ = _make_camera()
        events: list[object] = []
        cam.subscribe(lambda e: events.append(e))

        request = Request(
            type=RequestType.PUT_SENSOR_DATA,
            sensor_data=[
                SensorData(
                    sensor_type=ProtoSensorType.TEMPERATURE,
                    value_milli=21500,
                ),
            ],
        )
        cam._handle_push_event(request)

        assert cam.state.sensors.temperature == 21.5
        assert len(events) == 1
        assert events[0].kind == CameraEventKind.SENSOR_UPDATE

    def test_put_status(self) -> None:
        cam, *_ = _make_camera()
        events: list[object] = []
        cam.subscribe(lambda e: events.append(e))

        request = Request(
            type=RequestType.PUT_STATUS,
            status=Status(
                connection_to_server=StatusConnectionToServer.CONNECTED,
                current_version="2.0.0",
            ),
        )
        cam._handle_push_event(request)

        assert cam.state.status.connected_to_server is True
        assert cam.state.status.firmware_version == "2.0.0"
        assert events[0].kind == CameraEventKind.STATUS_UPDATE

    def test_put_settings(self) -> None:
        cam, *_ = _make_camera()
        events: list[object] = []
        cam.subscribe(lambda e: events.append(e))

        request = Request(
            type=RequestType.PUT_SETTINGS,
            settings=Settings(volume=42),
        )
        cam._handle_push_event(request)

        assert cam.state.settings.volume == 42
        assert events[0].kind == CameraEventKind.SETTINGS_UPDATE

    def test_put_control(self) -> None:
        cam, *_ = _make_camera()
        events: list[object] = []
        cam.subscribe(lambda e: events.append(e))

        request = Request(
            type=RequestType.PUT_CONTROL,
            control=Control(night_light=ControlNightLight.LIGHT_ON),
        )
        cam._handle_push_event(request)

        assert cam.state.control.night_light == NightLightState.ON
        assert events[0].kind == CameraEventKind.CONTROL_UPDATE

    def test_ignores_non_proto_request(self) -> None:
        cam, *_ = _make_camera()
        events: list[object] = []
        cam.subscribe(lambda e: events.append(e))

        cam._handle_push_event("not_a_request")
        assert len(events) == 0

    def test_unhandled_request_type(self) -> None:
        cam, *_ = _make_camera()
        events: list[object] = []
        cam.subscribe(lambda e: events.append(e))

        request = Request(type=RequestType.GET_STATUS)
        cam._handle_push_event(request)
        assert len(events) == 0  # GET types are not push events

    def test_unhandled_type_is_logged_by_name(self, caplog: pytest.LogCaptureFixture) -> None:
        cam, *_ = _make_camera()
        raw = Request(id=1, type=RequestType.PUT_CSR).SerializeToString()

        with caplog.at_level("DEBUG", logger="aionanit.camera"):
            cam._handle_push_event(Request.FromString(raw))

        assert "Unhandled push request type: PUT_CSR" in caplog.text

    def test_type_missing_from_proto_is_logged_as_unknown(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A type nanit.proto lacks reads as PUT_STREAMING; the log names its number."""
        cam, *_ = _make_camera()
        events: list[object] = []
        cam.subscribe(lambda e: events.append(e))
        raw = Request(id=1, type=RequestType.PUT_CSR).SerializeToString()
        request = Request.FromString(raw.replace(b"\x10\x39", b"\x10\x63"))  # type 99

        with caplog.at_level("DEBUG", logger="aionanit.camera"):
            cam._handle_push_event(request)

        assert "of a type not in nanit.proto: 99" in caplog.text
        assert "PUT_STREAMING" not in caplog.text
        assert events == []

    def test_put_settings_with_brightness(self) -> None:
        cam, *_ = _make_camera()
        events: list[object] = []
        cam.subscribe(lambda e: events.append(e))

        request = Request(
            type=RequestType.PUT_SETTINGS,
            settings=Settings(night_light_brightness=80),
        )
        cam._handle_push_event(request)

        assert cam.state.settings.night_light_brightness == 80
        assert events[0].kind == CameraEventKind.SETTINGS_UPDATE

    def test_put_settings_preserves_fields_not_in_push(self) -> None:
        """PUT_SETTINGS push with only some fields must not wipe existing values."""
        cam, *_ = _make_camera()

        # First push sets volume.
        cam._handle_push_event(
            Request(
                type=RequestType.PUT_SETTINGS,
                settings=Settings(volume=42),
            )
        )
        assert cam.state.settings.volume == 42

        # Second push only sets night_vision — volume must survive.
        cam._handle_push_event(
            Request(
                type=RequestType.PUT_SETTINGS,
                settings=Settings(night_vision=True),
            )
        )
        assert cam.state.settings.night_vision is True
        assert cam.state.settings.volume == 42


# ---------------------------------------------------------------------------
# WebSocket message dispatch
# ---------------------------------------------------------------------------


class TestOnWsMessage:
    async def test_dispatches_response(self) -> None:
        cam, *_ = _make_camera()
        req_id = cam._pending.next_id()
        future = cam._pending.track(req_id)

        # Build a RESPONSE message
        resp = Response(request_id=req_id, request_type=RequestType.GET_STATUS, status_code=200)
        msg = Message(type=MessageType.RESPONSE, response=resp)
        data = msg.SerializeToString()

        cam._on_ws_message(data)

        assert future.done()
        result = future.result()
        assert result.request_id == req_id

    def test_dispatches_push_request(self) -> None:
        cam, *_ = _make_camera()
        events: list[object] = []
        cam.subscribe(lambda e: events.append(e))

        req = Request(
            id=1,
            type=RequestType.PUT_SETTINGS,
            settings=Settings(volume=80),
        )
        msg = Message(type=MessageType.REQUEST, request=req)
        data = msg.SerializeToString()

        cam._on_ws_message(data)

        assert cam.state.settings.volume == 80
        assert len(events) == 1

    def test_keepalive_no_error(self) -> None:
        cam, *_ = _make_camera()
        # KEEPALIVE is type=0 (proto2 default), serializes to b'\x08\x00'
        msg = Message(type=MessageType.KEEPALIVE)
        data = msg.SerializeToString()

        # Should not raise or trigger any state changes
        cam._on_ws_message(data)
        assert cam.state == CameraState()


# ---------------------------------------------------------------------------
# Send request + timeout
# ---------------------------------------------------------------------------


class TestSendRequest:
    async def test_sends_and_awaits_response(self) -> None:
        cam, *_ = _make_camera()

        # Mock transport to capture send calls
        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0
        cam._transport.async_send = AsyncMock()

        # Simulate response arriving after send
        resp = Response(status_code=200)

        async def _fake_send(data: bytes) -> None:
            # Resolve the pending request immediately
            req_id = 1  # first request id
            cam._pending.resolve(req_id, resp)

        cam._transport.async_send = AsyncMock(side_effect=_fake_send)

        result = await cam._send_request(RequestType.GET_STATUS, get_status=GetStatus(all=True))
        assert result.status_code == 200

    async def test_timeout_retries_then_raises(self) -> None:
        """Both attempts time out → NanitRequestTimeout raised."""
        cam, *_ = _make_camera()

        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0
        cam._transport.async_send = AsyncMock()
        cam._async_reconnect = AsyncMock()

        with pytest.raises(NanitRequestTimeout):
            await cam._send_request(
                RequestType.GET_STATUS,
                timeout=0.01,
                get_status=GetStatus(all=True),
            )

        # Reconnect was called once (after first timeout, before retry).
        cam._async_reconnect.assert_awaited_once()


# ---------------------------------------------------------------------------
# Set settings / set control — response guard (Fix B)
# ---------------------------------------------------------------------------


class TestSetSettings:
    async def test_updates_state_when_response_has_settings(self) -> None:
        """If PUT_SETTINGS response echoes back settings, state is updated."""
        cam, *_ = _make_camera()
        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0

        resp = Response(
            status_code=200,
            settings=Settings(volume=55),
        )

        async def _fake_send(data: bytes) -> None:
            cam._pending.resolve(1, resp)

        cam._transport.async_send = AsyncMock(side_effect=_fake_send)

        result = await cam.async_set_settings(volume=55)
        assert result.volume == 55
        assert cam.state.settings.volume == 55  # state updated

    async def test_optimistic_merge_when_response_lacks_settings(self) -> None:
        """If PUT_SETTINGS response has no settings sub-message, apply optimistic merge."""
        cam, *_ = _make_camera()
        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0

        # Pre-set existing state
        cam._update_state(
            settings=SettingsState(volume=42, night_vision=True),
            kind=CameraEventKind.SETTINGS_UPDATE,
        )

        # Response with no settings field
        resp = Response(status_code=200)

        async def _fake_send(data: bytes) -> None:
            cam._pending.resolve(1, resp)

        cam._transport.async_send = AsyncMock(side_effect=_fake_send)

        result = await cam.async_set_settings(volume=80)
        assert result.volume == 80  # optimistically updated
        assert result.night_vision is True  # preserved from existing state
        assert cam.state.settings.volume == 80  # state updated
        assert cam.state.settings.night_vision is True  # untouched fields preserved

    async def test_optimistic_merge_sleep_mode(self) -> None:
        """Optimistic merge correctly updates sleep_mode."""
        cam, *_ = _make_camera()
        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0

        cam._update_state(
            settings=SettingsState(sleep_mode=False, volume=50),
            kind=CameraEventKind.SETTINGS_UPDATE,
        )

        resp = Response(status_code=200)

        async def _fake_send(data: bytes) -> None:
            cam._pending.resolve(1, resp)

        cam._transport.async_send = AsyncMock(side_effect=_fake_send)

        result = await cam.async_set_settings(sleep_mode=True)
        assert result.sleep_mode is True
        assert result.volume == 50  # preserved
        assert cam.state.settings.sleep_mode is True

    async def test_optimistic_notifies_subscribers(self) -> None:
        """Optimistic merge fires a SETTINGS_UPDATE event even without response echo."""
        cam, *_ = _make_camera()
        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0

        events: list[object] = []
        cam.subscribe(lambda e: events.append(e))

        resp = Response(status_code=200)

        async def _fake_send(data: bytes) -> None:
            cam._pending.resolve(1, resp)

        cam._transport.async_send = AsyncMock(side_effect=_fake_send)

        await cam.async_set_settings(volume=70)
        assert len(events) == 1
        assert events[0].kind == CameraEventKind.SETTINGS_UPDATE

    async def test_optimistic_merge_night_light_brightness(self) -> None:
        """Optimistic merge correctly updates night_light_brightness."""
        cam, *_ = _make_camera()
        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0

        cam._update_state(
            settings=SettingsState(volume=50, night_light_brightness=30),
            kind=CameraEventKind.SETTINGS_UPDATE,
        )

        resp = Response(status_code=200)

        async def _fake_send(data: bytes) -> None:
            cam._pending.resolve(1, resp)

        cam._transport.async_send = AsyncMock(side_effect=_fake_send)

        result = await cam.async_set_settings(night_light_brightness=75)
        assert result.night_light_brightness == 75
        assert result.volume == 50  # preserved
        assert cam.state.settings.night_light_brightness == 75

    async def test_set_settings_clamps_out_of_range_values(self) -> None:
        """Out-of-range percentages are clamped on the wire AND in the
        optimistic merge, so published state can never disagree with what
        was actually sent."""
        cam, *_ = _make_camera()
        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0

        resp = Response(status_code=200)
        sent_frames: list[bytes] = []

        async def _fake_send(data: bytes) -> None:
            sent_frames.append(data)
            cam._pending.resolve(1, resp)

        cam._transport.async_send = AsyncMock(side_effect=_fake_send)

        result = await cam.async_set_settings(volume=250, night_light_brightness=-10)

        assert result.volume == 100
        assert result.night_light_brightness == 0
        msg = decode_message(sent_frames[0])
        sent = msg.request.settings
        assert sent.volume == 100
        assert sent.night_light_brightness == 0


class TestSetControl:
    async def test_updates_state_when_response_has_control(self) -> None:
        """If PUT_CONTROL response echoes back control, state is updated."""
        cam, *_ = _make_camera()
        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0

        resp = Response(
            status_code=200,
            control=Control(night_light=ControlNightLight.LIGHT_ON),
        )

        async def _fake_send(data: bytes) -> None:
            cam._pending.resolve(1, resp)

        cam._transport.async_send = AsyncMock(side_effect=_fake_send)

        result = await cam.async_set_control(night_light=NightLightState.ON)
        assert result.night_light == NightLightState.ON
        assert cam.state.control.night_light == NightLightState.ON  # state updated

    async def test_optimistic_merge_when_response_lacks_control(self) -> None:
        """If PUT_CONTROL response has no control sub-message, apply optimistic merge."""
        cam, *_ = _make_camera()
        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0

        # Pre-set existing state
        cam._update_state(
            control=ControlState(night_light=NightLightState.ON, night_light_timeout=30),
            kind=CameraEventKind.CONTROL_UPDATE,
        )

        # Response with no control field
        resp = Response(status_code=200)

        async def _fake_send(data: bytes) -> None:
            cam._pending.resolve(1, resp)

        cam._transport.async_send = AsyncMock(side_effect=_fake_send)

        result = await cam.async_set_control(night_light=NightLightState.OFF)
        assert result.night_light == NightLightState.OFF  # optimistically updated
        assert result.night_light_timeout == 30  # preserved from existing state
        assert cam.state.control.night_light == NightLightState.OFF

    async def test_optimistic_notifies_subscribers(self) -> None:
        """Optimistic merge fires a CONTROL_UPDATE event even without response echo."""
        cam, *_ = _make_camera()
        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0

        events: list[object] = []
        cam.subscribe(lambda e: events.append(e))

        resp = Response(status_code=200)

        async def _fake_send(data: bytes) -> None:
            cam._pending.resolve(1, resp)

        cam._transport.async_send = AsyncMock(side_effect=_fake_send)

        await cam.async_set_control(night_light=NightLightState.ON)
        assert len(events) == 1
        assert events[0].kind == CameraEventKind.CONTROL_UPDATE


# ---------------------------------------------------------------------------
# Streaming
# ---------------------------------------------------------------------------


class TestStreaming:
    async def test_get_rtmps_url(self) -> None:
        cam, tm, _ = _make_camera()
        tm.async_get_access_token = AsyncMock(return_value="fresh_token")

        url = await cam.async_get_stream_rtmps_url()
        assert url == "rtmps://media-secured.nanit.com/nanit/baby_uid_1.fresh_token"
        tm.async_get_access_token.assert_awaited_once_with(min_ttl=3300.0)

    async def test_start_streaming_reuses_provided_rtmps_url(self) -> None:
        cam, tm, _ = _make_camera()
        tm.async_get_access_token = AsyncMock(return_value="token_a")
        cam._send_request = AsyncMock()

        await cam.async_start_streaming(rtmps_url="rtmps://media/custom.token")

        tm.async_get_access_token.assert_not_awaited()
        sent_streaming = cam._send_request.await_args.kwargs["streaming"]
        assert sent_streaming.rtmp_url == "rtmps://media/custom.token"


# ---------------------------------------------------------------------------
# Snapshot
# ---------------------------------------------------------------------------


def _mock_snapshot_response(session: MagicMock, **attrs: object) -> AsyncMock:
    """Wire session.get to yield a response from an async context manager."""
    resp = AsyncMock()
    for name, value in attrs.items():
        setattr(resp, name, value)
    resp_cm = MagicMock()
    resp_cm.__aenter__ = AsyncMock(return_value=resp)
    resp_cm.__aexit__ = AsyncMock(return_value=False)
    session.get = MagicMock(return_value=resp_cm)
    return resp


class TestSnapshot:
    async def test_snapshot_success(self) -> None:
        cam, tm, session = _make_camera()
        tm.async_get_access_token = AsyncMock(return_value="snap_token")

        _mock_snapshot_response(
            session,
            status=200,
            read=AsyncMock(return_value=b"\xff\xd8\xff\xe0fake_jpeg"),
        )

        result = await cam.async_get_snapshot()
        assert result == b"\xff\xd8\xff\xe0fake_jpeg"

        session.get.assert_called_once_with(
            "https://api.nanit.com/babies/baby_uid_1/snapshot",
            headers={**NANIT_API_HEADERS, "Authorization": "snap_token"},
            timeout=aiohttp.ClientTimeout(total=15),
        )

    async def test_snapshot_sends_api_version_and_mobile_user_agent(self) -> None:
        """Nanit answers 404 to api.nanit.com calls that omit these headers."""
        cam, tm, session = _make_camera()
        tm.async_get_access_token = AsyncMock(return_value="snap_token")

        _mock_snapshot_response(
            session,
            status=200,
            read=AsyncMock(return_value=b"\xff\xd8\xff\xe0fake_jpeg"),
        )

        await cam.async_get_snapshot()

        headers = session.get.call_args.kwargs["headers"]
        assert headers["nanit-api-version"] == "1"
        assert headers["User-Agent"].startswith("Nanit/")

    async def test_snapshot_releases_the_connection_on_error_status(self) -> None:
        """A non-200 must leave the context manager so the connection returns to the pool."""
        cam, tm, session = _make_camera()
        tm.async_get_access_token = AsyncMock(return_value="snap_token")

        _mock_snapshot_response(session, status=404)

        result = await cam.async_get_snapshot()
        assert result is None
        session.get.return_value.__aexit__.assert_awaited_once()

    async def test_snapshot_returns_none_on_404(self) -> None:
        cam, tm, session = _make_camera()
        tm.async_get_access_token = AsyncMock(return_value="snap_token")

        _mock_snapshot_response(session, status=404)

        result = await cam.async_get_snapshot()
        assert result is None

    async def test_snapshot_returns_none_on_non_image_payload(self) -> None:
        """A 200 carrying an error page must not be published as an image."""
        cam, tm, session = _make_camera()
        tm.async_get_access_token = AsyncMock(return_value="snap_token")

        _mock_snapshot_response(
            session,
            status=200,
            headers={"Content-Type": "text/html"},
            read=AsyncMock(return_value=b"<html>maintenance page</html>"),
        )

        result = await cam.async_get_snapshot()
        assert result is None

    async def test_snapshot_accepts_png(self) -> None:
        cam, tm, session = _make_camera()
        tm.async_get_access_token = AsyncMock(return_value="snap_token")

        png = b"\x89PNG\r\n\x1a\nfake_png"
        _mock_snapshot_response(session, status=200, read=AsyncMock(return_value=png))

        result = await cam.async_get_snapshot()
        assert result == png

    async def test_snapshot_accepts_webp(self) -> None:
        """WebP magic is RIFF....WEBP with a size between, not a prefix."""
        cam, tm, session = _make_camera()
        tm.async_get_access_token = AsyncMock(return_value="snap_token")

        webp = b"RIFF\x24\x00\x00\x00WEBPVP8 fake"
        _mock_snapshot_response(session, status=200, read=AsyncMock(return_value=webp))

        result = await cam.async_get_snapshot()
        assert result == webp

    async def test_snapshot_returns_none_on_exception(self) -> None:
        cam, tm, session = _make_camera()
        tm.async_get_access_token = AsyncMock(side_effect=aiohttp.ClientError("network error"))

        result = await cam.async_get_snapshot()
        assert result is None


# ---------------------------------------------------------------------------
# Lifecycle — async_stop
# ---------------------------------------------------------------------------


class TestAsyncStop:
    async def test_stop_cancels_probe_and_pending(self) -> None:
        cam, *_ = _make_camera()
        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0
        cam._transport.async_close = AsyncMock()

        req_id = cam._pending.next_id()
        future = cam._pending.track(req_id)

        await cam.async_stop()

        assert cam._stopped is True
        assert future.done()
        assert isinstance(future.exception(), NanitCameraUnavailable)
        cam._transport.async_close.assert_awaited_once()

    async def test_send_request_fails_fast_after_stop(self) -> None:
        """Late callers on a stopped camera must not wait or reconnect."""
        cam, *_ = _make_camera()
        cam._transport = MagicMock()
        cam._transport.connected = False
        cam._transport.async_close = AsyncMock()
        cam._async_reconnect = AsyncMock()

        await cam.async_stop()

        with pytest.raises(NanitCameraUnavailable, match="stopped"):
            await cam._send_request(
                RequestType.GET_STATUS,
                get_status=GetStatus(all=True),
            )

        cam._async_reconnect.assert_not_awaited()

    async def test_perform_reconnect_is_noop_after_stop(self) -> None:
        """A leaked timer firing after shutdown must not resurrect the transport.

        Without this guard, a keepalive that outlives a config-entry reload
        reconnects the stopped camera's WebSocket — with nothing left to ever
        tear it down — and redirects the camera's RTMPS push to a stale URL.
        """
        cam, *_ = _make_camera()
        cam._transport = MagicMock()
        cam._transport.connected = False
        cam._transport.async_close = AsyncMock()
        cam._transport.async_connect_cloud = AsyncMock()
        cam._transport.async_connect_local = AsyncMock()

        await cam.async_stop()
        await cam._perform_reconnect()

        cam._transport.async_connect_cloud.assert_not_awaited()
        cam._transport.async_connect_local.assert_not_awaited()


# ---------------------------------------------------------------------------
# Cloud headers for reconnect
# ---------------------------------------------------------------------------


class TestAsyncGetCloudHeaders:
    async def test_cloud_headers_contain_bearer_token(self) -> None:
        """_async_get_cloud_headers returns Bearer token for cloud transport."""
        cam, tm, _ = _make_camera()
        tm.async_get_access_token = AsyncMock(return_value="new_cloud_token")
        # Set transport kind to CLOUD
        cam._transport._transport_kind = TransportKind.CLOUD

        headers = await cam._async_get_cloud_headers()
        assert headers == {"Authorization": "Bearer new_cloud_token"}
        tm.async_get_access_token.assert_awaited_once()

    async def test_local_headers_contain_token_prefix(self) -> None:
        """_async_get_cloud_headers returns 'token X' for local transport."""
        cam, tm, _ = _make_camera()
        tm.async_get_access_token = AsyncMock(return_value="new_local_token")
        # Set transport kind to LOCAL
        cam._transport._transport_kind = TransportKind.LOCAL

        headers = await cam._async_get_cloud_headers()
        assert headers == {"Authorization": "token new_local_token"}


# ---------------------------------------------------------------------------
# Post-reconnect re-initialization
# ---------------------------------------------------------------------------


class TestOnReconnected:
    async def test_reconnecting_fails_pending_requests_immediately(self) -> None:
        """Requests on a discarded socket must not wait for their full timeout."""
        cam, *_ = _make_camera()
        future = cam._pending.track(42)

        cam._on_connection_change(ConnectionState.RECONNECTING, TransportKind.CLOUD, None)

        with pytest.raises(NanitTransportError, match="reconnecting"):
            await future

    async def test_connected_after_reconnect_triggers_reinit(self) -> None:
        """CONNECTED after reconnect_attempts > 0 schedules _async_on_reconnected."""
        cam, *_ = _make_camera()
        cam._async_on_reconnected = AsyncMock()

        # Simulate RECONNECTING first (sets reconnect_attempts to 1)
        cam._on_connection_change(ConnectionState.RECONNECTING, TransportKind.CLOUD, None)
        assert cam.state.connection.reconnect_attempts == 1

        # Now simulate CONNECTED — should schedule reinit
        cam._on_connection_change(ConnectionState.CONNECTED, TransportKind.CLOUD, None)

        # Give the scheduled task a moment to run
        await asyncio.sleep(0.05)
        cam._async_on_reconnected.assert_awaited_once()

    async def test_initial_connect_does_not_trigger_reinit(self) -> None:
        """First CONNECTED (reconnect_attempts == 0) does NOT schedule reinit."""
        cam, *_ = _make_camera()
        cam._async_on_reconnected = AsyncMock()

        # First connection — reconnect_attempts is 0
        cam._on_connection_change(ConnectionState.CONNECTED, TransportKind.CLOUD, None)

        await asyncio.sleep(0.05)
        cam._async_on_reconnected.assert_not_awaited()

    async def test_async_on_reconnected_calls_init_and_push(self) -> None:
        """_async_on_reconnected re-requests state and re-enables sensor push."""
        cam, *_ = _make_camera()
        cam._async_request_initial_state = AsyncMock()
        cam._async_enable_sensor_push = AsyncMock()

        await cam._async_on_reconnected()

        cam._async_request_initial_state.assert_awaited_once()
        cam._async_enable_sensor_push.assert_awaited_once()


# ---------------------------------------------------------------------------
# Timeout triggers force reconnect
# ---------------------------------------------------------------------------


class TestTimeoutForceReconnect:
    async def test_timeout_forces_reconnect_even_when_connection_looks_fresh(self) -> None:
        """A timed-out request must not reuse the same superficially fresh socket."""
        cam, *_ = _make_camera()

        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 1.0
        cam._transport.async_send = AsyncMock()
        cam._async_reconnect = AsyncMock()

        with pytest.raises(NanitRequestTimeout):
            await cam._send_request(
                RequestType.GET_STATUS,
                timeout=0.01,
                get_status=GetStatus(all=True),
            )

        cam._async_reconnect.assert_awaited_once_with(force=True)

    async def test_best_effort_timeout_does_not_reconnect(self) -> None:
        """reconnect_on_failure=False must never tear down the control session.

        Keepalive PUT_STREAMING uses this: a forced reconnect stops the
        camera's RTMPS push — the exact failure the keepalive exists to
        prevent — so a late ACK must surface as a timeout, not trigger
        reconnect-and-retry.
        """
        cam, *_ = _make_camera()

        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 1.0
        cam._transport.async_send = AsyncMock()
        cam._async_reconnect = AsyncMock()

        with pytest.raises(NanitRequestTimeout):
            await cam._send_request(
                RequestType.PUT_STREAMING,
                timeout=0.01,
                reconnect_on_failure=False,
                streaming=Streaming(
                    id=StreamIdentifier.MOBILE,
                    status=StreamingStatus.STARTED,
                    rtmp_url="rtmps://media-secured.nanit.com/nanit/baby.token",
                ),
            )

        cam._async_reconnect.assert_not_awaited()
        cam._transport.async_send.assert_awaited_once()

    async def test_start_streaming_returns_the_camera_status(self) -> None:
        """A declined start returns the status instead of raising."""
        cam, *_ = _make_camera()
        url = "rtmps://media-secured.nanit.com/nanit/baby.token"
        for code in (200, STREAM_LIMIT_STATUS):
            cam._send_request = AsyncMock(
                return_value=Response(
                    request_id=1,
                    request_type=RequestType.PUT_STREAMING,
                    status_code=code,
                    status_message="Forbidden: Number of Mobile App connections above limit",
                )
            )
            assert await cam.async_start_streaming(rtmps_url=url) == code

    async def test_start_streaming_without_a_status_returns_none(self) -> None:
        cam, *_ = _make_camera()
        cam._send_request = AsyncMock(return_value=None)
        url = "rtmps://media-secured.nanit.com/nanit/baby.token"
        assert await cam.async_start_streaming(rtmps_url=url) is None

    async def test_start_streaming_passes_reconnect_flag_through(self) -> None:
        """async_start_streaming forwards reconnect_on_failure to _send_request."""
        cam, *_ = _make_camera()
        cam._send_request = AsyncMock()

        await cam.async_start_streaming(
            rtmps_url="rtmps://media-secured.nanit.com/nanit/baby.token",
            reconnect_on_failure=False,
        )
        assert cam._send_request.await_args.kwargs["reconnect_on_failure"] is False

        await cam.async_start_streaming(
            rtmps_url="rtmps://media-secured.nanit.com/nanit/baby.token",
        )
        assert cam._send_request.await_args.kwargs["reconnect_on_failure"] is True

    async def test_stop_streaming_names_the_push_it_stops(self) -> None:
        """The camera keeps pushing after a STOPPED with no URL."""
        cam, *_ = _make_camera()
        cam._send_request = AsyncMock(
            return_value=Response(
                request_id=1, request_type=RequestType.PUT_STREAMING, status_code=200
            )
        )
        url = "rtmps://media-secured.nanit.com/nanit/baby.token"

        assert await cam.async_stop_streaming(rtmps_url=url, reconnect_on_failure=False) == 200

        kwargs = cam._send_request.await_args.kwargs
        assert kwargs["streaming"] == Streaming(
            id=StreamIdentifier.MOBILE, status=StreamingStatus.STOPPED, rtmp_url=url
        )
        assert kwargs["reconnect_on_failure"] is False

    async def test_stop_streaming_without_a_status_returns_none(self) -> None:
        cam, *_ = _make_camera()
        cam._send_request = AsyncMock(return_value=None)
        assert await cam.async_stop_streaming() is None
        assert cam._send_request.await_args.kwargs["reconnect_on_failure"] is True

    async def test_stop_streaming_defaults_to_the_accepted_push(self) -> None:
        """An unnamed STOPPED names the last push the camera accepted."""
        cam, *_ = _make_camera()
        url = "rtmps://media-secured.nanit.com/nanit/baby.token"

        def answer(code: int) -> Response:
            return Response(request_id=1, request_type=RequestType.PUT_STREAMING, status_code=code)

        cam._send_request = AsyncMock(return_value=answer(200))
        await cam.async_start_streaming(rtmps_url=url)
        cam._send_request = AsyncMock(return_value=answer(STREAM_LIMIT_STATUS))
        await cam.async_start_streaming(rtmps_url="rtmps://elsewhere/declined")

        cam._send_request = AsyncMock(return_value=answer(200))
        assert await cam.async_stop_streaming() == 200
        assert cam._send_request.await_args.kwargs["streaming"].rtmp_url == url

        # Stopped, so there is nothing left to name.
        await cam.async_stop_streaming()
        assert cam._send_request.await_args.kwargs["streaming"].rtmp_url == ""

    async def test_stop_streaming_keeps_the_push_it_did_not_stop(self) -> None:
        cam, *_ = _make_camera()
        url = "rtmps://media-secured.nanit.com/nanit/baby.token"
        cam._stream_url = url
        for code, named in ((500, url), (200, "rtmps://elsewhere/other")):
            cam._send_request = AsyncMock(
                return_value=Response(
                    request_id=1, request_type=RequestType.PUT_STREAMING, status_code=code
                )
            )
            await cam.async_stop_streaming(rtmps_url=named)
            assert cam._stream_url == url

    async def test_start_with_no_status_is_remembered_for_the_stop(self) -> None:
        cam, *_ = _make_camera()
        url = "rtmps://media-secured.nanit.com/nanit/baby.token"
        cam._send_request = AsyncMock(return_value=None)
        await cam.async_start_streaming(rtmps_url=url)
        assert cam._stream_url == url

    async def test_timeout_calls_reconnect_before_retry(self) -> None:
        """Request timeout triggers _async_reconnect, then retries."""
        cam, *_ = _make_camera()

        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0
        cam._transport.async_send = AsyncMock()
        cam._async_reconnect = AsyncMock()

        with pytest.raises(NanitRequestTimeout):
            await cam._send_request(
                RequestType.GET_STATUS,
                timeout=0.01,
                get_status=GetStatus(all=True),
            )

        # Reconnect called once (after first timeout, before retry).
        cam._async_reconnect.assert_awaited_once()


# ---------------------------------------------------------------------------
# Stale connection detection
# ---------------------------------------------------------------------------


class TestStaleConnectionDetection:
    async def test_stale_connection_triggers_reconnect_before_send(self) -> None:
        """If connection idle > threshold, reconnect before sending."""
        cam, *_ = _make_camera()

        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 400.0  # > 300s threshold
        cam._transport.async_send = AsyncMock()
        cam._async_reconnect = AsyncMock()

        resp = Response(status_code=200)

        async def _fake_send(data: bytes) -> None:
            cam._pending.resolve(1, resp)

        cam._transport.async_send = AsyncMock(side_effect=_fake_send)

        result = await cam._send_request(
            RequestType.GET_STATUS,
            get_status=GetStatus(all=True),
        )

        assert result.status_code == 200
        cam._async_reconnect.assert_awaited_once()


# ---------------------------------------------------------------------------
# Retry after timeout
# ---------------------------------------------------------------------------


class TestRetryAfterTimeout:
    async def test_retry_succeeds_after_first_timeout(self) -> None:
        """First attempt times out, reconnect, second attempt succeeds."""
        cam, *_ = _make_camera()

        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0
        cam._async_reconnect = AsyncMock()

        resp = Response(status_code=200)
        call_count = 0

        async def _fake_send(data: bytes) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 2:
                cam._pending.resolve(2, resp)

        cam._transport.async_send = AsyncMock(side_effect=_fake_send)

        result = await cam._send_request(
            RequestType.GET_STATUS,
            timeout=0.05,
            get_status=GetStatus(all=True),
        )

        assert result.status_code == 200
        cam._async_reconnect.assert_awaited_once()
        assert call_count == 2


# ---------------------------------------------------------------------------
# Retry after transport error
# ---------------------------------------------------------------------------


class TestRetryAfterTransportError:
    async def test_retry_succeeds_after_transport_error(self) -> None:
        """First send raises NanitTransportError, reconnect, second succeeds."""
        cam, *_ = _make_camera()

        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0
        cam._async_reconnect = AsyncMock()

        resp = Response(status_code=200)
        call_count = 0

        async def _fake_send(data: bytes) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise NanitTransportError("send failed")
            cam._pending.resolve(2, resp)

        cam._transport.async_send = AsyncMock(side_effect=_fake_send)

        result = await cam._send_request(
            RequestType.GET_STATUS,
            get_status=GetStatus(all=True),
        )

        assert result.status_code == 200
        cam._async_reconnect.assert_awaited_once()


# ---------------------------------------------------------------------------
# Not-connected triggers reconnect
# ---------------------------------------------------------------------------


class TestNotConnectedReconnect:
    async def test_not_connected_triggers_reconnect(self) -> None:
        """If transport is not connected, reconnect before sending."""
        cam, *_ = _make_camera()

        cam._transport = MagicMock()
        cam._transport.connected = False
        cam._transport.idle_seconds = 0.0
        cam._async_reconnect = AsyncMock()

        resp = Response(status_code=200)

        async def _fake_send(data: bytes) -> None:
            cam._pending.resolve(1, resp)

        cam._transport.async_send = AsyncMock(side_effect=_fake_send)

        # After reconnect, transport becomes connected
        def _set_connected() -> None:
            cam._transport.connected = True

        cam._async_reconnect = AsyncMock(side_effect=_set_connected)

        result = await cam._send_request(
            RequestType.GET_STATUS,
            get_status=GetStatus(all=True),
        )

        assert result.status_code == 200
        cam._async_reconnect.assert_awaited_once()


# ---------------------------------------------------------------------------
# Health check lifecycle
# ---------------------------------------------------------------------------


def _emit_connect(cam: NanitCamera) -> AsyncMock:
    """Mock connect that emits the transitions WsTransport._async_connect does.

    The real transport closes the old socket, then reports CONNECTING, then
    CONNECTED, so the mock has to as well.
    """

    async def connect(*_a: object, **_k: object) -> None:
        cam._on_connection_change(ConnectionState.CONNECTING, TransportKind.CLOUD, None)
        cam._on_connection_change(ConnectionState.CONNECTED, TransportKind.CLOUD, None)

    return AsyncMock(side_effect=connect)


def _stop_loops(cam: NanitCamera) -> None:
    cam._cancel_sensor_poll()
    cam._cancel_playback_poll()
    cam._cancel_token_refresh()


class TestInlineReconnectFailsPending:
    async def test_perform_reconnect_fails_pending_requests(self) -> None:
        """A request on the replaced socket fails fast instead of timing out."""
        cam, *_ = _make_camera()
        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0
        cam._transport.transport_kind = TransportKind.CLOUD
        cam._transport.async_connect_cloud = _emit_connect(cam)
        cam._async_enable_sensor_push = AsyncMock()
        future = cam._pending.track(cam._pending.next_id())

        try:
            await cam._perform_reconnect(force=True)
        finally:
            _stop_loops(cam)

        cam._transport.async_connect_cloud.assert_awaited_once()
        assert future.done()
        with pytest.raises(NanitTransportError):
            future.result()

    async def test_skipped_reconnect_leaves_pending_requests_alone(self) -> None:
        """The freshness guard returns before anything is failed."""
        cam, *_ = _make_camera()
        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0
        cam._transport.async_connect_cloud = AsyncMock()
        future = cam._pending.track(cam._pending.next_id())

        await cam._perform_reconnect(force=False)

        cam._transport.async_connect_cloud.assert_not_awaited()
        assert not future.done()

    async def test_request_sent_during_token_fetch_is_failed(self) -> None:
        """A request tracked while the reconnect awaits its token is failed too.

        The old socket is still open during the token fetch, so a concurrent
        caller can send on it. The transport reports CONNECTING only after it
        has closed that socket, which is where pending requests get failed.
        """
        cam, tm, _ = _make_camera()
        gate = asyncio.Event()
        late: list[asyncio.Future[Response]] = []

        async def slow_token(*_a: object, **_k: object) -> str:
            late.append(cam._pending.track(cam._pending.next_id()))
            await gate.wait()
            return "tok"

        tm.async_get_access_token = AsyncMock(side_effect=slow_token)
        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0
        cam._transport.transport_kind = TransportKind.CLOUD
        cam._transport.async_connect_cloud = _emit_connect(cam)
        cam._async_enable_sensor_push = AsyncMock()

        task = asyncio.create_task(cam._perform_reconnect(force=True))
        await asyncio.sleep(0)
        gate.set()
        try:
            await task
        finally:
            _stop_loops(cam)

        assert late and late[0].done()
        with pytest.raises(NanitTransportError):
            late[0].result()


class TestHealthCheckLifecycle:
    async def test_health_check_cancelled_on_stop(self) -> None:
        """async_stop cancels the health check task."""
        cam, *_ = _make_camera()
        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0
        cam._transport.async_close = AsyncMock()

        # Create a fake health check task
        fake_task = MagicMock()
        fake_task.done.return_value = False
        fake_task.cancel = MagicMock()
        cam._health_check_task = fake_task

        await cam.async_stop()

        fake_task.cancel.assert_called_once()
        assert cam._health_check_task is None


# ---------------------------------------------------------------------------
# Sensor poll lifecycle
# ---------------------------------------------------------------------------


class TestSensorPollLifecycle:
    async def test_sensor_poll_cancelled_on_stop(self) -> None:
        """async_stop cancels the sensor poll task."""
        cam, *_ = _make_camera()
        cam._transport = MagicMock()
        cam._transport.connected = True
        cam._transport.idle_seconds = 0.0
        cam._transport.async_close = AsyncMock()

        # Create a fake sensor poll task
        fake_task = MagicMock()
        fake_task.done.return_value = False
        fake_task.cancel = MagicMock()
        cam._sensor_poll_task = fake_task

        await cam.async_stop()

        fake_task.cancel.assert_called_once()
        assert cam._sensor_poll_task is None

    def test_sensor_poll_default_interval(self) -> None:
        """Default sensor poll interval is 120 seconds."""
        cam, *_ = _make_camera()
        assert cam._sensor_poll_interval == 120.0

    def test_sensor_poll_custom_interval(self) -> None:
        """Custom sensor_poll_interval is stored correctly."""
        session = MagicMock(spec=aiohttp.ClientSession)
        rest = MagicMock(spec=NanitRestClient)
        tm = MagicMock(spec=TokenManager)
        tm.async_get_access_token = AsyncMock(return_value="test_token")

        cam = NanitCamera(
            uid="cam_uid_1",
            baby_uid="baby_uid_1",
            token_manager=tm,
            rest_client=rest,
            session=session,
            sensor_poll_interval=300.0,
        )
        assert cam._sensor_poll_interval == 300.0

    async def test_start_sensor_poll_creates_task(self) -> None:
        """_start_sensor_poll creates a running asyncio task."""
        cam, *_ = _make_camera()
        assert cam._sensor_poll_task is None

        cam._start_sensor_poll()

        assert cam._sensor_poll_task is not None
        assert not cam._sensor_poll_task.done()

        # Cleanup
        cam._sensor_poll_task.cancel()
        try:
            await cam._sensor_poll_task
        except asyncio.CancelledError:
            pass

    async def test_cancel_sensor_poll_noop_when_none(self) -> None:
        """_cancel_sensor_poll is safe to call when no task exists."""
        cam, *_ = _make_camera()
        cam._sensor_poll_task = None
        cam._cancel_sensor_poll()  # Should not raise
        assert cam._sensor_poll_task is None

    async def test_sensor_poll_loop_calls_get_sensor_data(self) -> None:
        """The poll loop calls async_get_sensor_data after sleeping."""
        cam, *_ = _make_camera()
        cam._sensor_poll_interval = 0.01  # Very short for test speed
        cam._transport = MagicMock()
        cam._transport.connected = True
        cam.async_get_sensor_data = AsyncMock()

        cam._start_sensor_poll()

        # Let the loop run at least one cycle
        await asyncio.sleep(0.05)

        assert cam.async_get_sensor_data.await_count >= 1

        # Cleanup
        cam._cancel_sensor_poll()

    async def test_sensor_poll_loop_survives_timeout_error(self) -> None:
        """The poll loop continues after NanitRequestTimeout."""
        cam, *_ = _make_camera()
        cam._sensor_poll_interval = 0.01
        cam._transport = MagicMock()
        cam._transport.connected = True

        call_count = 0

        async def _fail_then_succeed(**_: object) -> SensorState:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise NanitRequestTimeout("timeout")
            return SensorState()

        cam.async_get_sensor_data = AsyncMock(side_effect=_fail_then_succeed)

        cam._start_sensor_poll()
        await asyncio.sleep(0.05)

        # Should have retried after the first failure
        assert call_count >= 2
        cam._cancel_sensor_poll()


# ---------------------------------------------------------------------------
# WsTransport constructed with get_headers
# ---------------------------------------------------------------------------


class TestTransportGetHeaders:
    def test_transport_has_get_headers_callback(self) -> None:
        """NanitCamera passes a get_headers callback to WsTransport."""
        cam, *_ = _make_camera()
        assert cam._transport._get_headers is not None
        assert callable(cam._transport._get_headers)

    async def test_transport_get_headers_returns_fresh_token(self) -> None:
        """The get_headers callback on transport produces correct headers."""
        cam, tm, _ = _make_camera()
        tm.async_get_access_token = AsyncMock(return_value="fresh_abc")
        cam._transport._transport_kind = TransportKind.CLOUD

        headers = await cam._transport._get_headers()
        assert headers == {"Authorization": "Bearer fresh_abc"}
