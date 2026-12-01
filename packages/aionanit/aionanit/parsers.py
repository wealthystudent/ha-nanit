from __future__ import annotations

from datetime import datetime

from .models import (
    BreathingState,
    ControlState,
    NightLightState,
    PlaybackState,
    SensorState,
    SettingsState,
    StatusState,
)
from .proto import (
    ControlNightLight,
    MountingMode,
    Response,
    SensorData,
    SettingsWifiBand,
    StatusConnectionToServer,
    StingStatusBreathing,
    StingStatusMode,
    StingStatusState,
)

_WIFI_BAND_MAP: dict[int, str] = {
    SettingsWifiBand.ANY: "any",
    SettingsWifiBand.FR2_4GHZ: "2.4ghz",
    SettingsWifiBand.FR5_0GHZ: "5ghz",
}

# A camera whose temperature and humidity sensor has nothing to report sends
# -1000 for both (#208), where the Nanit app shows dashes. A reading far
# outside anything a nursery camera can see is treated as no reading rather
# than a value. -40..85 C is a common sensor rating, not this camera's spec.
_TEMPERATURE_RANGE = (-40.0, 85.0)
_HUMIDITY_RANGE = (0.0, 100.0)
# Well above any baby's breathing rate: a value past it is a bad frame, not a reading.
_BREATHS_PER_MINUTE_MAX = 150


def _sensor_reading(sd: SensorData) -> float | None:
    """Return the reading carried by ``sd``, or None if it carries none.

    A field holding 0 counts as none, as it always has here.
    """
    if sd.value_milli:
        return sd.value_milli / 1000.0
    if sd.value:
        return float(sd.value)
    return None


def _in_range(value: float, bounds: tuple[float, float]) -> float | None:
    low, high = bounds
    return value if low <= value <= high else None


_MOUNTING_MODE_MAP: dict[int, str] = {
    MountingMode.STAND: "stand",
    MountingMode.TRAVEL: "travel",
    MountingMode.SWITCH: "switch",
}


_STING_STATE_MAP: dict[int, str] = {
    StingStatusState.OFF: "off",
    StingStatusState.INITING: "initing",
    StingStatusState.RUNNING: "running",
    StingStatusState.PAUSED: "paused",
    StingStatusState.RESUMING: "resuming",
    StingStatusState.INIT_FAILED: "init_failed",
    StingStatusState.COMPLETED: "completed",
    StingStatusState.ABORTED: "aborted",
    StingStatusState.STALE: "stale",
    StingStatusState.COMPLETED_AFTER_INIT_FAILED: "completed_after_init_failed",
    StingStatusState.COMPLETED_AFTER_BABY_NOT_IN_BED: "completed_after_baby_not_in_bed",
}

_STING_BREATHING_MAP: dict[int, str] = {
    StingStatusBreathing.LACK_TEXTURE: "lack_texture",
    StingStatusBreathing.NORMAL: "normal",
    StingStatusBreathing.WIGGLING: "wiggling",
    StingStatusBreathing.NO_PATTERN: "no_pattern",
    StingStatusBreathing.NO_BREATHING: "no_breathing",
    StingStatusBreathing.LOW_BPM: "low_bpm",
    StingStatusBreathing.HIGH_BPM: "high_bpm",
    StingStatusBreathing.INIT: "init",
    StingStatusBreathing.PATTERN_FOUND: "pattern_found",
    StingStatusBreathing.BABY_NOT_IN_BED: "baby_not_in_bed",
}

_STING_MODE_MAP: dict[int, str] = {
    StingStatusMode.GREEN: "green",
    StingStatusMode.YELLOW: "yellow",
    StingStatusMode.RED: "red",
}


def _parse_sensor_data(
    sensor_data_list: list[SensorData],
    current: SensorState,
) -> SensorState:
    from .proto import SensorType as ProtoSensorType

    temperature = current.temperature
    humidity = current.humidity
    light = current.light
    sound_alert = current.sound_alert
    motion_alert = current.motion_alert
    night = current.night

    for sd in sensor_data_list:
        # A type this library doesn't know reads as unset, and the default
        # (SOUND) would take its value.
        if not sd.HasField("sensor_type"):
            continue
        if sd.sensor_type == ProtoSensorType.TEMPERATURE:
            reading = _sensor_reading(sd)
            if reading is not None:
                temperature = _in_range(reading, _TEMPERATURE_RANGE)
        elif sd.sensor_type == ProtoSensorType.HUMIDITY:
            reading = _sensor_reading(sd)
            if reading is not None:
                humidity = _in_range(reading, _HUMIDITY_RANGE)
        elif sd.sensor_type == ProtoSensorType.LIGHT:
            light = sd.value
        elif sd.sensor_type == ProtoSensorType.SOUND:
            sound_alert = sd.is_alert
        elif sd.sensor_type == ProtoSensorType.MOTION:
            motion_alert = sd.is_alert
        elif sd.sensor_type == ProtoSensorType.NIGHT:
            night = bool(sd.value)

    return SensorState(
        temperature=temperature,
        humidity=humidity,
        light=light,
        sound_alert=sound_alert,
        motion_alert=motion_alert,
        night=night,
    )


def _parse_status(resp: Response) -> StatusState:
    if resp.HasField("status"):
        return _parse_status_from_proto(resp.status)
    return StatusState()


def _parse_status_from_proto(status: object) -> StatusState:
    from .proto import Status as ProtoStatus

    if not isinstance(status, ProtoStatus):
        return StatusState()

    connected: bool | None = None
    if status.HasField("connection_to_server"):
        connected = status.connection_to_server == StatusConnectionToServer.CONNECTED

    return StatusState(
        connected_to_server=connected,
        firmware_version=status.current_version or None,
        hardware_version=status.hardware_version or None,
        mounting_mode=_MOUNTING_MODE_MAP.get(status.mode),
    )


def _parse_settings(resp: Response) -> SettingsState:
    if resp.HasField("settings"):
        return _parse_settings_from_proto(resp.settings)
    return SettingsState()


def _parse_settings_from_proto(settings: object) -> SettingsState:
    from .proto import Settings as ProtoSettings

    if not isinstance(settings, ProtoSettings):
        return SettingsState()

    return SettingsState(
        night_vision=settings.night_vision if settings.HasField("night_vision") else None,
        volume=max(0, min(100, settings.volume)) if settings.HasField("volume") else None,
        sleep_mode=settings.sleep_mode if settings.HasField("sleep_mode") else None,
        status_light_on=settings.status_light_on if settings.HasField("status_light_on") else None,
        mic_mute_on=settings.mic_mute_on if settings.HasField("mic_mute_on") else None,
        wifi_band=_WIFI_BAND_MAP.get(settings.wifi_band)
        if settings.HasField("wifi_band")
        else None,
        mounting_mode=_MOUNTING_MODE_MAP.get(settings.mounting_mode)
        if settings.HasField("mounting_mode")
        else None,
        night_light_brightness=max(0, min(100, settings.night_light_brightness))
        if settings.HasField("night_light_brightness")
        else None,
    )


def _parse_control(resp: Response) -> ControlState:
    if resp.HasField("control"):
        return _parse_control_from_proto(resp.control)
    return ControlState()


def _parse_control_from_proto(control: object) -> ControlState:
    from .proto import Control as ProtoControl

    if not isinstance(control, ProtoControl):
        return ControlState()

    night_light: NightLightState | None = None
    if control.HasField("night_light"):
        if control.night_light == ControlNightLight.LIGHT_ON:
            night_light = NightLightState.ON
        else:
            night_light = NightLightState.OFF

    sensor_transfer_enabled: bool | None = None
    if control.HasField("sensor_data_transfer"):
        sdt = control.sensor_data_transfer
        sensor_transfer_enabled = any(
            [sdt.sound, sdt.motion, sdt.temperature, sdt.humidity, sdt.light, sdt.night]
        )

    return ControlState(
        night_light=night_light,
        night_light_timeout=control.night_light_timeout
        if control.HasField("night_light_timeout")
        else None,
        sensor_data_transfer_enabled=sensor_transfer_enabled,
    )


def _parse_playback(resp: Response) -> PlaybackState:
    """Parse a GET_PLAYBACK response into PlaybackState."""
    if resp.HasField("playback"):
        return _parse_playback_from_proto(resp.playback)
    return PlaybackState()


def _parse_playback_from_proto(playback: object) -> PlaybackState:
    """Parse a protobuf Playback message into PlaybackState."""
    from .proto import Playback as ProtoPlayback

    if not isinstance(playback, ProtoPlayback):
        return PlaybackState()

    playing = playback.status == ProtoPlayback.STARTED

    current_track: str | None = None
    if playback.HasField("current"):
        current_track = playback.current.filename or None

    return PlaybackState(playing=playing, current_track=current_track)


def _parse_soundtracks(resp: Response) -> tuple[str, ...]:
    """Parse a GET_SOUNDTRACKS response into a tuple of track filenames."""
    tracks: list[str] = []
    for st in resp.soundtracks:
        if st.filename:
            tracks.append(st.filename)
    return tuple(tracks)


def _parse_sting_status(sting: object, received_at: datetime) -> BreathingState:
    """Parse a StingStatus (push or GET_STING_STATUS answer) into BreathingState.

    A breaths per minute of 0 or less, or above _BREATHS_PER_MINUTE_MAX, is
    None: the camera has no usable reading.
    """
    from .proto import StingStatus as ProtoStingStatus

    if not isinstance(sting, ProtoStingStatus):
        return BreathingState()

    bpm = sting.breaths_per_minute if sting.HasField("breaths_per_minute") else 0

    return BreathingState(
        session_state=_STING_STATE_MAP.get(sting.state) if sting.HasField("state") else None,
        breathing=_STING_BREATHING_MAP.get(sting.breathing)
        if sting.HasField("breathing")
        else None,
        breaths_per_minute=bpm if 0 < bpm <= _BREATHS_PER_MINUTE_MAX else None,
        alert_level=_STING_MODE_MAP.get(sting.mode) if sting.HasField("mode") else None,
        received_at=received_at,
    )
