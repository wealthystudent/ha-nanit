"""High-level API for a single Nanit camera."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, cast

import aiohttp
from google.protobuf import unknown_fields

from .auth import TokenManager
from .exceptions import (
    NanitAuthError,
    NanitCameraUnavailable,
    NanitConnectionError,
    NanitError,
    NanitRebootRefused,
    NanitRequestTimeout,
    NanitTransportError,
    NanitWebRtcClosed,
    NanitWebRtcRefused,
)
from .models import (
    BreathingState,
    CameraEvent,
    CameraEventKind,
    CameraState,
    ConnectionInfo,
    ConnectionState,
    ControlState,
    NightLightState,
    PlaybackState,
    SensorState,
    SettingsState,
    StatusState,
    TransportKind,
    WebRtcCandidate,
    WebRtcClosed,
)
from .parsers import (
    _parse_control,
    _parse_control_from_proto,
    _parse_playback,
    _parse_playback_from_proto,
    _parse_sensor_data,
    _parse_settings,
    _parse_settings_from_proto,
    _parse_soundtracks,
    _parse_status,
    _parse_status_from_proto,
    _parse_sting_status,
)
from .proto import (
    ControlNightLight,
    ControlSensorDataTransfer,
    Reboot,
    StreamingStatus,
    WebRtc,
    WebRtcClose,
    WebRtcError,
    WebRtcIceCandidate,
    WebRtcSdpType,
    WebRtcSessionDescription,
)
from .proto import nanit_pb2 as proto
from .rest import NANIT_API_HEADERS, NanitRestClient
from .ws.pending import PendingRequests
from .ws.protocol import (
    build_request,
    decode_message,
    extract_request,
    extract_response,
)
from .ws.transport import WsTransport

_LOGGER = logging.getLogger(__name__)

# Magic prefixes for the still-image formats the snapshot endpoint could
# plausibly serve. WebP needs a slice check: the RIFF header carries a
# 4-byte size between "RIFF" and "WEBP", so startswith cannot match it.
_IMAGE_MAGIC_PREFIXES = (
    b"\xff\xd8\xff",  # JPEG
    b"\x89PNG\r\n\x1a\n",  # PNG
    b"GIF87a",  # GIF
    b"GIF89a",  # GIF
)


def _looks_like_image(data: bytes) -> bool:
    if data.startswith(_IMAGE_MAGIC_PREFIXES):
        return True
    return data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def _unknown_request_type(request: Any) -> int | None:
    """Return the raw type number of a request whose type nanit.proto lacks."""
    for unknown in unknown_fields.UnknownFieldSet(request):
        if unknown.field_number == 2 and isinstance(unknown.data, int):
            return unknown.data
    return None


Control = proto.Control
GetControl = proto.GetControl
GetSensorData = proto.GetSensorData
GetSettings = proto.GetSettings
GetStatus = proto.GetStatus
ProtoRequest = proto.Request
RequestType = proto.RequestType
Response = proto.Response
Settings = proto.Settings
StreamIdentifier = proto.StreamIdentifier
Streaming = proto.Streaming
Playback = proto.Playback
Soundtrack = proto.Soundtrack

_DEFAULT_REQUEST_TIMEOUT: float = 10.0

# PUT_STREAMING status while the camera already serves as many app streams
# as it allows ("Number of Mobile App connections above limit"). Seen with
# this client's own live push and with two other clients streaming.
STREAM_LIMIT_STATUS = 403
_LOCAL_PROBE_INTERVAL: float = 300.0  # 5 minutes
_MAX_LOCAL_FAILURES_BEFORE_CLOUD: int = 3
_STALE_CONNECTION_THRESHOLD: float = 300.0  # 5 min — reconnect before send
_HEALTH_CHECK_INTERVAL: float = 270.0  # 4.5 min — periodic session liveness check
_FRESH_CONNECTION_WINDOW: float = 10.0  # skip reconnect if connected within this
_TOKEN_REFRESH_MIN_TTL: float = 360.0  # pre-emptive refresh threshold (> the 330s loop gate)
_DEFAULT_SENSOR_POLL_INTERVAL: float = 120.0  # 2 min — poll sensors camera doesn't push
_DEFAULT_PLAYBACK_POLL_INTERVAL: float = 30.0  # 30s — poll GET_PLAYBACK for external changes
# Seconds before each GET_PLAYBACK that looks up the track a bare start resumed.
_TRACK_LOOKUP_DELAYS: tuple[float, ...] = (0.0, 1.0, 2.0)
_STREAM_TOKEN_MIN_TTL: float = 3300.0  # Keep 45-minute HA sources inside JWT lifetime
# The Nanit app waits 5 s for a WebRTC answer; the camera answered in ~0.3 s.
_WEBRTC_ANSWER_TIMEOUT: float = 5.0
_WEBRTC_SEND_TIMEOUT: float = 5.0
_INT64_MAX = 2**63 - 1

type WebRtcEvent = WebRtcCandidate | WebRtcClosed


@dataclasses.dataclass(slots=True)
class _WebRtcSession:
    """One WebRTC session this client started on the camera."""

    answer: asyncio.Future[str]
    on_event: Callable[[WebRtcEvent], None]
    # Set once the camera accepted the offer, or once the session ended, so
    # candidate sends waiting on it never wait forever.
    settled: asyncio.Event
    # Closed by this client before the camera acked the offer: the offer
    # call then owns telling the camera, since the offer may not even have
    # been sent yet.
    closed_early: bool = False


class NanitCamera:
    """High-level API for a single Nanit camera.

    Manages WebSocket connection, state aggregation, and command execution.
    One instance per camera/baby.
    """

    def __init__(
        self,
        uid: str,
        baby_uid: str,
        token_manager: TokenManager,
        rest_client: NanitRestClient,
        session: aiohttp.ClientSession,
        *,
        prefer_local: bool = True,
        local_ip: str | None = None,
        sensor_poll_interval: float | None = None,
    ) -> None:
        self._uid: str = uid
        self._baby_uid: str = baby_uid
        self._token_manager: TokenManager = token_manager
        self._rest: NanitRestClient = rest_client
        self._session: aiohttp.ClientSession = session
        self._prefer_local: bool = prefer_local
        self._local_ip: str | None = local_ip
        self._sensor_poll_interval: float = (
            sensor_poll_interval
            if sensor_poll_interval is not None
            else _DEFAULT_SENSOR_POLL_INTERVAL
        )

        self._state: CameraState = CameraState()
        self._pending: PendingRequests = PendingRequests()
        # Restarts waiting for their answer. Only a PUT_REBOOT answer may
        # resolve these ids, since the relay copies other apps' answers here.
        self._reboot_ids: set[int] = set()
        self._transport: WsTransport = WsTransport(
            session,
            self._on_ws_message,
            self._on_connection_change,
            get_headers=self._async_get_cloud_headers,
        )
        self._subscribers: list[Callable[[CameraEvent], None]] = []
        self._local_probe_task: asyncio.Task[None] | None = None
        self._health_check_task: asyncio.Task[None] | None = None
        self._session_init_pending: bool = False
        self._sensor_poll_task: asyncio.Task[None] | None = None
        self._playback_poll_task: asyncio.Task[None] | None = None
        self._track_lookup_task: asyncio.Task[None] | None = None
        self._sting_status_task: asyncio.Task[None] | None = None
        self._token_refresh_task: asyncio.Task[None] | None = None
        self._reconnected_task: asyncio.Task[None] | None = None
        self._inline_reconnect_task: asyncio.Task[None] | None = None
        self._reconnect_lock: asyncio.Lock = asyncio.Lock()
        self._stopped: bool = False
        self._connected_event: asyncio.Event = asyncio.Event()
        self._connected_event.set()
        # The URL of the last push the camera accepted, for a STOPPED that
        # doesn't name one.
        self._stream_url: str = ""
        self._webrtc_sessions: dict[int, _WebRtcSession] = {}
        self._webrtc_tasks: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def uid(self) -> str:
        """Camera UID."""
        return self._uid

    @property
    def baby_uid(self) -> str:
        """Baby UID associated with this camera."""
        return self._baby_uid

    @property
    def state(self) -> CameraState:
        """Current aggregated camera state snapshot."""
        return self._state

    @property
    def connected(self) -> bool:
        """True when the WebSocket transport is connected."""
        return self._transport.connected

    @property
    def stopped(self) -> bool:
        """True once async_stop ran: requests then fail with NanitCameraUnavailable."""
        return self._stopped

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def async_start(self) -> None:
        """Start the camera connection.

        1. If prefer_local and local_ip set: try local first
        2. If local fails or not configured: connect via cloud
        3. After connect: request initial state
        4. Enable sensor push via PUT_CONTROL
        5. Start local probe task if on cloud and local_ip configured
        """
        self._stopped = False
        connected = False

        # Try local first.
        if self._prefer_local and self._local_ip:
            try:
                token = await self._token_manager.async_get_access_token()
                await self._transport.async_connect_local(self._local_ip, token)
                connected = True
            except (NanitConnectionError, NanitTransportError) as err:
                _LOGGER.info(
                    "Local connection to %s failed (%s), falling back to cloud",
                    self._local_ip,
                    err,
                )

        # Fall back to cloud.
        if not connected:
            try:
                token = await self._token_manager.async_get_access_token()
                await self._transport.async_connect_cloud(self._uid, token)
            except (NanitConnectionError, NanitTransportError) as err:
                raise NanitCameraUnavailable(
                    f"Cannot reach camera {self._uid} via any transport: {err}"
                ) from err

        # Request initial state.
        await self._async_request_initial_state()

        # Enable sensor push.
        await self._async_enable_sensor_push()

        # Start local probe if on cloud and local_ip is configured.
        if self._transport.transport_kind == TransportKind.CLOUD and self._local_ip:
            self._start_local_probe()

        # Start periodic session health check.
        self._start_health_check()

        # Start periodic sensor polling (light values are not pushed).
        self._start_sensor_poll()
        self._start_playback_poll()

        self._start_token_refresh()

    async def async_stop(self) -> None:
        """Stop the camera connection. Cancel all tasks, close transport."""
        self._stopped = True
        self._cancel_token_refresh()
        self._cancel_local_probe()
        self._cancel_health_check()
        self._cancel_sensor_poll()
        self._cancel_playback_poll()
        self._cancel_track_lookup()
        self._cancel_sting_status_request()
        self._cancel_reconnected_task()
        self._cancel_inline_reconnect()
        self._pending.cancel_all(NanitCameraUnavailable(f"Camera {self._uid} is stopped"))
        # Wake requests waiting for the socket; they see the stop and fail.
        self._connected_event.set()
        self._end_webrtc_sessions("Camera connection stopped")
        for task in self._webrtc_tasks:
            task.cancel()
        await self._transport.async_close()

    # ------------------------------------------------------------------
    # Subscriptions
    # ------------------------------------------------------------------

    def subscribe(self, callback: Callable[[CameraEvent], None]) -> Callable[[], None]:
        """Register a callback for state changes.

        Returns an unsubscribe function.
        """
        self._subscribers.append(callback)

        def _unsubscribe() -> None:
            self._subscribers.remove(callback)

        return _unsubscribe

    # ------------------------------------------------------------------
    # Commands — GET
    # ------------------------------------------------------------------

    async def async_get_status(self) -> StatusState:
        """GET_STATUS request (all fields)."""
        resp = await self._send_request(
            RequestType.GET_STATUS,
            get_status=GetStatus(all=True),
        )
        status = _parse_status(resp)
        self._update_state(status=status, kind=CameraEventKind.STATUS_UPDATE)
        return status

    async def async_get_settings(self) -> SettingsState:
        """GET_SETTINGS request."""
        resp = await self._send_request(
            RequestType.GET_SETTINGS,
            get_settings=GetSettings(all=True),
        )
        settings = _parse_settings(resp)
        self._update_state(settings=settings, kind=CameraEventKind.SETTINGS_UPDATE)
        return settings

    async def async_get_control(self) -> ControlState:
        """GET_CONTROL request."""
        resp = await self._send_request(
            RequestType.GET_CONTROL,
            get_control=GetControl(night_light=True),
        )
        control = _parse_control(resp)
        self._update_state(control=control, kind=CameraEventKind.CONTROL_UPDATE)
        return control

    async def async_get_sensor_data(self, *, reconnect_on_failure: bool = True) -> SensorState:
        """GET_SENSOR_DATA request (all sensors)."""
        resp = cast(
            Any,
            await self._send_request(
                RequestType.GET_SENSOR_DATA,
                get_sensor_data=GetSensorData(all=True),
                reconnect_on_failure=reconnect_on_failure,
            ),
        )
        sensors = _parse_sensor_data(resp.sensor_data, self._state.sensors)
        self._update_state(sensors=sensors, kind=CameraEventKind.SENSOR_UPDATE)
        return sensors

    async def async_get_playback(self, *, reconnect_on_failure: bool = True) -> PlaybackState:
        """GET_PLAYBACK request — query current sound machine state."""
        resp = await self._send_request(
            RequestType.GET_PLAYBACK,
            reconnect_on_failure=reconnect_on_failure,
        )
        pb = _parse_playback(resp)
        # Preserve available_tracks from existing state — GET_PLAYBACK does
        # not include the track list; only GET_SOUNDTRACKS provides it.
        current_tracks = self._state.playback.available_tracks
        if current_tracks and not pb.available_tracks:
            pb = dataclasses.replace(pb, available_tracks=current_tracks)
        self._update_state(playback=pb, kind=CameraEventKind.PLAYBACK_UPDATE)
        return pb

    async def async_get_soundtracks(self) -> tuple[str, ...]:
        """GET_SOUNDTRACKS request — list available sound machine tracks."""
        resp = await self._send_request(RequestType.GET_SOUNDTRACKS)
        tracks = _parse_soundtracks(resp)
        if tracks:
            current = self._state.playback
            updated = dataclasses.replace(current, available_tracks=tracks)
            self._update_state(playback=updated, kind=CameraEventKind.PLAYBACK_UPDATE)
        return tracks

    async def async_get_sting_status(self, *, reconnect_on_failure: bool = True) -> BreathingState:
        """GET_STING_STATUS request — the Breathing Wear session, read only.

        An answer without a status leaves the known state as it was.
        """
        resp = await self._send_request(
            RequestType.GET_STING_STATUS,
            reconnect_on_failure=reconnect_on_failure,
        )
        if resp.HasField("sting_status"):
            self._set_breathing(_parse_sting_status(resp.sting_status, datetime.now(UTC)))
        return self._state.breathing

    def _set_breathing(self, breathing: BreathingState) -> None:
        """Store a breathing status, logging session state changes (never the reading)."""
        if breathing.session_state != self._state.breathing.session_state:
            _LOGGER.debug(
                "Breathing session state for camera %s: %s", self._uid, breathing.session_state
            )
        self._update_state(breathing=breathing, kind=CameraEventKind.BREATHING_UPDATE)

    # ------------------------------------------------------------------
    # Commands — SET
    # ------------------------------------------------------------------

    async def async_set_settings(
        self,
        *,
        night_vision: bool | None = None,
        volume: int | None = None,
        sleep_mode: bool | None = None,
        status_light_on: bool | None = None,
        mic_mute_on: bool | None = None,
        night_light_brightness: int | None = None,
    ) -> SettingsState:
        """PUT_SETTINGS request. Only provided fields are sent."""
        # Clamp percentage fields once, up front, so the wire value and the
        # optimistic merge below can never disagree.
        if volume is not None:
            volume = max(0, min(100, volume))
        if night_light_brightness is not None:
            night_light_brightness = max(0, min(100, night_light_brightness))

        proto_settings = Settings()
        if night_vision is not None:
            proto_settings.night_vision = night_vision
        if volume is not None:
            proto_settings.volume = volume
        if sleep_mode is not None:
            proto_settings.sleep_mode = sleep_mode
        if status_light_on is not None:
            proto_settings.status_light_on = status_light_on
        if mic_mute_on is not None:
            proto_settings.mic_mute_on = mic_mute_on
        if night_light_brightness is not None:
            proto_settings.night_light_brightness = night_light_brightness

        resp = cast(
            Any,
            await self._send_request(
                RequestType.PUT_SETTINGS,
                settings=proto_settings,
            ),
        )
        if resp.HasField("settings"):
            new_settings = _parse_settings(resp)
        else:
            # Camera didn't echo settings back — apply optimistic merge.
            requested: dict[str, Any] = {}
            if night_vision is not None:
                requested["night_vision"] = night_vision
            if volume is not None:
                requested["volume"] = volume
            if sleep_mode is not None:
                requested["sleep_mode"] = sleep_mode
            if status_light_on is not None:
                requested["status_light_on"] = status_light_on
            if mic_mute_on is not None:
                requested["mic_mute_on"] = mic_mute_on
            if night_light_brightness is not None:
                requested["night_light_brightness"] = night_light_brightness
            new_settings = dataclasses.replace(self._state.settings, **requested)
        self._update_state(settings=new_settings, kind=CameraEventKind.SETTINGS_UPDATE)
        return new_settings

    async def async_set_control(
        self,
        *,
        night_light: NightLightState | None = None,
        night_light_timeout: int | None = None,
    ) -> ControlState:
        """PUT_CONTROL request."""
        proto_control = Control()
        if night_light is not None:
            proto_control.night_light = (
                ControlNightLight.LIGHT_ON
                if night_light == NightLightState.ON
                else ControlNightLight.LIGHT_OFF
            )
        if night_light_timeout is not None:
            proto_control.night_light_timeout = night_light_timeout

        resp = cast(
            Any,
            await self._send_request(
                RequestType.PUT_CONTROL,
                control=proto_control,
            ),
        )
        if resp.HasField("control"):
            new_control = _parse_control(resp)
        else:
            # Camera didn't echo control back — apply optimistic merge.
            requested: dict[str, Any] = {}
            if night_light is not None:
                requested["night_light"] = night_light
            if night_light_timeout is not None:
                requested["night_light_timeout"] = night_light_timeout
            new_control = dataclasses.replace(self._state.control, **requested)
        self._update_state(control=new_control, kind=CameraEventKind.CONTROL_UPDATE)
        return new_control

    _DEFAULT_PLAYBACK_DURATION: int = 86400  # 24 hours

    async def async_start_playback(
        self,
        track: str | None = None,
        duration: int | None = None,
    ) -> PlaybackState:
        """PUT_PLAYBACK with status=STARTED and optional track selection.

        Args:
            track: Filename of the track to play (e.g. "Birds.wav").
                   If None, starts/resumes the last-used track.
            duration: Playback duration in seconds. Defaults to 8 hours.
        """
        self._cancel_track_lookup()
        proto_playback = Playback(
            status=Playback.STARTED,
            duration=duration if duration is not None else self._DEFAULT_PLAYBACK_DURATION,
        )
        if track is not None:
            proto_playback.track.type = 0
            proto_playback.track.filename = track

        await self._send_request(
            RequestType.PUT_PLAYBACK,
            playback=proto_playback,
        )

        # Optimistic state update — camera doesn't always echo playback.
        current = self._state.playback
        new_playback = dataclasses.replace(
            current,
            playing=True,
            current_track=track if track is not None else current.current_track,
        )
        self._update_state(playback=new_playback, kind=CameraEventKind.PLAYBACK_UPDATE)
        if track is None:
            self._start_track_lookup()
        return new_playback

    async def async_stop_playback(self) -> PlaybackState:
        """PUT_PLAYBACK with status=STOPPED."""
        # Before sending, so a late lookup reply can't undo the stop.
        self._cancel_track_lookup()
        proto_playback = Playback(status=Playback.STOPPED)
        await self._send_request(
            RequestType.PUT_PLAYBACK,
            playback=proto_playback,
        )

        current = self._state.playback
        new_playback = dataclasses.replace(current, playing=False)
        self._update_state(playback=new_playback, kind=CameraEventKind.PLAYBACK_UPDATE)
        return new_playback

    # ------------------------------------------------------------------
    # Streaming
    # ------------------------------------------------------------------

    async def async_reboot(self) -> None:
        """Restart the camera, as the Nanit app's "Reboot camera" does.

        Sends ``PUT_REBOOT`` with ``force`` set, which is what the app sends,
        over whichever connection is up (the app sends it locally, and the
        integration's cameras use the relay). It raises
        ``NanitCameraUnavailable`` when no connection is up, and never opens
        one for it. It is sent at most once and never through a reconnect.
        The usual request path reconnects and sends again when no answer
        comes in time or the socket drops. A camera may restart without an
        answer reaching us, and a local connection drops when it does, so
        that retry could restart it a second time. So once the request has
        gone out, a lost or late answer is not an error. A refusal raises
        ``NanitRebootRefused``, and a failed send ``NanitTransportError``.
        The relay copies other apps' responses to this socket, so only an
        answer of the restart's own type resolves it.
        """
        if self._stopped:
            raise NanitCameraUnavailable(f"Camera {self._uid} is stopped")
        if not self._transport.connected:
            raise NanitCameraUnavailable(f"Camera {self._uid} is not connected")
        request_id = self._pending.next_id()
        data = build_request(request_id, RequestType.PUT_REBOOT, reboot=Reboot(force=True))
        future = self._pending.track(request_id)
        self._reboot_ids.add(request_id)
        try:
            await self._transport.async_send(data)
        except BaseException:
            self._reboot_ids.discard(request_id)
            _ = self._pending.resolve(request_id, Response())
            raise
        _LOGGER.info(
            "Sent a restart to camera %s via %s", self._uid, self._transport.transport_kind.name
        )
        try:
            response = await asyncio.wait_for(future, timeout=_DEFAULT_REQUEST_TIMEOUT)
        except NanitTransportError:
            _LOGGER.info("Connection to camera %s dropped after the restart was sent", self._uid)
            return
        except TimeoutError:
            _LOGGER.info(
                "No answer to the restart from camera %s within %.0f s. "
                "A camera can restart without answering, so this alone isn't a failure",
                self._uid,
                _DEFAULT_REQUEST_TIMEOUT,
            )
            return
        except NanitCameraUnavailable:
            # async_stop fails pending requests, and the restart has gone out.
            _LOGGER.info("Camera %s stopped before it answered the restart", self._uid)
            return
        finally:
            self._reboot_ids.discard(request_id)
            _ = self._pending.resolve(request_id, Response())
        status = getattr(response, "status_code", None)
        _LOGGER.debug(
            "Answer to the restart from camera %s: status %s %s",
            self._uid,
            status,
            getattr(response, "status_message", ""),
        )
        if isinstance(status, int) and status != 200:
            raise NanitRebootRefused(status, getattr(response, "status_message", ""))
        _LOGGER.info("Camera %s accepted the restart", self._uid)

    async def async_get_stream_rtmps_url(self) -> str:
        """Build RTMPS URL with fresh token.

        Returns: rtmps://media-secured.nanit.com/nanit/{baby_uid}.{access_token}
        """
        token = await self._token_manager.async_get_access_token(min_ttl=_STREAM_TOKEN_MIN_TTL)
        token_ttl = self._token_manager.expires_in
        _LOGGER.debug(
            "Built RTMPS stream URL for baby %s (token TTL: %.0fs)",
            self._baby_uid,
            token_ttl,
        )
        return f"rtmps://media-secured.nanit.com/nanit/{self._baby_uid}.{token}"

    async def async_start_streaming(
        self,
        *,
        rtmps_url: str | None = None,
        reconnect_on_failure: bool = True,
    ) -> int | None:
        """Send PUT_STREAMING with status=STARTED to camera.

        With ``reconnect_on_failure=False`` the send is best-effort: a late
        or lost ACK raises instead of force-reconnecting the control
        WebSocket. Background keepalives need this because a control-session
        reconnect itself stops the camera's RTMPS push — the exact failure a
        keepalive exists to prevent.

        Returns the camera's status code, or None if the response carried
        none. A declined request does not raise: the camera answers 403
        (``STREAM_LIMIT_STATUS``) while it already serves as many app streams
        as it allows, this client's own live push included, and the push
        carries on. A cloud URL may still play then, if another client keeps
        a cloud stream running. Callers that need the push itself, like a
        local receiver, check it.
        """
        if rtmps_url is None:
            rtmps_url = await self.async_get_stream_rtmps_url()
        streaming = Streaming(
            id=StreamIdentifier.MOBILE,
            status=StreamingStatus.STARTED,
            rtmp_url=rtmps_url,
        )
        _LOGGER.debug(
            "Sending PUT_STREAMING (STARTED) for camera %s via %s",
            self._uid,
            self._transport.transport_kind.name if self._transport.connected else "disconnected",
        )
        try:
            response = await self._send_request(
                RequestType.PUT_STREAMING,
                streaming=streaming,
                reconnect_on_failure=reconnect_on_failure,
            )
        except (NanitRequestTimeout, NanitTransportError, NanitCameraUnavailable) as err:
            _LOGGER.warning(
                "PUT_STREAMING failed for camera %s: %s",
                self._uid,
                err,
            )
            raise
        status = getattr(response, "status_code", None)
        if not isinstance(status, int):
            self._stream_url = rtmps_url
            return None
        if status == 200:
            self._stream_url = rtmps_url
            _LOGGER.debug("PUT_STREAMING succeeded for camera %s", self._uid)
        else:
            _LOGGER.debug(
                "Camera %s declined PUT_STREAMING: %s %s",
                self._uid,
                status,
                getattr(response, "status_message", ""),
            )
        return status

    async def async_stop_streaming(
        self,
        *,
        rtmps_url: str | None = None,
        reconnect_on_failure: bool = True,
    ) -> int | None:
        """Send PUT_STREAMING with status=STOPPED to camera.

        The camera stops the push to ``rtmps_url``. It answers 200 to an
        empty URL as well but keeps pushing, so the URL has to be named.
        Without one, this names the last push the camera accepted from
        ``async_start_streaming``.

        Returns the camera's status code, or None if the response carried
        none.
        """
        url = self._stream_url if rtmps_url is None else rtmps_url
        streaming = Streaming(
            id=StreamIdentifier.MOBILE,
            status=StreamingStatus.STOPPED,
            rtmp_url=url,
        )
        response = await self._send_request(
            RequestType.PUT_STREAMING,
            streaming=streaming,
            reconnect_on_failure=reconnect_on_failure,
        )
        status = getattr(response, "status_code", None)
        if not isinstance(status, int):
            return None
        if status == 200 and url == self._stream_url:
            self._stream_url = ""
        return status

    # ------------------------------------------------------------------
    # WebRTC (the camera's own stream, signaled over this socket)
    # ------------------------------------------------------------------

    async def async_webrtc_offer(
        self,
        session_id: int,
        offer_sdp: str,
        on_event: Callable[[WebRtcEvent], None],
        *,
        timeout: float = _WEBRTC_ANSWER_TIMEOUT,
    ) -> str:
        """Send a WebRTC offer to the camera and return its answer SDP.

        ``session_id`` identifies the session in every later message and
        must be a positive int64 not already in use by this client. Later
        ICE candidates from the camera, and its close, go to ``on_event``.
        The camera acks the offer with a status, then sends the answer as a
        request of its own; nothing acks that, matching the Nanit app.

        A lost or late ack is not retried over a fresh connection, since a
        reconnect stops any RTMP push other viewers rely on. (A socket that is
        already down, or idle past the stale threshold, is still reconnected
        before the send, as for every request.)

        A non-200 ack refuses the offer only if no answer follows within
        ``timeout``, since the relay copies other apps' acks here and one may
        share our request id.

        Raises NanitCameraUnavailable if the camera is stopped meanwhile,
        NanitWebRtcRefused for such a refusal, NanitWebRtcClosed if
        the session is closed (by the camera or by async_webrtc_close) before
        the answer, or by async_webrtc_close before this call resumes after
        a non-200 ack and its answer, NanitRequestTimeout when the ack or the answer is late,
        and the transport errors of any other request. ``timeout`` bounds
        the ack and the answer; a send on a socket that is down first waits
        for the reconnect, as every request does.
        """
        if not 0 < session_id <= _INT64_MAX:
            raise ValueError(f"WebRTC session id out of range: {session_id}")
        if session_id in self._webrtc_sessions:
            raise ValueError(f"WebRTC session {session_id} is already open")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        session = _WebRtcSession(loop.create_future(), on_event, asyncio.Event())
        # Registered before sending, since the answer follows the ack closely.
        self._webrtc_sessions[session_id] = session
        offer = WebRtc(
            session_description=WebRtcSessionDescription(
                session_id=session_id,
                sdp_type=WebRtcSdpType.OFFER,
                description=offer_sdp,
            )
        )
        close_sent = False
        try:
            response = await self._send_request(
                RequestType.PUT_WEBRTC_SERVICE_MESSAGE,
                timeout=timeout,
                reconnect_on_failure=False,
                webrtc=offer,
            )
            status = getattr(response, "status_code", None)
            if getattr(response, "request_type", None) != RequestType.PUT_WEBRTC_SERVICE_MESSAGE:
                # An answer with no type (one of another type never resolves
                # the wait) may be another app's that shares our request id,
                # so our ack's status is unknown. The answer, or its absence, decides.
                # A type our proto doesn't know also reads as no type.
                _LOGGER.debug("WebRTC offer %s: ack status unknown", session_id)
                status = 200
            if session.closed_early:
                # Closed while the offer waited (for a reconnect, say). The
                # camera may have the session now; end it.
                close_sent = True
                self._spawn_webrtc_close(session_id)
                raise NanitWebRtcClosed(WebRtcError.OK, "Closed before the camera answered")
            if status == 200:
                session.settled.set()
            try:
                answer = await asyncio.wait_for(session.answer, max(0.0, deadline - loop.time()))
            except TimeoutError:
                if status != 200:
                    # Refused for real. The close that follows (the except
                    # block below) is harmless if the camera has nothing.
                    raise NanitWebRtcRefused(
                        status if isinstance(status, int) else None,
                        getattr(response, "status_message", "") or "",
                    ) from None
                raise NanitRequestTimeout("PUT_WEBRTC_SERVICE_MESSAGE answer", 0, timeout) from None
            if session.closed_early:
                # Closed by this client after the answer arrived but before
                # this call resumed (only possible after a non-200 ack, since
                # a 200 ack lets async_webrtc_close tell the camera itself).
                close_sent = True
                self._spawn_webrtc_close(session_id)
                raise NanitWebRtcClosed(WebRtcError.OK, "Closed before the camera answered")
            # A non-200 ack followed by the answer was another app's ack
            # sharing our request id, of the same type.
            session.settled.set()
            return answer
        except BaseException:
            # A session ended while the offer was still in flight leaves an
            # exception on the answer that nothing else will read.
            if session.answer.done() and not session.answer.cancelled():
                session.answer.exception()
            # Ours to clean up only if the session is still registered: a
            # close from either side already removed it.
            ours = self._webrtc_sessions.get(session_id) is session
            if ours:
                self._forget_webrtc_session(session_id)
            # The camera may hold the session unless it closed it itself (then
            # the session is neither ours nor closed early) or was already told.
            if not close_sent and (ours or session.closed_early):
                self._spawn_webrtc_close(session_id)
            raise

    async def async_webrtc_candidate(
        self,
        session_id: int,
        candidate: str,
        sdp_mid: str | None = None,
        sdp_m_line_index: int | None = None,
    ) -> None:
        """Send one of the viewer's ICE candidates to the camera.

        Waits until the camera has accepted the offer, so a candidate never
        overtakes it. Does nothing for a session that is not open.
        """
        session = self._webrtc_sessions.get(session_id)
        if session is None:
            _LOGGER.debug("Dropping ICE candidate for closed WebRTC session %s", session_id)
            return
        try:
            await asyncio.wait_for(session.settled.wait(), _WEBRTC_ANSWER_TIMEOUT)
        except TimeoutError:
            return
        if self._webrtc_sessions.get(session_id) is not session:
            return
        if not self._transport.connected:
            # Waiting for a reconnect would hold up the viewer's other
            # candidates; ICE gets by on the ones that do arrive.
            _LOGGER.debug("Dropping ICE candidate while disconnected from camera %s", self._uid)
            return
        ice = WebRtcIceCandidate(session_id=session_id, sdp=candidate)
        if sdp_mid is not None:
            ice.sdp_mid = sdp_mid
        if sdp_m_line_index is not None:
            ice.sdp_m_line_index = sdp_m_line_index
        await self._send_request(
            RequestType.PUT_WEBRTC_SERVICE_MESSAGE,
            timeout=_WEBRTC_SEND_TIMEOUT,
            reconnect_on_failure=False,
            webrtc=WebRtc(ice_candidate=ice),
        )

    async def async_webrtc_close(self, session_id: int) -> None:
        """Close a WebRTC session on the camera. Best effort, never raises."""
        session = self._webrtc_sessions.get(session_id)
        if session is None:
            return
        acked = session.settled.is_set()
        self._forget_webrtc_session(session_id)
        if not session.answer.done():
            session.answer.set_exception(
                NanitWebRtcClosed(WebRtcError.OK, "Closed before the camera answered")
            )
        if not acked:
            session.closed_early = True
            return
        await self._async_send_webrtc_close(session_id)

    def _forget_webrtc_session(self, session_id: int) -> _WebRtcSession | None:
        session = self._webrtc_sessions.pop(session_id, None)
        if session is not None:
            session.settled.set()
        return session

    def _spawn_webrtc_close(self, session_id: int) -> None:
        if self._stopped:
            return
        task = asyncio.get_running_loop().create_task(self._async_send_webrtc_close(session_id))
        self._webrtc_tasks.add(task)
        task.add_done_callback(self._webrtc_tasks.discard)

    async def _async_send_webrtc_close(self, session_id: int) -> None:
        if self._stopped or not self._transport.connected:
            return
        try:
            await self._send_request(
                RequestType.PUT_WEBRTC_SERVICE_MESSAGE,
                timeout=_WEBRTC_SEND_TIMEOUT,
                reconnect_on_failure=False,
                webrtc=WebRtc(close=WebRtcClose(session_id=session_id)),
            )
        except NanitError as err:
            _LOGGER.debug("WebRTC close for session %s failed: %s", session_id, err)

    def _end_webrtc_sessions(self, reason: str) -> None:
        """End every open session locally, without telling the camera (on stop)."""
        for session_id in list(self._webrtc_sessions):
            session = self._forget_webrtc_session(session_id)
            if session is None:
                continue
            if not session.answer.done():
                session.answer.set_exception(NanitTransportError(reason))
            else:
                self._emit_webrtc(
                    session, WebRtcClosed(session_id, WebRtcError.INTERNAL_ERROR, reason)
                )

    def _emit_webrtc(self, session: _WebRtcSession, event: WebRtcEvent) -> None:
        try:
            session.on_event(event)
        except Exception:
            _LOGGER.exception("Error in WebRTC event callback")

    def _handle_webrtc(self, webrtc: Any) -> None:
        """Route a camera-originated WebRTC message to its session.

        The relay copies traffic to every app socket on the camera, so
        messages for sessions this client did not start are expected and
        ignored.
        """
        command = webrtc.WhichOneof("command")
        if command == "session_description":
            desc = webrtc.session_description
            session = self._webrtc_sessions.get(desc.session_id)
            if session is None or desc.sdp_type != WebRtcSdpType.ANSWER:
                return
            if session.answer.done():
                _LOGGER.debug("Repeated WebRTC answer for session %s", desc.session_id)
                return
            session.answer.set_result(desc.description)
        elif command == "ice_candidate":
            ice = webrtc.ice_candidate
            session = self._webrtc_sessions.get(ice.session_id)
            if session is None:
                return
            self._emit_webrtc(
                session,
                WebRtcCandidate(
                    session_id=ice.session_id,
                    candidate=ice.sdp,
                    sdp_mid=ice.sdp_mid if ice.HasField("sdp_mid") else None,
                    sdp_m_line_index=(
                        ice.sdp_m_line_index if ice.HasField("sdp_m_line_index") else None
                    ),
                ),
            )
        elif command == "close":
            close = webrtc.close
            session = self._forget_webrtc_session(close.session_id)
            if session is None:
                return
            if not session.answer.done():
                session.answer.set_exception(NanitWebRtcClosed(close.error, close.error_message))
            else:
                self._emit_webrtc(
                    session, WebRtcClosed(close.session_id, close.error, close.error_message)
                )

    # ------------------------------------------------------------------
    # Snapshot
    # ------------------------------------------------------------------

    async def async_get_snapshot(self) -> bytes | None:
        """Get a still image snapshot from the cloud REST endpoint.

        The endpoint has served JPEG; common still formats (PNG, WebP,
        GIF) are accepted too in case that ever changes server-side.
        Returns None if the endpoint is unavailable, returns an error,
        or serves something that is not an image.

        Sends ``NANIT_API_HEADERS`` like every other api.nanit.com call —
        the API is version- and User-Agent-sensitive and answers 404 to
        requests that omit them.
        """
        try:
            token = await self._token_manager.async_get_access_token()
            async with self._session.get(
                f"https://api.nanit.com/babies/{self._baby_uid}/snapshot",
                headers={**NANIT_API_HEADERS, "Authorization": token},
                timeout=aiohttp.ClientTimeout(total=15),
            ) as resp:
                if resp.status == 200:
                    data = await resp.read()
                    if _looks_like_image(data):
                        return data
                    _LOGGER.debug(
                        "Snapshot endpoint returned a non-image payload (%s, %d bytes) for baby %s",
                        resp.headers.get("Content-Type", "unknown"),
                        len(data),
                        self._baby_uid,
                    )
                    return None
                _LOGGER.debug(
                    "Snapshot endpoint returned %s for baby %s",
                    resp.status,
                    self._baby_uid,
                )
        except Exception as err:
            _LOGGER.debug("Snapshot fetch failed: %s", err)
        return None

    # ------------------------------------------------------------------
    # Internal — header refresh for reconnect
    # ------------------------------------------------------------------

    async def _async_get_cloud_headers(self) -> dict[str, str]:
        """Build fresh WebSocket headers using a current access token.

        Called by WsTransport._reconnect_loop before each reconnect attempt
        so that stale tokens are replaced with freshly issued ones.
        """
        token = await self._token_manager.async_get_access_token(min_ttl=300.0)
        if self._transport.transport_kind == TransportKind.LOCAL:
            return {"Authorization": f"token {token}"}
        return {"Authorization": f"Bearer {token}"}

    # ------------------------------------------------------------------
    # Internal — WebSocket message handling
    # ------------------------------------------------------------------

    def _on_ws_message(self, data: bytes) -> None:
        """Handle incoming WebSocket binary frame."""
        msg = decode_message(data)

        # RESPONSE — resolve pending request future.
        response = extract_response(msg)
        if response is not None:
            if (
                response.request_id in self._reboot_ids
                and response.request_type != RequestType.PUT_REBOOT
            ):
                # Another app's answer sharing a restart's id: not ours.
                _LOGGER.debug(
                    "Ignoring an answer of type %s with a restart's id %s",
                    response.request_type,
                    response.request_id,
                )
                return
            resolved = self._pending.resolve(response.request_id, response)
            if not resolved:
                _LOGGER.debug(
                    "Received response for unknown request %s (type %s)",
                    response.request_id,
                    response.request_type if response.HasField("request_type") else None,
                )
            return

        # REQUEST — push event from camera.
        request = extract_request(msg)
        if request is not None:
            self._handle_push_event(request)
            return

        # KEEPALIVE — nothing to do (transport handles ping/pong).

    def _handle_push_event(self, request: object) -> None:
        """Process a push REQUEST from the camera."""
        if not isinstance(request, ProtoRequest):
            return

        proto_request = cast(Any, request)
        req_type = proto_request.type

        if req_type == RequestType.PUT_SENSOR_DATA:
            sensors = _parse_sensor_data(proto_request.sensor_data, self._state.sensors)
            self._update_state(sensors=sensors, kind=CameraEventKind.SENSOR_UPDATE)

        elif req_type == RequestType.PUT_STATUS:
            if proto_request.HasField("status"):
                status = _parse_status_from_proto(proto_request.status)
                self._update_state(status=status, kind=CameraEventKind.STATUS_UPDATE)

        elif req_type == RequestType.PUT_SETTINGS:
            if proto_request.HasField("settings"):
                incoming = _parse_settings_from_proto(proto_request.settings)
                # Merge — push may omit unchanged fields (e.g. volume).
                merged = dataclasses.replace(
                    self._state.settings,
                    **{f: v for f, v in dataclasses.asdict(incoming).items() if v is not None},
                )
                self._update_state(settings=merged, kind=CameraEventKind.SETTINGS_UPDATE)

        elif req_type == RequestType.PUT_CONTROL:
            if proto_request.HasField("control"):
                control = _parse_control_from_proto(proto_request.control)
                self._update_state(control=control, kind=CameraEventKind.CONTROL_UPDATE)

        elif req_type == RequestType.PUT_PLAYBACK:
            if proto_request.HasField("playback"):
                pb = _parse_playback_from_proto(proto_request.playback)
                current_tracks = self._state.playback.available_tracks
                if current_tracks and not pb.available_tracks:
                    pb = dataclasses.replace(pb, available_tracks=current_tracks)
                self._update_state(playback=pb, kind=CameraEventKind.PLAYBACK_UPDATE)

        elif req_type == RequestType.PUT_WEBRTC_SERVICE_MESSAGE:
            if proto_request.HasField("webrtc"):
                self._handle_webrtc(proto_request.webrtc)

        elif req_type == RequestType.PUT_STING_STATUS:
            if proto_request.HasField("sting_status"):
                self._set_breathing(
                    _parse_sting_status(proto_request.sting_status, datetime.now(UTC))
                )

        elif proto_request.HasField("type"):
            _LOGGER.debug("Unhandled push request type: %s", RequestType.Name(req_type))

        else:
            # A type missing from nanit.proto reads as unset, and as the
            # default (PUT_STREAMING) if logged as is.
            _LOGGER.debug(
                "Unhandled push request of a type not in nanit.proto: %s",
                _unknown_request_type(proto_request),
            )

    # ------------------------------------------------------------------
    # Internal — connection change
    # ------------------------------------------------------------------

    def _on_connection_change(
        self,
        state: ConnectionState,
        transport: TransportKind,
        error: str | None,
    ) -> None:
        """Handle connection state transitions."""
        now = datetime.now(UTC)
        old_conn = self._state.connection

        new_conn = ConnectionInfo(
            state=state,
            transport=transport,
            last_seen=now if state == ConnectionState.CONNECTED else old_conn.last_seen,
            last_error=error,
            reconnect_attempts=(
                old_conn.reconnect_attempts + 1
                if state == ConnectionState.RECONNECTING
                else 0
                if state == ConnectionState.CONNECTED
                else old_conn.reconnect_attempts
            ),
        )

        self._state = dataclasses.replace(self._state, connection=new_conn)

        if state == ConnectionState.CONNECTED:
            self._connected_event.set()
        elif state in (ConnectionState.DISCONNECTED, ConnectionState.RECONNECTING):
            self._connected_event.clear()

        # CONNECTING fires once the transport has closed the previous socket,
        # so nothing sent on it can still be answered.
        if state in (
            ConnectionState.CONNECTING,
            ConnectionState.DISCONNECTED,
            ConnectionState.RECONNECTING,
        ):
            reason = (
                "Connection lost"
                if state == ConnectionState.DISCONNECTED
                else "Connection reconnecting"
            )
            self._pending.cancel_all(NanitTransportError(reason))
            # WebRTC sessions are left alone: they keep streaming without this
            # socket, and the camera's later messages for them (and our close)
            # go over the next one.

        self._notify_subscribers(CameraEventKind.CONNECTION_CHANGE)

        # After a successful reconnect, re-initialize the session.
        if (
            state == ConnectionState.CONNECTED
            and old_conn.reconnect_attempts > 0
            and not self._stopped
        ):
            self._cancel_reconnected_task()
            self._reconnected_task = asyncio.get_running_loop().create_task(
                self._async_on_reconnected()
            )

    async def _async_on_reconnected(self) -> None:
        """Re-initialize session after a successful reconnect.

        Requests full state from the camera and re-enables sensor push
        so that push-based data resumes after a connection drop.
        """
        _LOGGER.info("Re-initializing session after reconnect")
        self._session_init_pending = True
        try:
            await self._async_request_initial_state()
            await self._async_enable_sensor_push()
        except Exception:
            # This runs as a fire-and-forget task: anything escaping is an
            # "exception was never retrieved" log and an aborted re-init.
            # A request that triggers a failed nested reconnect raises
            # NanitCameraUnavailable (or auth/connection errors) past the
            # narrow excepts inside the helpers, so contain everything and
            # let the health check drive the next recovery attempt.
            _LOGGER.warning(
                "Session re-init after reconnect failed; retrying on next health check",
                exc_info=True,
            )
        else:
            self._session_init_pending = False

    # ------------------------------------------------------------------
    # Internal — state management
    # ------------------------------------------------------------------

    def _update_state(
        self,
        *,
        sensors: SensorState | None = None,
        settings: SettingsState | None = None,
        control: ControlState | None = None,
        status: StatusState | None = None,
        playback: PlaybackState | None = None,
        breathing: BreathingState | None = None,
        kind: CameraEventKind,
    ) -> None:
        """Apply a partial state update and notify subscribers."""
        replacements: dict[str, Any] = {}
        if sensors is not None:
            replacements["sensors"] = sensors
        if settings is not None:
            replacements["settings"] = settings
        if control is not None:
            replacements["control"] = control
        if status is not None:
            replacements["status"] = status
        if playback is not None:
            replacements["playback"] = playback
        if breathing is not None:
            replacements["breathing"] = breathing

        if replacements:
            self._state = dataclasses.replace(self._state, **replacements)

        self._notify_subscribers(kind)

    def _notify_subscribers(self, kind: CameraEventKind) -> None:
        """Fire all subscriber callbacks with the current state."""
        event = CameraEvent(kind=kind, state=self._state)
        for callback in self._subscribers:
            try:
                callback(event)
            except Exception:
                _LOGGER.exception("Error in camera event subscriber")

    # ------------------------------------------------------------------
    # Internal — request/response
    # ------------------------------------------------------------------

    async def _send_request(
        self,
        request_type: int,
        timeout: float = _DEFAULT_REQUEST_TIMEOUT,
        reconnect_on_failure: bool = True,
        **kwargs: Any,
    ) -> Any:
        """Send a protobuf request and await the correlated response.

        Includes automatic stale-connection detection and one transparent
        retry after inline reconnect so that commands succeed even when the
        server-side session has silently expired.
        """
        if self._stopped:
            # Fail fast: late callers (leaked timers, in-flight tasks) must
            # not wait out the connect timeout or trigger a reconnect.
            raise NanitCameraUnavailable(f"Camera {self._uid} is stopped")

        if not self._transport.connected:
            try:
                await asyncio.wait_for(self._connected_event.wait(), timeout=15.0)
            except TimeoutError:
                pass
            if self._stopped:
                raise NanitCameraUnavailable(f"Camera {self._uid} is stopped")

        for attempt in range(2):
            # Pre-send gate: if the connection has been idle longer than
            # the threshold, the server-side session is likely dead.
            # Reconnect proactively so the send goes over a fresh session.
            # This and the not-connected reconnect below ignore
            # reconnect_on_failure: a caller that must never reconnect
            # checks both conditions itself, with no await before the call.
            if (
                attempt == 0
                and self._transport.connected
                and self._transport.idle_seconds > _STALE_CONNECTION_THRESHOLD
            ):
                _LOGGER.warning(
                    "Connection idle for %.0fs, reconnecting before send",
                    self._transport.idle_seconds,
                )
                await self._async_reconnect()

            # Ensure we are connected before attempting to send.
            if not self._transport.connected:
                if attempt > 0:
                    raise NanitCameraUnavailable(
                        f"Camera {self._uid} not reachable after reconnect"
                    )
                _LOGGER.warning("Not connected to camera %s, reconnecting", self._uid)
                await self._async_reconnect()

            request_id = self._pending.next_id()
            data = build_request(request_id, request_type, **kwargs)
            future = self._pending.track(request_id, request_type)

            try:
                await self._transport.async_send(data)
            except NanitTransportError:
                _ = self._pending.resolve(request_id, Response())
                if attempt == 0 and reconnect_on_failure:
                    _LOGGER.warning("Send failed, reconnecting and retrying")
                    await self._async_reconnect(force=True)
                    continue
                raise

            try:
                return await asyncio.wait_for(future, timeout=timeout)
            except NanitTransportError:
                if attempt == 0 and reconnect_on_failure:
                    _LOGGER.warning(
                        "Request %s lost during transport drop, reconnecting and retrying",
                        RequestType.Name(request_type),
                    )
                    await self._async_reconnect(force=True)
                    continue
                raise
            except TimeoutError:
                _ = self._pending.resolve(request_id, Response())
                if attempt == 0 and reconnect_on_failure:
                    _LOGGER.warning(
                        "Request %s (id=%s) timed out after %.1fs, reconnecting and retrying",
                        RequestType.Name(request_type),
                        request_id,
                        timeout,
                    )
                    await self._async_reconnect(force=True)
                    continue
                raise NanitRequestTimeout(
                    RequestType.Name(request_type), request_id, timeout
                ) from None

        # Should never be reached — the loop always returns or raises.
        raise NanitCameraUnavailable(f"Camera {self._uid} request failed")

    # ------------------------------------------------------------------
    # Internal — initial state + sensor push
    # ------------------------------------------------------------------

    async def _async_request_initial_state(self) -> None:
        """Request full state from camera after connecting."""
        try:
            await self.async_get_status()
        except (NanitRequestTimeout, NanitTransportError) as err:
            _LOGGER.warning("Initial GET_STATUS failed: %s", err)

        try:
            await self.async_get_settings()
        except (NanitRequestTimeout, NanitTransportError) as err:
            _LOGGER.warning("Initial GET_SETTINGS failed: %s", err)

        try:
            await self.async_get_sensor_data()
        except (NanitRequestTimeout, NanitTransportError) as err:
            _LOGGER.warning("Initial GET_SENSOR_DATA failed: %s", err)

        try:
            await self.async_get_control()
        except (NanitRequestTimeout, NanitTransportError) as err:
            _LOGGER.warning("Initial GET_CONTROL failed: %s", err)

        try:
            await self.async_get_playback()
        except (NanitRequestTimeout, NanitTransportError) as err:
            _LOGGER.warning("Initial GET_PLAYBACK failed: %s", err)

        try:
            await self.async_get_soundtracks()
        except (NanitRequestTimeout, NanitTransportError) as err:
            _LOGGER.warning("Initial GET_SOUNDTRACKS failed: %s", err)

        self._start_sting_status_request()

    async def _async_enable_sensor_push(self) -> None:
        """Send PUT_CONTROL to enable sensor data push from camera."""
        transfer = ControlSensorDataTransfer(
            sound=True,
            motion=True,
            temperature=True,
            humidity=True,
            light=True,
            night=True,
        )
        proto_control = Control(sensor_data_transfer=transfer)
        try:
            await self._send_request(
                RequestType.PUT_CONTROL,
                control=proto_control,
            )
        except (NanitRequestTimeout, NanitTransportError) as err:
            _LOGGER.warning("Enable sensor push failed: %s", err)

    # ------------------------------------------------------------------
    # Internal — local probe
    # ------------------------------------------------------------------

    def _start_local_probe(self) -> None:
        """Start background task to probe for local connectivity."""
        self._cancel_local_probe()
        self._local_probe_task = asyncio.get_running_loop().create_task(self._local_probe_loop())

    def _cancel_local_probe(self) -> None:
        """Cancel the local probe task if running."""
        if self._local_probe_task is not None and not self._local_probe_task.done():
            self._local_probe_task.cancel()
        self._local_probe_task = None

    # ------------------------------------------------------------------
    # Internal — inline reconnect
    # ------------------------------------------------------------------

    async def _async_reconnect(self, *, force: bool = False) -> None:
        """Await one shared inline reconnect for all concurrent callers."""
        active = self._inline_reconnect_task
        current = asyncio.current_task()
        if active is not None and not active.done():
            # Re-initialization can issue a request from inside the reconnect
            # task. It must not await itself; outside callers await its result.
            if active is current:
                return
            await self._await_inline_reconnect(active)
            return

        task = asyncio.create_task(
            self._perform_reconnect(force=force),
            name=f"nanit_inline_reconnect_{self._uid}",
        )
        # The caller that started it can be cancelled (a re-init replaced by
        # the next one) and leave nobody to read its result.
        task.add_done_callback(self._retrieve_inline_reconnect_result)
        self._inline_reconnect_task = task
        try:
            await self._await_inline_reconnect(task)
        finally:
            if self._inline_reconnect_task is task and task.done():
                self._inline_reconnect_task = None

    def _retrieve_inline_reconnect_result(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        err = task.exception()
        if err is not None:
            _LOGGER.debug("Inline reconnect of camera %s failed: %s", self._uid, err)

    async def _await_inline_reconnect(self, task: asyncio.Task[None]) -> None:
        """Await the shared reconnect; a stop that cancels it is not our cancellation."""
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            current = asyncio.current_task()
            if (
                self._stopped
                and task.cancelled()
                and current is not None
                and not current.cancelling()
            ):
                raise NanitCameraUnavailable(f"Camera {self._uid} is stopped") from None
            raise

    async def _perform_reconnect(self, *, force: bool = False) -> None:
        """Close and re-establish the WebSocket connection inline.

        Used by ``_send_request`` to transparently recover from stale or
        broken connections without surfacing errors to the caller.

        A lock prevents concurrent reconnects, and a freshness guard skips
        opportunistic reconnects if another caller just completed one. Request
        failures pass ``force=True`` because a recent frame does not prove that
        the timed-out request path is still usable. A forced reconnect while
        the transport's own loop is already reconnecting waits up to 15 s for
        that loop instead, so it doesn't cut the loop's backoff short.

        The ``locked()`` pre-check prevents a deadlock that occurs when
        ``_async_enable_sensor_push`` (called at the end of this method)
        triggers ``_send_request``, which on timeout attempts to call
        ``_async_reconnect`` again.  ``asyncio.Lock`` is non-reentrant,
        so the nested acquire would block forever.  Skipping is safe:
        a reconnect is already in progress, so the caller can proceed
        with the current connection and let the retry logic handle any
        remaining failures.
        """
        if self._stopped:
            # A stopped camera must stay stopped: reconnecting here would
            # resurrect the WebSocket and background loops with nothing left
            # to ever tear them down (e.g. a leaked keepalive firing after a
            # config-entry reload).
            _LOGGER.debug("Camera %s is stopped — skipping inline reconnect", self._uid)
            return

        if (
            force
            and getattr(self._transport, "reconnecting", False) is True
            and not self._connected_event.is_set()
        ):
            # The transport's loop is already reconnecting, maybe backing off
            # from a peer that accepts each socket and drops it. Connecting
            # inline would cancel that backoff, and the re-init after each
            # connect would do it again, so wait for the loop instead.
            _LOGGER.debug("Camera %s transport is reconnecting, waiting for it", self._uid)
            try:
                await asyncio.wait_for(self._connected_event.wait(), timeout=15.0)
            except TimeoutError:
                pass
            return

        if self._reconnect_lock.locked():
            _LOGGER.debug("Reconnect already in progress, skipping")
            return

        async with self._reconnect_lock:
            # Re-check: async_stop may have run while awaiting the lock.
            if self._stopped:
                return
            # Skip if another caller already reconnected.
            if (
                not force
                and self._transport.connected
                and self._transport.idle_seconds < _FRESH_CONNECTION_WINDOW
            ):
                _LOGGER.debug(
                    "Skipping reconnect — connection is fresh (idle %.1fs)",
                    self._transport.idle_seconds,
                )
                return

            _LOGGER.info("Reconnecting camera %s inline", self._uid)
            self._cancel_local_probe()
            self._cancel_token_refresh()

            try:
                await self._async_connect_inline()
                await self._async_enable_sensor_push()

                # Restart sensor polling after reconnect.
                self._start_sensor_poll()
                self._start_playback_poll()
            finally:
                # Also after a failed attempt: the transport's own reconnect
                # loop recovers the socket, and nothing else restarts these.
                if not self._stopped:
                    if self._transport.transport_kind == TransportKind.CLOUD and self._local_ip:
                        self._start_local_probe()
                    self._start_token_refresh()

    async def _async_connect_inline(self) -> None:
        """Connect for ``_perform_reconnect``, local first when preferred."""
        connected = False
        try:
            if self._prefer_local and self._local_ip:
                try:
                    token = await self._token_manager.async_get_access_token()
                    await self._transport.async_connect_local(self._local_ip, token)
                    connected = True
                except (NanitConnectionError, NanitTransportError) as err:
                    _LOGGER.info(
                        "Local reconnect to %s failed (%s), trying cloud",
                        self._local_ip,
                        err,
                    )

            if not connected:
                try:
                    token = await self._token_manager.async_get_access_token()
                    await self._transport.async_connect_cloud(self._uid, token)
                except (NanitConnectionError, NanitTransportError) as err:
                    raise NanitCameraUnavailable(f"Cannot reach camera {self._uid}: {err}") from err
        except Exception:
            # The inline connect attempt cancelled the transport's backoff
            # reconnect loop; restore it so recovery continues in the
            # background even though this caller fails.
            self._transport.schedule_reconnect()
            raise

    def _start_token_refresh(self) -> None:
        self._cancel_token_refresh()
        self._token_refresh_task = asyncio.get_running_loop().create_task(
            self._token_refresh_loop()
        )

    def _cancel_token_refresh(self) -> None:
        if self._token_refresh_task is not None and not self._token_refresh_task.done():
            self._token_refresh_task.cancel()
        self._token_refresh_task = None

    def _cancel_reconnected_task(self) -> None:
        if self._reconnected_task is not None and not self._reconnected_task.done():
            self._reconnected_task.cancel()
        self._reconnected_task = None

    def _cancel_inline_reconnect(self) -> None:
        task = self._inline_reconnect_task
        if task is not None and not task.done() and task is not asyncio.current_task():
            task.cancel()
        self._inline_reconnect_task = None

    async def _token_refresh_loop(self) -> None:
        try:
            while not self._stopped:
                sleep_for = max(self._token_manager.expires_in - 300.0, 60.0)
                await asyncio.sleep(sleep_for)
                if self._stopped or not self._transport.connected:
                    continue
                # Another path (e.g. a stream URL request) may have refreshed
                # the token while we slept — skip the reconnect and re-derive
                # the sleep from the fresh expiry.
                if self._token_manager.expires_in > 330.0:
                    continue
                # Refresh FIRST (with enough headroom to actually trigger a
                # refresh), then reconnect once so the new socket carries the
                # fresh token. Relying on the reconnect's own token fetch
                # (min_ttl=60) reconnected with the OLD token here, churning
                # one reconnect per minute until the final minute before
                # expiry — which also meant the real refresh always ran with
                # zero retry runway, so one transient failure at that moment
                # cascaded into a spurious reauth.
                _LOGGER.info("Pre-emptive token refresh before expiry")
                try:
                    await self._token_manager.async_get_access_token(min_ttl=_TOKEN_REFRESH_MIN_TTL)
                except NanitConnectionError as err:
                    # Transient — the current token is still valid for a few
                    # minutes. Retry shortly instead of bouncing the socket.
                    _LOGGER.warning("Pre-emptive token refresh failed, retrying soon: %s", err)
                    await asyncio.sleep(60.0)
                    continue
                except NanitAuthError as err:
                    # Genuine rejection: nothing this loop can do. The next
                    # consumer-facing token fetch surfaces the reauth.
                    _LOGGER.error("Token refresh rejected, reauthentication required: %s", err)
                    return
                try:
                    await self._transport.async_force_reconnect()
                except Exception:
                    _LOGGER.debug("Pre-emptive reconnect trigger failed", exc_info=True)
        except asyncio.CancelledError:
            return

    # ------------------------------------------------------------------
    # Internal — session health check
    # ------------------------------------------------------------------

    def _start_health_check(self) -> None:
        """Start the periodic session health-check task."""
        self._cancel_health_check()
        self._health_check_task = asyncio.get_running_loop().create_task(self._health_check_loop())

    def _cancel_health_check(self) -> None:
        """Cancel the health-check task if running."""
        if self._health_check_task is not None and not self._health_check_task.done():
            self._health_check_task.cancel()
        self._health_check_task = None

    async def _health_check_loop(self) -> None:
        """Periodically verify the session is responsive.

        Sends a lightweight GET_STATUS every ``_HEALTH_CHECK_INTERVAL``
        seconds. If the session is stale, ``_send_request`` will detect it
        (via the staleness gate or timeout-retry) and reconnect
        transparently.  This keeps the session warm so that user-initiated
        commands succeed immediately even after long idle periods.

        A tick also finishes a session re-init that failed while the
        socket stayed up (running it in place of the probe), so a failed
        ``_async_on_reconnected`` is retried here rather than waiting for
        the next actual drop.
        """
        try:
            while not self._stopped:
                await asyncio.sleep(_HEALTH_CHECK_INTERVAL)
                if self._stopped:
                    continue
                if not self._transport.connected:
                    # Watchdog: if the transport is disconnected and no
                    # reconnect loop is driving recovery (e.g. after a failed
                    # inline reconnect), restore one. Idempotent.
                    self._transport.schedule_reconnect()
                    continue
                if self._session_init_pending and (
                    self._reconnected_task is None or self._reconnected_task.done()
                ):
                    # A post-reconnect re-init failed while the socket stayed
                    # up. Nothing else retries it in that case (the log above
                    # promises this loop will), and without it sensor push
                    # stays disabled: motion and sound degrade to the slow
                    # poll until the next actual drop. Finish it here.
                    await self._async_on_reconnected()
                    continue
                try:
                    await self.async_get_status()
                except (
                    NanitRequestTimeout,
                    NanitTransportError,
                    NanitCameraUnavailable,
                ):
                    _LOGGER.info("Session health check failed — reconnect triggered")
                except Exception:
                    _LOGGER.debug("Health check error", exc_info=True)
        except asyncio.CancelledError:
            return

    # ------------------------------------------------------------------
    # Internal — periodic sensor polling
    # ------------------------------------------------------------------

    def _start_sensor_poll(self) -> None:
        """Start the periodic sensor-poll task.

        Some sensor types (notably LIGHT / illuminance) are not pushed by
        the camera firmware despite enabling sensor push via PUT_CONTROL.
        This loop issues GET_SENSOR_DATA periodically so those values stay
        up-to-date.
        """
        self._cancel_sensor_poll()
        self._sensor_poll_task = asyncio.get_running_loop().create_task(self._sensor_poll_loop())

    def _cancel_sensor_poll(self) -> None:
        """Cancel the sensor-poll task if running."""
        if self._sensor_poll_task is not None and not self._sensor_poll_task.done():
            self._sensor_poll_task.cancel()
        self._sensor_poll_task = None

    async def _sensor_poll_loop(self) -> None:
        """Periodically request sensor data from the camera.

        The Nanit camera pushes temperature and humidity via
        PUT_SENSOR_DATA, but does not push light (illuminance) values.
        This loop compensates by explicitly requesting all sensor data
        every ``_sensor_poll_interval`` seconds.
        """
        try:
            while not self._stopped:
                await asyncio.sleep(self._sensor_poll_interval)
                if self._stopped or not self._transport.connected:
                    continue
                try:
                    await self.async_get_sensor_data(reconnect_on_failure=False)
                except (
                    NanitRequestTimeout,
                    NanitTransportError,
                    NanitCameraUnavailable,
                ):
                    _LOGGER.debug("Sensor poll failed — will retry next cycle")
                except Exception:
                    _LOGGER.debug("Sensor poll error", exc_info=True)
        except asyncio.CancelledError:
            return

    def _start_playback_poll(self) -> None:
        """Start periodic playback state polling."""
        self._cancel_playback_poll()
        self._playback_poll_task = asyncio.get_running_loop().create_task(
            self._playback_poll_loop()
        )

    def _cancel_playback_poll(self) -> None:
        """Cancel the playback poll task if running."""
        if self._playback_poll_task is not None and not self._playback_poll_task.done():
            self._playback_poll_task.cancel()
        self._playback_poll_task = None

    async def _playback_poll_loop(self) -> None:
        """Periodically poll GET_PLAYBACK for external state changes.

        The Nanit camera does not push playback state changes over
        WebSocket, so we must poll to detect when the user starts or
        stops playback from the Nanit app.
        """
        try:
            while not self._stopped:
                await asyncio.sleep(_DEFAULT_PLAYBACK_POLL_INTERVAL)
                if self._stopped or not self._transport.connected:
                    continue
                try:
                    await self.async_get_playback(reconnect_on_failure=False)
                except (
                    NanitRequestTimeout,
                    NanitTransportError,
                    NanitCameraUnavailable,
                ):
                    _LOGGER.debug("Playback poll failed — will retry next cycle")
                except Exception:
                    _LOGGER.debug("Playback poll error", exc_info=True)
        except asyncio.CancelledError:
            return

    def _start_sting_status_request(self) -> None:
        """Ask for the breathing status in the background, without blocking setup."""
        self._cancel_sting_status_request()
        self._sting_status_task = asyncio.get_running_loop().create_task(
            self._request_sting_status()
        )

    def _cancel_sting_status_request(self) -> None:
        """Cancel the breathing status request if running."""
        if self._sting_status_task is not None and not self._sting_status_task.done():
            self._sting_status_task.cancel()
        self._sting_status_task = None

    async def _request_sting_status(self) -> None:
        """Get a breathing session that was already running when we connected.

        Pushes alone would show it within seconds anyway, so a camera that
        doesn't answer (no Breathing Wear, older firmware) is only logged:
        no retry, and never a reconnect, which would interrupt the stream.
        """
        try:
            # reconnect_on_failure=False doesn't cover _send_request's
            # not-connected and idle reconnects. These checks do, as long as
            # no await comes between them and the send.
            if (
                self._stopped
                or not self._transport.connected
                or self._transport.idle_seconds > _STALE_CONNECTION_THRESHOLD
            ):
                return
            await self.async_get_sting_status(reconnect_on_failure=False)
        except asyncio.CancelledError:
            return
        except (NanitRequestTimeout, NanitTransportError, NanitCameraUnavailable) as err:
            _LOGGER.debug("GET_STING_STATUS failed: %s", err)
        except Exception:
            _LOGGER.debug("GET_STING_STATUS error", exc_info=True)

    def _start_track_lookup(self) -> None:
        """Start the track lookup task."""
        self._cancel_track_lookup()
        self._track_lookup_task = asyncio.get_running_loop().create_task(self._track_lookup())

    def _cancel_track_lookup(self) -> None:
        """Cancel the track lookup if running."""
        if self._track_lookup_task is not None and not self._track_lookup_task.done():
            self._track_lookup_task.cancel()
        self._track_lookup_task = None

    async def _track_lookup(self) -> None:
        """Ask the camera which track a start without one resumed.

        Replies from before the camera started are skipped so they can't flip it to idle.
        """
        try:
            for delay in _TRACK_LOOKUP_DELAYS:
                if delay:
                    await asyncio.sleep(delay)
                if self._stopped or not self._transport.connected:
                    return
                resp = await self._send_request(
                    RequestType.GET_PLAYBACK,
                    reconnect_on_failure=False,
                )
                reported = _parse_playback(resp)
                if reported.playing and reported.current_track:
                    current = self._state.playback
                    updated = dataclasses.replace(
                        current, playing=True, current_track=reported.current_track
                    )
                    if updated != current:
                        self._update_state(playback=updated, kind=CameraEventKind.PLAYBACK_UPDATE)
                    return
        except (NanitRequestTimeout, NanitTransportError, NanitCameraUnavailable):
            _LOGGER.debug("Track lookup after playback start failed — leaving it to the poll")
        except Exception:
            _LOGGER.debug("Track lookup error", exc_info=True)

    # ------------------------------------------------------------------
    # Internal — local probe
    # ------------------------------------------------------------------

    async def _local_probe_loop(self) -> None:
        """Periodically check if local camera is reachable and promote."""
        try:
            while not self._stopped:
                await asyncio.sleep(_LOCAL_PROBE_INTERVAL)
                if self._stopped:
                    return
                if self._transport.transport_kind == TransportKind.LOCAL:
                    # Already on local — stop probing.
                    return
                if not self._local_ip:
                    return

                try:
                    _LOGGER.debug("Probing local camera at %s", self._local_ip)
                    token = await self._token_manager.async_get_access_token()
                    # Create a temporary transport to test local.
                    probe = WsTransport(
                        self._session,
                        lambda _data: None,
                        lambda _s, _t, _e: None,
                    )
                    try:
                        await asyncio.wait_for(
                            probe.async_connect_local(self._local_ip, token),
                            timeout=5.0,
                        )
                    except (TimeoutError, NanitConnectionError, NanitTransportError):
                        _LOGGER.debug("Local probe failed, staying on cloud")
                        continue
                    finally:
                        await probe.async_close()

                    _LOGGER.info("Local camera reachable, promoting from cloud to local")
                    # Fail (not cancel) in-flight requests: a bare cancel would
                    # raise CancelledError inside the periodic poll loops and
                    # terminate them permanently.
                    self._pending.cancel_all(NanitTransportError("Switching to local transport"))
                    try:
                        await self._transport.async_connect_local(self._local_ip, token)
                    except (NanitConnectionError, NanitTransportError) as err:
                        _LOGGER.info(
                            "Local promotion to %s failed (%s), restoring cloud",
                            self._local_ip,
                            err,
                        )
                        token = await self._token_manager.async_get_access_token()
                        await self._transport.async_connect_cloud(self._uid, token)
                        await self._async_enable_sensor_push()
                        continue
                    await self._async_request_initial_state()
                    await self._async_enable_sensor_push()
                    return  # Stop probing — now on local.

                except Exception as err:
                    _LOGGER.debug("Local probe error: %s", err)

        except asyncio.CancelledError:
            return
