"""Ask Home Assistant's built-in go2rtc what it can play and who is watching.

go2rtc before 1.10.0 panics on the Nanit cloud stream (AlexxIT/go2rtc#2061),
which takes WebRTC down for every camera. From 1.10.0 on it plays it.

This reads the go2rtc integration's runtime data and helpers, which are Home
Assistant internals, so anything unexpected counts as a go2rtc that can't.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from functools import partial
from http import HTTPStatus
from typing import Any

from aiohttp import ClientError, ClientSession, ClientTimeout, UnixConnector
from awesomeversion import AwesomeVersion, AwesomeVersionException
from homeassistant.components.camera import Camera
from homeassistant.components.camera.webrtc import (
    CameraWebRTCProvider,
    WebRTCAnswer,
    WebRTCError,
    WebRTCMessage,
    WebRTCSendMessage,
)
from homeassistant.components.stream import Orientation
from homeassistant.const import __version__ as HA_VERSION  # noqa: N812
from homeassistant.core import HomeAssistant, callback
from yarl import URL

from .const import DOMAIN
from .log_redaction import redact_stream_token

_LOGGER = logging.getLogger(__name__)

GO2RTC_DOMAIN = "go2rtc"
# The first release that plays the Nanit cloud stream.
_MIN_GO2RTC = "1.10.0"
# Viewers are moved to a new source by sending their session an error. The
# frontend before 2026.12 shows that error instead of starting over, and
# 2026.12.1 is the first release that also comes with go2rtc 1.10.0.
_MIN_HA = "2026.12.1"
_TIMEOUT = ClientTimeout(total=5)
# hass.data key for the answer, kept for the whole run: Home Assistant doesn't
# replace the go2rtc it started.
_PLAYS_CLOUD = f"{DOMAIN}_go2rtc_plays_cloud"

WEBRTC_ERROR_MOVED = "nanit_webrtc_moved"


def _redacted(message: WebRTCMessage) -> WebRTCMessage:
    """Mask the token in an error. go2rtc passes on what ffmpeg printed, URL included."""
    if isinstance(message, WebRTCError):
        return WebRTCError(message.code, redact_stream_token(message.message))
    return message


@dataclass(slots=True, eq=False)
class ViewerSession:
    """A WebRTC view opened through go2rtc, and the source it was given."""

    send_message: WebRTCSendMessage
    # The task handling the offer. go2rtc's provider reads the source in it.
    offer_task: asyncio.Task[Any] | None
    # None until the source was read. The source carries the token.
    route: str | None = None
    source: str | None = field(default=None, repr=False)
    # Until then an unregister leaves the player waiting for nothing.
    answered: bool = False
    # The camera slept under it, and go2rtc can take a minute to try it again.
    woken: bool = False


class _NotingProvider:
    """A wrapped provider that keeps the tasks inside a call to it in ``tasks``.

    A call can read the source long after it began, by when the camera may
    have moved to the cloud or been rotated. stream_source() looks the task up
    before it gives out the cloud URL. A task that the provider starts itself
    is not covered.

    Everything not named here goes to the provider itself.
    """

    def __init__(
        self, provider: CameraWebRTCProvider, tasks: set[asyncio.Task[Any] | None]
    ) -> None:
        """Wrap ``provider``."""
        self.provider = provider
        self.tasks = tasks

    def __getattr__(self, name: str) -> Any:
        """Hand out the provider's own attribute, with its coroutines noted."""
        attribute = getattr(self.provider, name)
        if not inspect.iscoroutinefunction(attribute):
            return attribute
        return partial(self._async_call, attribute)

    async def _async_call(self, method: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            return await method(*args, **kwargs)
        finally:
            self.tasks.discard(task)


class TrackedProvider(_NotingProvider):
    """Home Assistant's go2rtc provider, keeping track of one camera's viewers.

    Unregistering a camera closes only Home Assistant's connection to go2rtc.
    go2rtc keeps sending the old stream and the browser is told nothing, so a
    viewer stays on a source that may be gone. Nor does go2rtc list every
    viewer: when an offer adds the source again, those before it are left out.
    """

    def __init__(
        self,
        provider: CameraWebRTCProvider,
        tasks: set[asyncio.Task[Any] | None],
        sessions: dict[str, ViewerSession] | None = None,
    ) -> None:
        """Wrap ``provider``, taking over the views opened through an earlier one."""
        super().__init__(provider, tasks)
        self.sessions: dict[str, ViewerSession] = {} if sessions is None else sessions
        # A register or unregister failed, so a Preload may be off or on an
        # old source. Home Assistant only logs that when it ran the step. The
        # camera then has go2rtc registered again later, on either route.
        self.failed = False

    async def async_register_camera(self, camera: Camera) -> None:
        """Register the camera, and remember if that failed."""
        await self._async_step(self.provider.async_register_camera, camera)

    async def async_unregister_camera(self, camera: Camera) -> None:
        """Unregister the camera, and remember if that failed."""
        await self._async_step(self.provider.async_unregister_camera, camera)

    async def _async_step(
        self, step: Callable[[Camera], Coroutine[Any, Any, None]], camera: Camera
    ) -> None:
        try:
            await self._async_call(step, camera)
        except Exception:
            self.failed = True
            raise

    async def async_handle_async_webrtc_offer(
        self,
        camera: Camera,
        offer_sdp: str,
        session_id: str,
        send_message: WebRTCSendMessage,
    ) -> None:
        """Pass the offer on, and remember the view until it closes or fails."""
        session = ViewerSession(send_message, asyncio.current_task())
        self.sessions[session_id] = session

        @callback
        def send(message: WebRTCMessage) -> None:
            if self.sessions.get(session_id) is not session:
                # Closed, or told already. One error is all a player needs.
                return
            if isinstance(message, WebRTCError):
                del self.sessions[session_id]
            elif isinstance(message, WebRTCAnswer):
                session.answered = True
            send_message(_redacted(message))

        try:
            offer = self.provider.async_handle_async_webrtc_offer
            await self._async_call(offer, camera, offer_sdp, session_id, send)
        except BaseException:
            self.sessions.pop(session_id, None)
            raise
        finally:
            session.offer_task = None
        if self.sessions.get(session_id) is not session:
            # Home Assistant 2026.12.1 opens the session only after it read the
            # source, so a close before that found nothing to close.
            self.provider.async_close_session(session_id)

    @callback
    def async_close_session(self, session_id: str) -> None:
        """Forget the view and close its session."""
        self.sessions.pop(session_id, None)
        self.provider.async_close_session(session_id)

    @callback
    def async_note_source(self, route: str, source: str) -> bool:
        """Remember the source given to the view whose offer reads it, if one does."""
        task = asyncio.current_task()
        for session in self.sessions.values():
            if session.offer_task is not None and session.offer_task is task:
                session.route, session.source = route, source
                return True
        return False

    def viewers(self, route: str) -> int:
        """Return how many views were given ``route``'s stream."""
        return sum(session.route == route for session in self.sessions.values())

    @callback
    def async_tell(self, moved: Callable[[ViewerSession], bool]) -> None:
        """Send each view that ``moved`` an error, so its player starts over."""
        for session_id, session in list(self.sessions.items()):
            if not moved(session) or self.sessions.pop(session_id, None) is None:
                continue
            _LOGGER.debug("Telling WebRTC session %s to start over", session_id)
            try:
                session.send_message(WebRTCError(WEBRTC_ERROR_MOVED, "The stream has moved"))
            except Exception as err:  # noqa: BLE001
                # One gone viewer must not keep the others or the route waiting.
                _LOGGER.debug(
                    "Could not tell WebRTC session %s: %s", session_id, type(err).__name__
                )


class LocalOnlyProvider(_NotingProvider):
    """A provider that must not be given the cloud URL."""

    async def async_handle_async_webrtc_offer(
        self, camera: Camera, offer_sdp: str, session_id: str, send_message: WebRTCSendMessage
    ) -> None:
        """Pass the offer on, with the local URL's secret masked in an error."""

        @callback
        def send(message: WebRTCMessage) -> None:
            send_message(_redacted(message))

        offer = self.provider.async_handle_async_webrtc_offer
        await self._async_call(offer, camera, offer_sdp, session_id, send)


def _managed_go2rtc(hass: HomeAssistant) -> tuple[str, ClientSession] | None:
    """Return the URL and session of the go2rtc Home Assistant runs itself.

    A user's own server is left out, also on this host: the cloud URL carries
    the account's access token, and that server's API may be open to others.
    """
    config = hass.data.get(GO2RTC_DOMAIN)
    url, session = getattr(config, "url", None), getattr(config, "session", None)
    if not isinstance(url, str) or session is None:
        return None
    try:
        from homeassistant.components.go2rtc.const import HA_MANAGED_URL
    except ImportError:
        return None
    if url != HA_MANAGED_URL or not isinstance(getattr(session, "connector", None), UnixConnector):
        # The connector tells a user's server at that same URL apart, since
        # Home Assistant reaches only its own over a socket file.
        return None
    return url, session


async def _async_get(session: ClientSession, url: URL) -> dict[str, Any] | None:
    """Return the JSON object at ``url``, or None if it can't be read.

    Something go2rtc doesn't have (a 404) is an empty object.
    """
    try:
        async with session.get(url, timeout=_TIMEOUT) as response:
            if response.status == HTTPStatus.NOT_FOUND:
                return {}
            response.raise_for_status()
            data = await response.json(content_type=None)
    except (TimeoutError, ClientError, ValueError, RuntimeError) as err:
        # The type only: the answer and the errors can carry a source URL.
        _LOGGER.debug("Could not read go2rtc's %s: %s", url.path, type(err).__name__)
        return None
    return data if isinstance(data, dict) else None


async def async_go2rtc_plays_cloud(hass: HomeAssistant) -> bool:
    """Return whether Home Assistant's own go2rtc can play the cloud stream.

    An answer is kept for the run. A failed read is not, so it is asked again.
    """
    if (go2rtc := _managed_go2rtc(hass)) is None:
        return False
    known = hass.data.get(_PLAYS_CLOUD)
    if isinstance(known, bool):
        return known
    try:
        if AwesomeVersion(HA_VERSION) < _MIN_HA:
            return False
    except AwesomeVersionException:
        return False
    url, session = go2rtc
    info = await _async_get(session, URL(url).with_path("/api"))
    version = info.get("version") if info is not None else None
    if not isinstance(version, str):
        return False
    try:
        plays = AwesomeVersion(version) >= _MIN_GO2RTC
    except AwesomeVersionException:
        return False
    hass.data[_PLAYS_CLOUD] = plays
    return plays


async def async_go2rtc_preloads(hass: HomeAssistant, camera: Camera) -> bool:
    """Return whether Home Assistant has go2rtc preload ``camera``.

    True if it can't be read, since a Preload has to be moved.
    """
    try:
        from homeassistant.components.camera.prefs import get_dynamic_camera_stream_settings

        settings = await get_dynamic_camera_stream_settings(hass, camera.entity_id)
        return bool(settings.preload_stream)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Could not read the camera's preload setting: %s", type(err).__name__)
        return True


async def async_go2rtc_rotates(hass: HomeAssistant, camera: Camera) -> bool:
    """Return whether go2rtc's provider will have ``camera``'s picture rotated by ffmpeg.

    It is the setting the provider reads right after the source, with nothing
    awaited in between. Home Assistant keeps it by entity ID, apart from the
    entity, so it can be ahead of a camera that is being removed, whose
    registry hook no longer runs (a reload with a call still waiting). False
    if it can't be read, as then the provider can't read it either.
    """
    try:
        from homeassistant.components.camera.prefs import get_dynamic_camera_stream_settings

        settings = await get_dynamic_camera_stream_settings(hass, camera.entity_id)
        return bool(settings.orientation != Orientation.NO_TRANSFORM)
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Could not read the camera's orientation: %s", type(err).__name__)
        return False


async def async_go2rtc_watched(hass: HomeAssistant, camera: Camera) -> bool | None:
    """Return whether anything reads ``camera`` from Home Assistant's go2rtc.

    A go2rtc Preload counts. It is also looked up by itself, since go2rtc
    leaves it out of the stream's readers once an offer adds the stream again.
    The same happens to viewers (see TrackedProvider). None if go2rtc doesn't say.
    """
    if (go2rtc := _managed_go2rtc(hass)) is None:
        return False
    try:
        from homeassistant.components.go2rtc.util import get_camera_identifier
    except ImportError:
        return False
    url, session = go2rtc
    identifier = get_camera_identifier(camera)
    data = await _async_get(session, URL(url).with_path("/api/streams").with_query(src=identifier))
    if data is None:
        return None
    if data.get("consumers"):
        return True
    preloads = await _async_get(session, URL(url).with_path("/api/preload"))
    return None if preloads is None else identifier in preloads
