"""Re-exports of generated protobuf types with stable aliases.

Google protobuf nests enum and sub-message types inside parent messages
(e.g., ``Control.LIGHT_ON``, ``Settings.SensorSettings``).
This module provides flat aliases that match the names used throughout
the codebase so consumers don't need to know the nesting.
"""

from .nanit_pb2 import (
    Control,
    GetControl,
    GetLogs,
    GetSensorData,
    GetSettings,
    GetStatus,
    Message,
    MountingMode,
    Playback,
    Reboot,
    Request,
    RequestType,
    Response,
    SensorData,
    SensorType,
    Settings,
    Soundtrack,
    Status,
    StingStatus,
    Stream,
    StreamIdentifier,
    Streaming,
    WebRtc,
)

# ---------------------------------------------------------------------------
# Enum aliases — keep the flat names the rest of the codebase expects.
# Google protobuf puts nested enum *values* directly on the parent class
# (e.g. ``Control.LIGHT_ON``).  The wrapper classes below group those
# values under a dedicated name so call-sites read naturally.
# ---------------------------------------------------------------------------


class MessageType:
    """Message.Type enum values."""

    KEEPALIVE: int = Message.KEEPALIVE
    REQUEST: int = Message.REQUEST
    RESPONSE: int = Message.RESPONSE


class ControlNightLight:
    """Control.NightLight enum values."""

    LIGHT_OFF: int = Control.LIGHT_OFF
    LIGHT_ON: int = Control.LIGHT_ON


class SettingsAntiFlicker:
    """Settings.AntiFlicker enum values."""

    FR50HZ: int = Settings.FR50HZ
    FR60HZ: int = Settings.FR60HZ


class SettingsWifiBand:
    """Settings.WifiBand enum values."""

    ANY: int = Settings.ANY
    FR2_4GHZ: int = Settings.FR2_4GHZ
    FR5_0GHZ: int = Settings.FR5_0GHZ


class StatusConnectionToServer:
    """Status.ConnectionToServer enum values."""

    DISCONNECTED: int = Status.DISCONNECTED
    CONNECTED: int = Status.CONNECTED


class PlaybackStatus:
    """Playback.Status enum values."""

    STARTED: int = Playback.STARTED
    STOPPED: int = Playback.STOPPED


class SoundtrackType:
    """Soundtrack.type enum-like constants."""

    BUILT_IN: int = 0


class StingStatusState:
    """StingStatus.State enum values (the breathing session)."""

    OFF: int = StingStatus.OFF
    INITING: int = StingStatus.INITING
    RUNNING: int = StingStatus.RUNNING
    PAUSED: int = StingStatus.PAUSED
    RESUMING: int = StingStatus.RESUMING
    INIT_FAILED: int = StingStatus.INIT_FAILED
    COMPLETED: int = StingStatus.COMPLETED
    ABORTED: int = StingStatus.ABORTED
    STALE: int = StingStatus.STALE
    COMPLETED_AFTER_INIT_FAILED: int = StingStatus.COMPLETED_AFTER_INIT_FAILED
    COMPLETED_AFTER_BABY_NOT_IN_BED: int = StingStatus.COMPLETED_AFTER_BABY_NOT_IN_BED


class StingStatusBreathing:
    """StingStatus.Breathing enum values."""

    LACK_TEXTURE: int = StingStatus.LACK_TEXTURE
    NORMAL: int = StingStatus.NORMAL
    WIGGLING: int = StingStatus.WIGGLING
    NO_PATTERN: int = StingStatus.NO_PATTERN
    NO_BREATHING: int = StingStatus.NO_BREATHING
    LOW_BPM: int = StingStatus.LOW_BPM
    HIGH_BPM: int = StingStatus.HIGH_BPM
    INIT: int = StingStatus.INIT
    PATTERN_FOUND: int = StingStatus.PATTERN_FOUND
    BABY_NOT_IN_BED: int = StingStatus.BABY_NOT_IN_BED


class StingStatusMode:
    """StingStatus.Mode enum values (the app's alert level)."""

    GREEN: int = StingStatus.GREEN
    YELLOW: int = StingStatus.YELLOW
    RED: int = StingStatus.RED


class StreamType:
    """Stream.Type enum values."""

    LOCAL: int = Stream.LOCAL
    REMOTE: int = Stream.REMOTE
    RTSP: int = Stream.RTSP
    P2P: int = Stream.P2P


class StreamingStatus:
    """Streaming.Status enum values."""

    STARTED: int = Streaming.STARTED
    STOPPED: int = Streaming.STOPPED
    PAUSED: int = Streaming.PAUSED


class WebRtcSdpType:
    """WebRtc.SessionDescription.Type enum values."""

    OFFER: int = WebRtc.SessionDescription.OFFER
    PRANSWER: int = WebRtc.SessionDescription.PRANSWER
    ANSWER: int = WebRtc.SessionDescription.ANSWER
    ROLLBACK: int = WebRtc.SessionDescription.ROLLBACK


class WebRtcError:
    """WebRtc.Error enum values, carried by a close."""

    OK: int = WebRtc.OK
    INTERNAL_ERROR: int = WebRtc.INTERNAL_ERROR
    INVALID_SDP: int = WebRtc.INVALID_SDP
    NEGOTIATION_FAILED: int = WebRtc.NEGOTIATION_FAILED


# ---------------------------------------------------------------------------
# Nested message aliases — flat names for sub-messages.
# ---------------------------------------------------------------------------

ControlSensorDataTransfer = Control.SensorDataTransfer
SettingsSensorSettings = Settings.SensorSettings
SettingsStreamSettings = Settings.StreamSettings
WebRtcClose = WebRtc.Close
WebRtcIceCandidate = WebRtc.IceCandidate
WebRtcSessionDescription = WebRtc.SessionDescription


__all__ = [
    "Control",
    "ControlNightLight",
    "ControlSensorDataTransfer",
    "GetControl",
    "GetLogs",
    "GetSensorData",
    "GetSettings",
    "GetStatus",
    "Message",
    "MessageType",
    "MountingMode",
    "Playback",
    "PlaybackStatus",
    "Reboot",
    "Request",
    "RequestType",
    "Response",
    "SensorData",
    "SensorType",
    "Settings",
    "SettingsAntiFlicker",
    "SettingsSensorSettings",
    "SettingsStreamSettings",
    "SettingsWifiBand",
    "Soundtrack",
    "SoundtrackType",
    "Status",
    "StatusConnectionToServer",
    "StingStatus",
    "StingStatusBreathing",
    "StingStatusMode",
    "StingStatusState",
    "Stream",
    "StreamIdentifier",
    "StreamType",
    "Streaming",
    "StreamingStatus",
    "WebRtc",
    "WebRtcClose",
    "WebRtcError",
    "WebRtcIceCandidate",
    "WebRtcSdpType",
    "WebRtcSessionDescription",
]
