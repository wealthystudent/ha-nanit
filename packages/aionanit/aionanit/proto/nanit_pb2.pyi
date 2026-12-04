"""Type stubs for generated protobuf module (nanit_pb2).

Maintained by hand to match proto/nanit.proto: update it when the .proto changes.
protoc's --pyi_out stub types enum fields as enum classes, and the callers that
pass ints then fail mypy strict. scripts/generate_proto.py only writes nanit_pb2.py.
"""

import google.protobuf.message

class Control(google.protobuf.message.Message):
    LIGHT_OFF: int
    LIGHT_ON: int
    class SensorDataTransfer(google.protobuf.message.Message):
        sound: bool
        motion: bool
        temperature: bool
        humidity: bool
        light: bool
        night: bool

    night_light: int
    sensor_data_transfer: Control.SensorDataTransfer
    force_connect_to_server: bool
    night_light_timeout: int

class GetControl(google.protobuf.message.Message):
    ptz: bool
    night_light: bool
    night_light_timeout: bool
    sensor_data_transfer_en: bool

class GetLogs(google.protobuf.message.Message):
    url: str

class GetSensorData(google.protobuf.message.Message):
    all: bool
    temperature: bool
    humidity: bool
    light: bool
    night: bool

class GetStatus(google.protobuf.message.Message):
    all: bool

class GetSettings(google.protobuf.message.Message):
    all: bool

class Message(google.protobuf.message.Message):
    KEEPALIVE: int
    REQUEST: int
    RESPONSE: int
    type: int
    request: Request
    response: Response
    @classmethod
    def FromString(cls, s: bytes) -> Message: ...

class MountingMode:
    STAND: int
    TRAVEL: int
    SWITCH: int

class Soundtrack(google.protobuf.message.Message):
    type: int
    filename: str

class Playback(google.protobuf.message.Message):
    STARTED: int
    STOPPED: int
    status: int
    track: Soundtrack
    current: Soundtrack

class Reboot(google.protobuf.message.Message):
    force: bool

class Request(google.protobuf.message.Message):
    id: int
    type: int
    streaming: Streaming
    settings: Settings
    get_settings: GetSettings
    status: Status
    get_status: GetStatus
    get_sensor_data: GetSensorData
    sensor_data: SensorData
    control: Control
    playback: Playback
    get_control: GetControl
    get_logs: GetLogs
    sting_status: StingStatus
    reboot: Reboot
    webrtc: WebRtc

class RequestType:
    PUT_STREAMING: int
    GET_STREAMING: int
    GET_SETTINGS: int
    PUT_SETTINGS: int
    GET_CONTROL: int
    PUT_CONTROL: int
    GET_STATUS: int
    PUT_STATUS: int
    PUT_SENSOR_DATA: int
    GET_SENSOR_DATA: int
    GET_UCTOKENS: int
    PUT_UCTOKENS: int
    PUT_SETUP_NETWORK: int
    PUT_SETUP_SERVER: int
    GET_FIRMWARE: int
    PUT_FIRMWARE: int
    GET_PLAYBACK: int
    PUT_PLAYBACK: int
    GET_SOUNDTRACKS: int
    GET_STATUS_NETWORK: int
    GET_LIST_NETWORKS: int
    GET_LOGS: int
    GET_BANDWIDTH: int
    GET_AUDIO_STREAMING: int
    PUT_AUDIO_STREAMING: int
    GET_WIFI_SETUP: int
    PUT_WIFI_SETUP: int
    PUT_STING_START: int
    PUT_STING_STOP: int
    PUT_STING_STATUS: int
    PUT_STING_ALERT: int
    PUT_KEEP_ALIVE: int
    GET_STING_STATUS: int
    PUT_STING_TEST: int
    PUT_RTSP_STREAMING: int
    GET_UOM_URI: int
    GET_UOM: int
    PUT_UOM: int
    GET_AUTH_KEY: int
    PUT_AUTH_KEY: int
    PUT_HEALTH: int
    PUT_TCP_REQUEST: int
    GET_STING_START: int
    GET_LOGS_URI: int
    PUT_REBOOT: int
    PUT_WEBRTC_SERVICE_MESSAGE: int
    GET_SAFE_ZONE_ROI: int
    PUT_SAFE_ZONE_ROI: int
    GET_PHOTO_URI: int
    PUT_HTTP_REQUEST: int
    PUT_ERROR: int
    PUT_STREAM_CONTROLS: int
    PUT_CSR: int
    @staticmethod
    def Name(number: int) -> str: ...
    @staticmethod
    def Value(name: str) -> int: ...

class Response(google.protobuf.message.Message):
    request_id: int
    request_type: int
    status_code: int
    status_message: str
    status: Status
    settings: Settings
    sensor_data: SensorData
    playback: Playback
    soundtracks: list[Soundtrack]
    control: Control
    sting_status: StingStatus
    webrtc: WebRtc

class SensorData(google.protobuf.message.Message):
    sensor_type: int
    value: int
    is_alert: bool
    timestamp: int
    value_milli: int

class SensorType:
    SOUND: int
    MOTION: int
    TEMPERATURE: int
    HUMIDITY: int
    LIGHT: int
    NIGHT: int
    CRY: int

class Settings(google.protobuf.message.Message):
    FR50HZ: int
    FR60HZ: int
    ANY: int
    FR2_4GHZ: int
    FR5_0GHZ: int
    class SensorSettings(google.protobuf.message.Message): ...
    class StreamSettings(google.protobuf.message.Message): ...
    night_vision: bool
    sensors: Settings.SensorSettings
    streams: Settings.StreamSettings
    volume: int
    anti_flicker: int
    sleep_mode: bool
    status_light_on: bool
    mounting_mode: int
    wifi_band: int
    mic_mute_on: bool
    night_light_brightness: int

class Status(google.protobuf.message.Message):
    DISCONNECTED: int
    CONNECTED: int
    upgrade_downloaded: bool
    connection_to_server: int
    current_version: str
    mode: int
    is_security_upgrade: bool
    downloaded_version: str
    hardware_version: str

class StingStatus(google.protobuf.message.Message):
    OFF: int
    INITING: int
    RUNNING: int
    PAUSED: int
    RESUMING: int
    INIT_FAILED: int
    COMPLETED: int
    ABORTED: int
    STALE: int
    COMPLETED_AFTER_INIT_FAILED: int
    COMPLETED_AFTER_BABY_NOT_IN_BED: int
    LACK_TEXTURE: int
    NORMAL: int
    WIGGLING: int
    NO_PATTERN: int
    NO_BREATHING: int
    LOW_BPM: int
    HIGH_BPM: int
    INIT: int
    PATTERN_FOUND: int
    BABY_NOT_IN_BED: int
    GREEN: int
    YELLOW: int
    RED: int
    state: int
    breathing: int
    streaming_on: bool
    server_connected: bool
    timestamp: int
    event_id: str
    breaths_per_minute: int
    mode: int
    event_timestamp: int

class Stream(google.protobuf.message.Message):
    LOCAL: int
    REMOTE: int
    RTSP: int
    P2P: int
    type: int
    url: str
    bps: int

class StreamIdentifier:
    DVR: int
    ANALYTICS: int
    MOBILE: int
    STAND: int
    TRAVEL: int
    SWITCH: int

class Streaming(google.protobuf.message.Message):
    STARTED: int
    STOPPED: int
    PAUSED: int
    id: int
    status: int
    rtmp_url: str
    attempts: int

class WebRtc(google.protobuf.message.Message):
    OK: int
    INTERNAL_ERROR: int
    INVALID_SDP: int
    NEGOTIATION_FAILED: int
    class SessionDescription(google.protobuf.message.Message):
        OFFER: int
        PRANSWER: int
        ANSWER: int
        ROLLBACK: int
        session_id: int
        sdp_type: int
        description: str

    class IceCandidate(google.protobuf.message.Message):
        session_id: int
        sdp_mid: str
        sdp_m_line_index: int
        sdp: str

    class Close(google.protobuf.message.Message):
        session_id: int
        error: int
        error_message: str

    session_description: WebRtc.SessionDescription
    ice_candidate: WebRtc.IceCandidate
    close: WebRtc.Close
