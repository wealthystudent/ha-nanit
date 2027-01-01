"""Camera platform for Nanit."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import ipaddress
import logging
import shlex
import shutil
import time
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from functools import partial
from typing import TYPE_CHECKING, Any

from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.camera.const import DOMAIN as CAMERA_DOMAIN
from homeassistant.components.camera.const import PREF_ORIENTATION
from homeassistant.components.camera.webrtc import CameraWebRTCProvider
from homeassistant.components.ffmpeg import async_get_image as ffmpeg_get_image
from homeassistant.components.ffmpeg import get_ffmpeg_manager
from homeassistant.components.stream import Orientation
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback, async_get_current_platform
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util
from homeassistant.util.system_info import is_official_image

from aionanit import NanitCamera
from aionanit.camera import STREAM_LIMIT_STATUS
from aionanit.exceptions import NanitRequestTimeout, NanitTransportError
from aionanit.models import ConnectionState

from . import NanitConfigEntry
from .const import DOMAIN, ENTRY_CLOUD_PUSH, is_native_webrtc, is_read_only, is_stream_stills
from .coordinator import NanitPushCoordinator
from .entity import NanitEntity
from .go2rtc import (
    GO2RTC_DOMAIN,
    LocalOnlyProvider,
    TrackedProvider,
    ViewerSession,
    async_go2rtc_plays_cloud,
    async_go2rtc_preloads,
    async_go2rtc_rotates,
    async_go2rtc_watched,
)
from .hub import StreamStillInfo
from .local_stream import (
    ACK_TIMEOUT,
    BUSY_PUBLISH_WAIT,
    COOLDOWN,
    PUBLISH_WAIT,
    LocalStreamCamera,
)
from .log_redaction import async_attach_to_camera_stream
from .webrtc import NanitWebRTCProvider

if TYPE_CHECKING:
    from homeassistant.components.stream import Stream

PARALLEL_UPDATES = 0

_LOGGER = logging.getLogger(__name__)

_STREAM_START_ATTEMPTS = 3
_STREAM_RETRY_DELAY = 2.0
_STREAM_SOURCE_MAX_AGE = 45 * 60
# Nanit stops the camera's RTMPS push ~20 minutes after the last
# PUT_STREAMING; keepalives must land well inside that window.
_STREAM_KEEPALIVE_INTERVAL = 5 * 60
_STREAM_STOP_TIMEOUT = 5.0
# How long removal waits for a WebRTC provider refresh still running.
_PROVIDER_REFRESH_WAIT = 5.0
# A 403 this soon after our own cloud push was stopped may be the camera still
# winding it down, so the local request is sent once more after a short delay.
_STOP_SETTLE_WINDOW = 10.0
_STOP_SETTLE_DELAY = 2.0
# The camera ends a cloud push about 20 minutes after the last request that
# kept it going. Past that the record is forgotten rather than stopped, since
# the camera answers a stop for a push it isn't making very late. A declined
# keepalive for our own push counts as keeping it going (see _record_push),
# and the 5 minutes over 20 are margin on a lifetime that's only observed.
_CLOUD_PUSH_LIFETIME = 25 * 60.0
# The record is kept in the entry data so a restart can still stop the push
# (#206), with local streaming off too, since turning it on afterwards is when
# that push gets in the way. A renewal is written at most this often, so a
# watched cloud stream rewrites the entry about four times an hour. The cost is
# that a push renewed since the last write may be treated as older than it is
# after a restart.
_CLOUD_PUSH_PERSIST_INTERVAL = 15 * 60.0
# Unlike the cloud push, the camera's push to our receiver never ends on its
# own (it ran 12 hours with no reader in testing), holding one of its app
# slots. It is stopped once the receiver has had no reader for this long
# (past the stills retry delay, so the next grab still finds it running). A
# push that keeps going is checked again, twice as long apart each time, up to
# _LOCAL_IDLE_RECHECK_MAX. A stop by a URL we only derived (no record after an
# HA restart) is sent at most _DERIVED_STOP_ATTEMPTS times until a push URL
# is recorded again, in case the camera was given another address and the stop
# names nothing.
_LOCAL_IDLE_STOP_AFTER = 90.0
_LOCAL_IDLE_RECHECK_MAX = 30 * 60.0
_DERIVED_STOP_ATTEMPTS = 2
# A cooldown that ends while someone watches the cloud stream tries local in
# the background first (_async_local_trial), keeping the cooldown in force for
# up to this long so viewers stay on the cloud. Longer than a whole local start
# (two stops, two requests, the settle delay and the publish wait).
_LOCAL_TRIAL_HOLD = 40.0
# stream_source() waits at most this long for a trial, inside Home Assistant's
# 10 s limit on asking for a source, then goes on as if none were running.
_STREAM_SOURCE_TRIAL_WAIT = 8.0
_SNAPSHOT_CACHE_TTL = 60.0
_SNAPSHOT_PREFETCH_AGE = 30.0
# Stream stills (opt-in): when the cloud snapshot fails, a cached image older
# than this is replaced by one frame read from the live stream. Each grab asks
# the camera to stream. A cloud push then lasts ~20 minutes, and a local one
# until the idle stop 90 s after the grab. A read from Home Assistant's own
# stream while it already runs asks nothing of the camera, so then the cached
# image only has to be older than _SNAPSHOT_CACHE_TTL.
_STREAM_STILL_MAX_AGE = 10 * 60
# Wait at least this long after a grab ended before starting another, so a
# failing stream is not retried on every image request. The wait doubles with
# each failure in a row, up to _STREAM_STILL_RETRY_CAP, and resets on success.
_STREAM_STILL_RETRY_DELAY = 60.0
# Every failed ffmpeg attempt still sends PUT_STREAMING, and the camera then
# pushes for a while (~20 minutes on the cloud). A cap well past that lets a
# camera that never yields a still stop streaming for most of the time.
_STREAM_STILL_RETRY_CAP = 60 * 60
_STREAM_STILL_MAX_DOUBLINGS = 6
# Failures in a row before one warning is logged for the streak.
_STREAM_STILL_WARN_AFTER = 3
# ffmpeg gives up once a wait for data from the input lasts this long, as it
# should for a stream that is not being served yet. Any byte resets the timer,
# so a server that keeps sending control messages such as RTMP pings is not
# cut off. The local receiver's FLV endpoint sends nothing until the camera
# publishes, so a local push that starts later than this misses one grab and
# the next one reads it warm, since it lands before the idle stop. ha-ffmpeg's
# own 15s read timeout ends a read too, but its kill path logs a "Task
# exception was never retrieved" error with a traceback, so this stays well
# under it. Going lower ends a slow but working read early. A warm read takes
# about 5s in total.
_STREAM_STILL_STALL_TIMEOUT = 10.0
# Bound on the frame read. ffmpeg and then ha-ffmpeg stop a read themselves
# well before this, so it only guards against a call that never returns.
_STREAM_STILL_TIMEOUT = 20.0
# hass.data key for the shared, once-per-run check for the ffmpeg binary.
_FFMPEG_CHECK = f"{DOMAIN}_stream_still_ffmpeg_check"
# How soon a renewal is tried again when go2rtc doesn't say whether anyone watches,
# or when a viewer came while the source was dropped.
_RENEWAL_RETRY_DELAY = 60.0
# How long after an offer replaced the source go2rtc is registered again for a
# Preload on the old one. That makes a viewer still waiting for its answer start
# over, so this one gets it first.
_REPLACED_SOURCE_DELAY = 10.0
# Handed to Home Assistant while it picks a WebRTC provider for the cloud
# route. It only looks at the scheme, so there is no token in it.
_CLOUD_PICK_SOURCE = "rtmps://media-secured.nanit.com/nanit/"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NanitConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Nanit camera entities for all cameras on the account."""
    try:
        platform = async_get_current_platform()
    except RuntimeError:
        platform = None
    if platform is not None:
        platform.async_register_entity_service(
            "reset_stream",
            {},
            "async_reset_stream",
        )
    read_only = is_read_only(entry)
    local_stream = entry.runtime_data.local_stream
    if local_stream is not None:
        local_stream.prune_keys(set(entry.runtime_data.cameras))
    stream_stills = is_stream_stills(entry)
    stored = entry.data.get(ENTRY_CLOUD_PUSH)
    cloud_pushes = stored if isinstance(stored, Mapping) else {}
    if cloud_pushes:
        # A camera the hub will retry keeps its row for the reload that adds it.
        known = set(entry.runtime_data.cameras) | entry.runtime_data.hub.failed_camera_uids
        if set(cloud_pushes) - known:
            # A camera that left the account would keep its URL and token here.
            cloud_pushes = {uid: row for uid, row in cloud_pushes.items() if uid in known}
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, ENTRY_CLOUD_PUSH: cloud_pushes}
            )
    native_webrtc = is_native_webrtc(entry)
    entities = [
        NanitCameraEntity(
            cam_data.push_coordinator,
            cam_data.camera,
            read_only=read_only,
            local=(local_stream.camera(cam_data.camera.uid) if local_stream is not None else None),
            stream_stills=stream_stills,
            still_info=cam_data.stream_still,
            cloud_push=cloud_pushes.get(cam_data.camera.uid),
            native_webrtc=native_webrtc,
            camera_sleepers=entry.runtime_data.camera_sleepers,
            power_locks=entry.runtime_data.power_locks,
        )
        for cam_data in entry.runtime_data.cameras.values()
    ]
    # Run by the entry's stop handler while the camera sockets are still up.
    entry.runtime_data.push_stoppers = [entity.async_stop_pushes_on_shutdown for entity in entities]
    async_add_entities(entities)


class NanitCameraEntity(NanitEntity, Camera):
    """Nanit camera entity — stream via RTMPS, snapshots from cloud."""

    _attr_translation_key = "camera"
    _attr_entity_registry_enabled_default = True
    _attr_supported_features = CameraEntityFeature.ON_OFF | CameraEntityFeature.STREAM

    def __init__(
        self,
        coordinator: NanitPushCoordinator,
        camera: NanitCamera,
        *,
        read_only: bool = False,
        local: LocalStreamCamera | None = None,
        stream_stills: bool = False,
        still_info: StreamStillInfo | None = None,
        cloud_push: object = None,
        native_webrtc: bool = False,
        camera_sleepers: dict[str, Callable[[], Coroutine[Any, Any, None]]] | None = None,
        power_locks: dict[str, asyncio.Lock] | None = None,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        Camera.__init__(self)
        self._camera = camera
        # The entry's map the power switch sleeps cameras through. This
        # entity's turn_off is in it while the entity is added (#286).
        self._camera_sleepers = camera_sleepers
        # Shared with the power switch, so power commands run one at a time (#292).
        self._power_lock = (
            asyncio.Lock()
            if power_locks is None
            else power_locks.setdefault(camera.uid, asyncio.Lock())
        )
        # Local streaming (#175). When set and active, the camera pushes to
        # the receiver and stream_source() returns its loopback FLV URL.
        self._local = local
        self._cancel_local_cooldown_timer: CALLBACK_TYPE | None = None
        self._local_fallback_task: asyncio.Task[None] | None = None
        self._local_trial_task: asyncio.Task[None] | None = None
        self._attach_local()
        if local is not None:
            local.channel.accepting = local.active and self.is_on
        # Read-only mode: no ON_OFF, so Home Assistant never offers to put
        # the camera to sleep; turn_on/turn_off also refuse if called anyway.
        self._read_only = read_only
        if read_only:
            self._attr_supported_features = CameraEntityFeature.STREAM
        self._prev_is_on: bool | None = None
        self._prev_conn_state: ConnectionState | None = None
        self._attr_unique_id = f"{camera.uid}_camera"
        self._cached_snapshot: bytes | None = None
        self._cached_snapshot_at: float = 0.0
        self._cached_stream_source: str | None = None
        self._stream_source_started_at: float = 0.0
        self._cancel_stream_expiry_timer: CALLBACK_TYPE | None = None
        self._cancel_stream_keepalive_timer: CALLBACK_TYPE | None = None
        self._stream_refresh_task: asyncio.Task[None] | None = None
        self._stream_keepalive_task: asyncio.Task[bool] | None = None
        # The push the camera last accepted from this entity, cloud or local.
        # A STOPPED only ends a push it names, so these are kept to stop our
        # own push before switching targets and on removal (#190).
        self._cloud_push_url: str | None = None
        self._local_push_url: str | None = None
        self._cloud_push_generation = 0
        self._cloud_push_at = 0.0
        self._cloud_stop_task: asyncio.Task[None] | None = None
        self._cancel_local_idle_timer: CALLBACK_TYPE | None = None
        self._local_stop_task: asyncio.Task[None] | None = None
        self._removed = False
        # Set for good once Home Assistant stops and our pushes were stopped.
        self._shutting_down = False
        # How many turn_offs are still running. No start request is made until none is.
        self._turn_offs = 0
        self._local_idle_delay = _LOCAL_IDLE_STOP_AFTER
        self._derived_stop_attempts = 0
        # go2rtc's WebRTC is offered on the local route, and on the cloud one
        # only while _cloud_webrtc is set (see
        # _async_get_supported_webrtc_provider); the camera's own WebRTC, when
        # that option is on, is the provider on every route. _provider_route is the route
        # the provider is being picked for, _settled_route the one the last
        # finished refresh picked it for, and _published_route the one
        # stream_route reports.
        self._provider_route: str | None = None
        self._settled_route: str | None = None
        self._published_route: str | None = None
        # Whether Home Assistant's go2rtc can play the cloud stream, as of the
        # last refresh. While set, go2rtc stays attached across route changes,
        # and _registered_route is the route it was last registered on. None
        # asks for a new register. Never set for a camera rotated in Home
        # Assistant, which _rotated says (see async_registry_entry_updated).
        # _rebind_requests counts what a refresh under way may have missed
        # (such an ask, a wake, a rotation or a route change), so the route
        # task refreshes once more.
        self._cloud_webrtc = False
        self._rotated = False
        # Whether that go2rtc can play the cloud stream, rotated or not. While
        # set, its views are tracked and can be told to start over. A rotated
        # camera has them on the local stream only.
        self._tracks_views = False
        self._registered_route: str | None = None
        self._rebind_requests = 0
        # go2rtc's provider as this camera hands it out while _tracks_views is
        # set, with the views opened through it. Made once and kept, since
        # Home Assistant registers a provider again when it isn't the same one.
        self._tracked_provider: TrackedProvider | None = None
        # The tasks inside a call to it (see stream_source).
        self._tracked_tasks: set[asyncio.Task[Any] | None] = set()
        # Any other provider as handed out, kept for the same reason, and the
        # tasks inside a call to one (see stream_source).
        self._local_only_provider: LocalOnlyProvider | None = None
        self._local_only_tasks: set[asyncio.Task[Any] | None] = set()
        # The provider last registered again, for the removal to unregister.
        self._rebound_provider: Any = None
        # The route _write_route_state last saw.
        self._seen_route: str | None = None
        # go2rtc has to register again at the next keepalive or reconnect: its
        # register failed or got no cloud source, or an offer replaced the
        # source a Preload plays.
        self._rebind_due = False
        # The task registering a provider (see stream_source).
        self._register_task: asyncio.Task[Any] | None = None
        # No renewal is tried again before this.
        self._renewal_retry_at = 0.0
        # The task picking a provider for the cloud route (see stream_source).
        self._provider_pick_task: asyncio.Task[Any] | None = None
        self._provider_lock = asyncio.Lock()
        self._detached_lock = asyncio.Lock()
        # The task registering a provider for the local route, which may only
        # be handed the local URL (see stream_source).
        self._local_register_task: asyncio.Task[Any] | None = None
        self._route_refresh_task: asyncio.Task[None] | None = None
        # Providers taken off the camera at a flip to cloud, still to be told.
        self._detached_providers: list[Any] = []
        # Every provider ever detached. Before HA 2026.8.3 an unregister does
        # not close the camera's sessions, and core drops a close once the
        # camera has no provider, so closes are passed on to these.
        self._session_providers: list[Any] = []
        self._push_stopped_at = float("-inf")
        # When a local stop last reached the camera. The push stays connected
        # for a moment after its stop, and another one would be answered late.
        self._local_stop_reached_at = float("-inf")
        self._warned_stop_unsupported = False
        # Stills from the live stream when the cloud snapshot fails: always
        # from a stream already running, and with this option on, also by
        # starting one.
        self._stream_stills = stream_stills
        self._still_info = still_info if still_info is not None else StreamStillInfo()
        self._stream_still_task: asyncio.Task[None] | None = None
        self._stream_still_finished_at: float | None = None
        self._stream_still_failures = 0
        self._restore_cloud_push(cloud_push)
        # The camera's own WebRTC (see webrtc.py). When on, it is this camera's
        # provider on every route, and go2rtc is never used for it.
        self._native_provider: NanitWebRTCProvider | None = (
            NanitWebRTCProvider(camera) if native_webrtc else None
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Say whether a new view gets the local stream or the cloud one.

        The Nanit card reloads its player when this changes. On turning cloud, a
        player that opened the local stream just before a fallback has
        nothing to play and doesn't retry on its own.
        """
        return {"stream_route": self._published_route or self._stream_route()}

    def _stream_route(self) -> str:
        """Return the route a new view would get right now."""
        local = self._local
        return "local" if local is not None and local.active else "cloud"

    async def async_refresh_providers(self, *, write_state: bool = True) -> None:
        """Pick the WebRTC provider for the current route, then report the route.

        With the camera's own WebRTC on, that provider is kept on every route.
        Otherwise, on a flip to local, stream_route changes only once the provider is
        registered, so the card's player sees WebRTC when it asks. A flip to
        cloud has already taken the provider away (_detach_provider_for_cloud).

        A go2rtc that can play the cloud stream stays attached on both flips.
        Its viewers are told to start over instead, and a Preload is set up
        again (see _async_rebind_provider).
        """
        async with self._provider_lock:
            if self._native_provider is None:
                plays_cloud = await async_go2rtc_plays_cloud(self.hass)
                # Here for a start with a rotated camera, which has no update.
                self._rotated = self._is_rotated()
                self._cloud_webrtc = plays_cloud and not self._rotated
                self._tracks_views = plays_cloud
                if self._cloud_webrtc:
                    # A flip before go2rtc answered may have taken it off. Told
                    # after a new register, it would turn a Preload off again.
                    await self._async_unregister_detached()
            route = self._stream_route()
            self._provider_route = route
            old_provider = self._webrtc_provider
            requests = self._rebind_requests
            if self._native_provider is not None:
                # Not route-bound: the camera streams to the browser directly.
                # A removal that timed out may have left it queued for another
                # unregister, which would turn it off again after a re-add.
                self._detached_providers = [
                    p for p in self._detached_providers if p is not self._native_provider
                ]
                self._native_provider.attach()
                self._webrtc_provider = self._native_provider
                if old_provider is not self._native_provider:
                    self._invalidate_capabilities()
            else:
                if route == "local":
                    self._local_register_task = asyncio.current_task()
                self._register_task = asyncio.current_task()
                try:
                    await super().async_refresh_providers(write_state=False)
                    if not self._go2rtc_plays_cloud():
                        pass
                    elif self._webrtc_provider is not old_provider:
                        # Core registered it (a wake, or go2rtc's integration
                        # was reloaded), which moves no viewer.
                        if self._publish_before_telling(route, write_state=write_state):
                            old_provider = self._webrtc_provider
                        self._tell_moved_viewers(unregistered=True)
                    elif self._registered_route != route:
                        requests = self._rebind_requests
                        await self._async_rebind_provider(route)
                    await self._async_restore_cloud_source()
                finally:
                    self._local_register_task = self._register_task = None
                self._registered_route = route if requests == self._rebind_requests else None
                if self._tracked_provider is not None and self._tracked_provider.failed:
                    # Not right away, since go2rtc may be down for a while.
                    self._tracked_provider.failed = False
                    self._plan_rebind()
            if self._stream_route() != route:
                # Moved to cloud while a provider was being registered for local.
                self._detach_provider_for_cloud()
                if self._cloud_webrtc:
                    if self._webrtc_provider is None:
                        # The route that is gone had no source to pick with (a
                        # local pick that waited for a trial that then missed).
                        self._settled_route = None
                    # The flip back may have found the old route still settled.
                    self._ensure_route_task()
                return
            changed = self._webrtc_provider is not old_provider or route != self._published_route
            self._published_route = route
            # A wake during a pick that found no source needs another one.
            self._settled_route = route if requests == self._rebind_requests else None
            if self._settled_route is None:
                # A refresh started by core has no route task to follow up.
                self._ensure_route_task()
        if write_state and changed:
            self.async_write_ha_state()

    def _is_rotated(self) -> bool:
        """Return whether the camera's picture is rotated or mirrored in Home Assistant."""
        entry = self.registry_entry
        options: Mapping[str, Any] = (
            entry.options.get(CAMERA_DOMAIN, {}) if entry is not None else {}
        )
        orientation = options.get(PREF_ORIENTATION, Orientation.NO_TRANSFORM)
        return bool(orientation != Orientation.NO_TRANSFORM)

    @callback
    def async_registry_entry_updated(self) -> None:
        """Take cloud WebRTC off a camera that was rotated, or offer it again.

        go2rtc plays a rotated camera through ffmpeg, which would get the cloud
        URL and its token on the command line. Home Assistant runs this inside
        the settings update, before it tells the provider.
        """
        super().async_registry_entry_updated()
        rotated = self._is_rotated()
        if rotated == self._rotated or self._native_provider is not None:
            return
        self._rotated = rotated
        if rotated:
            self._cloud_webrtc = False
        # Also for a refresh under way, which read the old setting.
        self._settled_route = None
        self._rebind_requests += 1
        self._write_route_state()

    def _go2rtc_plays_cloud(self) -> bool:
        """Return whether the attached provider is a go2rtc that can play the cloud stream."""
        return self._cloud_webrtc and _is_go2rtc(self._webrtc_provider)

    async def _async_rebind_provider(self, route: str) -> None:
        """Move the attached provider's viewers and a Preload to ``route``.

        The route is published first, since the attached provider plays both and
        an offer gets the new source already. Waiting for a Preload could take
        long: its register asks the camera, which may be unreachable when it
        fell back. Then the viewers on the other route are told, and their
        players start over.

        Only a Preload needs an unregister first. That also closes the
        sessions, so then a viewer without an answer yet is told too, whatever
        source it was given. It would wait for an answer that never comes.
        Nothing is awaited between telling and that close, so a later offer
        isn't cut off.

        The register comes either way. Without a Preload it closes nothing and
        reads no source, but it turns off one that go2rtc still has. That is
        left when it was switched off while a register waited for the camera.
        """
        provider = self._webrtc_provider
        self._rebind_due = False
        preload = await async_go2rtc_preloads(self.hass, self)
        if provider is None or self._webrtc_provider is not provider:
            return
        self._publish_before_telling(route)
        self._tell_moved_viewers(unregistered=preload)
        # Core can let go of it for a removal while it is registered again.
        self._rebound_provider = provider
        if preload:
            await self._async_tell_provider(provider, "async_unregister_camera")
            if self._webrtc_provider is not provider:
                return
        await self._async_tell_provider(provider, "async_register_camera")

    @callback
    def _publish_before_telling(self, route: str, *, write_state: bool = True) -> bool:
        """Publish ``route`` if it is new and still the current one, and say if it was."""
        if (
            self._published_route in (None, route)
            or route != self._stream_route()
            or self._removed
            or not write_state
        ):
            return False
        self._published_route = route
        self.async_write_ha_state()
        return True

    @callback
    def _tell_moved_viewers(self, *, unregistered: bool) -> None:
        """Have the viewers on another route, or from before a sleep, start over.

        How soon the picture is back is up to go2rtc.

        Also those without an answer if their session is closed by an unregister.
        """
        current = self._stream_route()
        self._tell_viewers(
            lambda session: (
                session.woken
                or session.route not in (None, current)
                or (unregistered and not session.answered)
            )
        )

    async def _async_restore_cloud_source(self) -> None:
        """Read the cloud source again if a reset dropped it under a viewer.

        A viewer already playing doesn't ask for one, and without it nothing
        keeps the camera pushing. The viewer is told only if the URL is new.
        """
        if self._cached_stream_source is None and self._cloud_viewers() and not self._removed:
            await self.stream_source()

    @callback
    def _tell_viewers(self, moved: Callable[[ViewerSession], bool]) -> None:
        """Have the players of the WebRTC views that ``moved`` start over."""
        if (
            self._tracked_provider is not None
            and self._tracks_views
            and not self._removed
            and not self._shutting_down
        ):
            self._tracked_provider.async_tell(moved)

    @callback
    def _tell_viewers_of_a_new_source(self) -> None:
        """Have cloud views on another URL than the cached one start over."""
        source = self._cached_stream_source
        self._tell_viewers(lambda session: session.route == "cloud" and session.source != source)

    def _cloud_viewers(self) -> int:
        """Return how many go2rtc views were given the cloud stream."""
        tracked = self._tracked_provider
        return tracked.viewers("cloud") if self._cloud_webrtc and tracked is not None else 0

    async def _async_tell_provider(self, provider: CameraWebRTCProvider, step: str) -> None:
        # As core does: a provider's I/O must not break the route. Nor must a
        # step that a later Home Assistant renamed.
        try:
            await getattr(provider, step)(self)
        except Exception as err:  # noqa: BLE001
            # The type only: the message can carry the source and its token.
            _LOGGER.warning(
                "Error registering WebRTC again for %s: %s", self.entity_id, type(err).__name__
            )

    @callback
    def _request_rebind(self) -> None:
        """Have the route task register go2rtc again, for a source that changed."""
        self._rebind_requests += 1
        self._registered_route = None
        self._ensure_route_task()

    @callback
    def _plan_rebind(self) -> None:
        """Have a go2rtc that can play the cloud stream registered again at the next keepalive.

        On either route. A provider for the local stream only isn't tried
        again, as before.
        """
        if self._removed or self._shutting_down:
            return
        self._rebind_due = True
        if self._cancel_stream_keepalive_timer is None:
            # Without a cloud source nothing else runs the keepalive.
            self._schedule_stream_keepalive_timer()

    @callback
    def _restart_cloud_webrtc(self) -> None:
        """Have a source read again after the cached one was dropped.

        go2rtc's viewers and a Preload would otherwise stay on the old source
        with nothing renewing it or keeping the camera pushing.
        """
        if self.is_on and self._go2rtc_plays_cloud() and self._stream_route() == "cloud":
            self._request_rebind()

    @callback
    def _detach_provider_for_cloud(self) -> None:
        """Take WebRTC off the camera at once when it is on the cloud route.

        A go2rtc unregister awaits REST calls, and a player can offer again
        meanwhile. With the provider still set, that offer would reach go2rtc
        with the cloud URL. The unregister itself runs in _async_publish_route.

        A go2rtc that can play the cloud stream is kept (see
        async_refresh_providers).
        """
        if self._stream_route() != "cloud" or self._native_provider is not None:
            # The native provider doesn't use the RTMP route, so it stays.
            return
        if self._go2rtc_plays_cloud():
            return
        self._provider_route = "cloud"
        provider = self._webrtc_provider
        if provider is not None:
            self._webrtc_provider = None
            self._detach(provider)
            self._invalidate_capabilities()
            # They get HLS now. One still waiting for its source gets an error.
            # A camera asleep refuses new offers, so then they're told at the wake.
            if self.is_on:
                self._tell_viewers(lambda session: session.route is not None)
            # Also reached from a refresh core started, with no route task about.
            self._ensure_route_task()

    @callback
    def _invalidate_capabilities(self) -> None:
        # Some HA versions cache the capabilities and clear them only in
        # their own refresh.
        invalidate = getattr(self, "_invalidate_camera_capabilities_cache", None)
        if invalidate is not None:
            invalidate()

    @callback
    def _detach(self, provider: Any) -> None:
        self._detached_providers.append(provider)
        if not any(p is provider for p in self._session_providers):
            self._session_providers.append(provider)

    async def _async_unregister_detached(self) -> None:
        # One caller at a time: a second unregister answered late would turn off
        # a Preload registered in between.
        async with self._detached_lock:
            while self._detached_providers:
                # Removed only once told, so a cancel at removal leaves it for the
                # removal's own pass.
                provider = self._detached_providers[0]
                # Providers have no unregister hook before HA 2026.8.
                unregister = getattr(provider, "async_unregister_camera", None)
                # As core does: a provider's I/O must not break the route or removal.
                try:
                    if unregister is not None:
                        await unregister(self)
                except Exception:
                    _LOGGER.exception("Error unregistering WebRTC provider for %s", self.entity_id)
                if self._detached_providers and self._detached_providers[0] is provider:
                    self._detached_providers.pop(0)

    async def _async_get_supported_webrtc_provider[T](
        self, fn: Callable[[HomeAssistant, Camera], Coroutine[None, None, T | None]]
    ) -> T | None:
        """Offer go2rtc's WebRTC on the local route, and on the cloud one if it can.

        go2rtc before 1.10.0 panics on the Nanit cloud stream
        (AlexxIT/go2rtc#2061), which takes WebRTC down for every camera, so
        cloud views use HLS there. On the cloud route only Home Assistant's own
        go2rtc is accepted, since the source it is given carries the token.
        """
        if self._provider_route == "local":
            provider: T | None = self._track(await super()._async_get_supported_webrtc_provider(fn))
            return provider
        if not self._cloud_webrtc:
            return None
        self._provider_pick_task = asyncio.current_task()
        try:
            provider = await super()._async_get_supported_webrtc_provider(fn)
        finally:
            self._provider_pick_task = None
        provider = self._track(provider) if _is_go2rtc(provider) else None
        return provider

    def _track(self, provider: Any) -> Any:
        """Return go2rtc's provider wrapped to track its viewers, if it plays the cloud.

        Any other is wrapped so that it never gets the cloud URL. The same
        wrapper each time, so Home Assistant sees no change.
        """
        if provider is None:
            return None
        if not self._tracks_views or not _is_go2rtc(provider):
            local_only = self._local_only_provider
            if local_only is None or local_only.provider is not provider:
                local_only = self._local_only_provider = LocalOnlyProvider(
                    provider, self._local_only_tasks
                )
            return local_only
        tracked = self._tracked_provider
        if tracked is None or tracked.provider is not provider:
            # go2rtc itself keeps running when its integration is reloaded, and
            # so do the views, so they stay tracked.
            tracked = self._tracked_provider = TrackedProvider(
                provider, self._tracked_tasks, None if tracked is None else tracked.sessions
            )
        return tracked

    @property
    def is_on(self) -> bool:
        """Return true if the camera is on (not in sleep/standby mode)."""
        if self.coordinator.data is None:
            return True
        sleep_mode = self.coordinator.data.settings.sleep_mode
        if sleep_mode is None:
            return True
        return not sleep_mode

    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator."""
        cur_on = self.is_on
        prev_on = self._prev_is_on
        self._prev_is_on = cur_on

        data = self.coordinator.data
        conn_state = data.connection.state if data is not None else None
        prev_conn_state = self._prev_conn_state
        self._prev_conn_state = conn_state

        if prev_on is None and not cur_on and self._cloud_push_url is not None:
            # Asleep at startup: a push restored from before a restart ended
            # with the sleep.
            self._cloud_push_url = None
            self._persist_cloud_push()
        if prev_on is not None and prev_on != cur_on:
            # Camera power changed — invalidate cached stream.
            self._cancel_stream_still()
            self._invalidate_stream("power state change")
            if not cur_on:
                # Sleep ends the camera's push, so there is nothing to stop.
                self._cloud_push_url = self._local_push_url = None
                self._persist_cloud_push()
                self._cancel_local_idle_stop()
                if self._native_provider is not None and self._native_provider.session_count:
                    # Core refuses new offers while asleep; end the open ones.
                    self.hass.async_create_task(
                        self._native_provider.async_close_all(),
                        name=f"nanit_close_webrtc_{self._camera.uid}",
                    )
        else:
            self._invalidate_stream_if_expired()
        self._update_local_accepting()
        if prev_on is False and cur_on and (self._cloud_webrtc or self._rotated):
            # The sleep dropped the source, and a refresh while asleep found
            # none and took the provider off. Pick it and register it again. A
            # rotated camera needs the pick for its local route.
            # go2rtc's viewers are told then, since it can wait up to a minute
            # before it tries a camera that slept for long again. On the local
            # route starting over doesn't always shorten that: if a Preload or
            # another view still reads the stream, a new view joins its old
            # connection and waits with it.
            if self._tracked_provider is not None:
                for session in self._tracked_provider.sessions.values():
                    session.woken = True
            self._registered_route = self._settled_route = None
            self._rebind_requests += 1
            self._ensure_route_task()

        if (
            conn_state is ConnectionState.CONNECTED
            and prev_conn_state is not None
            and prev_conn_state is not ConnectionState.CONNECTED
        ):
            # The camera's RTMPS push can end with its control session (the
            # pre-emptive token-refresh reconnect, for one), though in testing
            # a cloud push even outlived an HA restart. aionanit's reconnect
            # handler does not re-send PUT_STREAMING, so resume the push now
            # and watched streams recover well inside HA's 30s demux timeout.
            if self._renewal_overdue() and not self._rebind_due:
                # Kept for go2rtc while the camera was away. Still a retry, so
                # it doesn't reconnect again.
                self._refresh_or_expire_stream_source("reconnect")
            else:
                self._handle_stream_keepalive()

        super()._handle_coordinator_update()

    async def async_added_to_hass(self) -> None:
        """Mask the access token in this camera's stream log lines."""
        await super().async_added_to_hass()
        # Home Assistant logs each camera's stream under its own logger, keyed
        # by entity_id, and a rename re-runs this with the new id.
        async_attach_to_camera_stream(self.entity_id)
        # A rename removes the entity and adds the same object back, and the
        # removal detached it from the receiver.
        self._removed = False
        self._attach_local()
        if self._camera_sleepers is not None:
            self._camera_sleepers[self._camera.uid] = self.async_turn_off
        self._local_idle_delay = _LOCAL_IDLE_STOP_AFTER
        local_cam = self._local
        if local_cam is not None and local_cam.cooldown_until > time.monotonic():
            # Removal cancelled the timer that hands the camera back to local.
            self._schedule_local_cooldown_end(local_cam.cooldown_until - time.monotonic())
        # A push that outlived a restart may have published before the entity
        # was added, when there was no hass to arm the idle stop with.
        local = self._local
        if local is not None and local.channel.publishing and not local.channel.consumer_count:
            self._arm_local_idle_stop()

    async def async_will_remove_from_hass(self) -> None:
        """Tear down stream bookkeeping so nothing outlives the entity.

        The keepalive timer reschedules itself indefinitely; without this it
        survives a config-entry reload and keeps firing on the removed
        entity — re-sending PUT_STREAMING with a stale URL through the old
        (stopped) camera, which resurrects its WebSocket and redirects the
        camera's push away from the replacement entity's stream.
        """
        self._removed = True
        self._rebind_due = False
        if self._camera_sleepers is not None:
            # The power switch sets sleep on the camera directly again.
            self._camera_sleepers.pop(self._camera.uid, None)
        if self._cloud_webrtc:
            # First, since a register still running can start a cloud push,
            # which the steps below then stop and forget.
            await self._async_drop_webrtc_provider()
        self._invalidate_stream("entity removal")
        if self._local is not None:
            self._local.channel.start_callback = None
            self._local.channel.on_consumers_changed = None
            self._local.channel.on_publish = None
            self._local.on_mode_changed = None
            self._local.on_route_changed = None
            self._local.channel.cancel_start()
        for local_task in (self._local_fallback_task, self._local_trial_task):
            if local_task is not None and not local_task.done():
                local_task.cancel()
        self._local_fallback_task = None
        self._local_trial_task = None
        if self._cancel_local_cooldown_timer is not None:
            self._cancel_local_cooldown_timer()
            self._cancel_local_cooldown_timer = None
        self._cancel_local_idle_stop()
        # Cancelled before the idle stop is waited for. A keepalive or refresh
        # finishing during that wait would re-record a push or re-arm the
        # keepalive timer on a removed entity.
        for task in (
            self._stream_refresh_task,
            self._stream_keepalive_task,
            self._stream_still_task,
            self._cloud_stop_task,
        ):
            if task is not None and not task.done():
                task.cancel()
        self._stream_refresh_task = None
        self._stream_keepalive_task = None
        self._stream_still_task = None
        self._cloud_stop_task = None
        if not self._shutting_down:
            # After a shutdown stop the records are already settled, and a
            # cloud stop that failed there has to stay stored for the next start.
            await self._async_stop_own_pushes()
        await self._async_drop_webrtc_provider()
        await super().async_will_remove_from_hass()

    async def async_stop_pushes_on_shutdown(self) -> None:
        """Stop the camera's pushes to us while Home Assistant stops (#279).

        Home Assistant doesn't remove entities when it stops, so the stops in
        ``async_will_remove_from_hass`` never run then, and a push left
        running may hold one of the camera's app slots. From here on nothing
        starts or renews a push: readers are turned away, a start in flight
        is cancelled, and the keepalive and the idle stop don't come back.

        A local start cancelled after its request went out can still leave
        the camera pushing. That push is stopped only if it is already
        publishing when the stop runs: a stop for a push the camera isn't
        making yet is answered late, and the next start reuses the same URL,
        so it could end that start's push instead. A cloud request already
        sent isn't cancelled either. If the camera accepts it, the push is
        recorded and stored, and the next start stops it by name.
        """
        if self._removed or self._shutting_down or getattr(self, "hass", None) is None:
            return
        self._shutting_down = True
        local = self._local
        if local is not None:
            local.channel.start_callback = None
            local.channel.accepting = False
            local.channel.cancel_start()
        self._cancel_stream_timers()
        self._cancel_local_idle_stop()
        # The end of a cooldown stops the cloud push too, which would send
        # a second stop for the one below.
        if self._cancel_local_cooldown_timer is not None:
            self._cancel_local_cooldown_timer()
            self._cancel_local_cooldown_timer = None
        for task in (self._stream_refresh_task, self._stream_keepalive_task):
            if task is not None and not task.done():
                task.cancel()
        self._stream_refresh_task = None
        self._stream_keepalive_task = None
        # A cloud stop already under way is waited for, not sent twice.
        await self._async_wait_for_cloud_stop()
        await self._async_stop_own_pushes()

    async def _async_stop_own_pushes(self) -> None:
        """Stop the pushes this entity recorded, by name. Best effort.

        A live local push with no record is stopped by the URL the receiver
        hands this camera, as the idle stop does, within the same limit.
        Run on removal (reload, rename, delete) and when Home Assistant stops.
        A local push nobody reads is stopped by ``_handle_local_idle`` instead.
        """
        # An idle stop already sent is waited for, not cancelled: cancelling
        # it would leave the push recorded and send a second stop below for a
        # push the camera is already ending, answered late.
        idle_stop = self._local_stop_task
        idle_pending = idle_stop is not None and not idle_stop.done()
        if idle_stop is not None and idle_pending:
            await asyncio.wait((idle_stop,), timeout=ACK_TIMEOUT + 1)
            idle_stop.cancel()
        self._local_stop_task = None
        # The camera keeps pushing to a target that is gone, and that push
        # holds one of its app slots until it lapses. A local push is stopped
        # only while it is live: the camera answers a stop for one it isn't
        # making very late (about 70 s in testing), and the next setup reuses
        # the same URL, so a late stop could end that one's first push.
        local = self._local
        publishing = local is not None and local.channel.publishing
        if not publishing:
            self._local_push_url = None
        local_url = self._local_push_url
        if (
            local is not None
            and publishing
            and local_url is None
            and not idle_pending
            and time.monotonic() - self._local_stop_reached_at >= _STOP_SETTLE_WINDOW
            and self._derived_stop_attempts < _DERIVED_STOP_ATTEMPTS
        ):
            # A live push with no record (one that outlived a restart, or a
            # start cancelled after the camera connected) is stopped by the
            # URL the receiver hands this camera, as the idle stop does. Not
            # right after a local stop reached the camera: the push stays
            # connected for a moment after it, and a second one would be
            # answered late.
            try:
                # Bounded, so the stop at shutdown stays within its time.
                async with asyncio.timeout(ACK_TIMEOUT):
                    local_url, _host = await local.async_publish_url()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("No local URL to stop the push with: %s", type(err).__name__)
                local_url = None
            if not local.channel.publishing:
                local_url = None  # the push ended while we got here
        derived = local_url is not None and local_url != self._local_push_url
        cloud_url = self._live_cloud_push_url()
        # A cloud start accepted while the stops are out records a newer push,
        # which has to stay recorded and stored for the next start.
        generation = self._cloud_push_generation
        urls = [url for url in (cloud_url, local_url) if url]
        answers = await asyncio.gather(*(self._async_send_stop(url) for url in urls))
        stopped = [answer[0] for answer in answers]
        if local_url is not None and answers[-1][1]:
            # A rename adds this object back, and a stop at shutdown then
            # must not follow this one for the same push.
            self._local_stop_reached_at = time.monotonic()
            if derived:
                # Counted as the idle stop counts its own.
                self._derived_stop_attempts += 1
        if any(stopped):
            # A rename adds this object back at once, and a viewer then can
            # land in the wind-down.
            self._push_stopped_at = time.monotonic()
        self._local_push_url = None
        if self._cloud_push_generation == generation:
            self._cloud_push_url = None
            if cloud_url is None or stopped[0]:
                # A cloud push the stop didn't reach stays stored, so the next
                # setup (a reload) can still stop it by name.
                self._persist_cloud_push()

    async def _async_drop_webrtc_provider(self) -> None:
        """Unregister what Home Assistant's own removal cleanup could not see.

        Core unregisters the provider before this entity's removal runs, so a
        provider registered by a refresh still running then, or detached at a
        flip to cloud and not yet told, would stay registered.
        """
        task = self._route_refresh_task
        self._route_refresh_task = None
        if task is not None and not task.done():
            await asyncio.wait((task,), timeout=_PROVIDER_REFRESH_WAIT)
            task.cancel()
        # Bounded, since a refresh started by core holds the lock too.
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(_PROVIDER_REFRESH_WAIT), self._provider_lock:
                if self._webrtc_provider is not None:
                    self._detach(self._webrtc_provider)
                    self._webrtc_provider = None
                rebound, self._rebound_provider = self._rebound_provider, None
                if rebound is not None and not any(p is rebound for p in self._detached_providers):
                    # Registered again while core still awaited its unregister.
                    self._detach(rebound)
                native = self._native_provider
                if native is not None and not any(p is native for p in self._detached_providers):
                    # A refresh while core awaited its unregister attaches it
                    # again after core has let go of it.
                    self._detach(native)
                await self._async_unregister_detached()

    def _invalidate_stream(self, reason: str = "state change") -> None:
        """Stop and discard HA's cached stream so a fresh one can be created."""
        if self.stream is not None:
            old_stream = self.stream
            _LOGGER.debug("Invalidating cached stream after %s", reason)
            # Dropping the reference alone leaves HA's decode worker alive until
            # its normal idle cleanup. Stop it before replacing the cached stream
            # to prevent overlapping workers during frontend recovery.
            if self.hass is not None:
                self.hass.create_task(
                    self._stop_discarded_stream(old_stream),
                    name=f"nanit_stop_discarded_stream_{self._camera.uid}",
                )
            else:
                _LOGGER.debug("Cannot stop discarded Nanit stream before HA attach")
            self.stream = None
        self._cached_stream_source = None
        self._stream_source_started_at = 0.0
        self._cancel_stream_timers()
        self._close_local_subscribers()

    async def async_reset_stream(self) -> None:
        """Reset HA's cached Nanit stream so the next viewer gets a fresh RTMPS URL."""
        await self._async_invalidate_stream("frontend recovery request")
        task = self._route_refresh_task
        if self._go2rtc_plays_cloud() and task is not None and not task.done():
            # The card opens its new player as soon as this returns, and an
            # unregister still to come would make that one start over.
            await asyncio.wait((task,), timeout=_PROVIDER_REFRESH_WAIT)

    async def _async_invalidate_stream(self, reason: str) -> None:
        """Discard the cached stream, then stop it.

        Everything is cleared before the (potentially multi-second) stop, so
        a viewer connecting mid-stop gets a fresh stream instead of the dying
        one, and the reset does not clear what that fresh stream set up.
        """
        old_stream = self.stream
        if old_stream is not None:
            _LOGGER.debug("Invalidating cached stream after %s", reason)
            self.stream = None
        self._cached_stream_source = None
        self._stream_source_started_at = 0.0
        self._cancel_stream_timers()
        self._close_local_subscribers()
        self._restart_cloud_webrtc()
        if old_stream is not None:
            await self._stop_discarded_stream(old_stream)

    @staticmethod
    def _switch_stream_source(stream: Any, source: str) -> None:
        """Point a running HLS stream at ``source``.

        Before Home Assistant 2026.12, Stream.update_source() during the
        worker's wait to retry after an error (the stream reads as unavailable)
        ends the worker's thread and leaves its restart flag set. The next stop
        then restarts the worker instead of ending it, and it keeps reading with
        nobody watching. That worker reads ``source`` when its wait ends (10 s
        after a first error, longer after more), so there it is only assigned.

        From 2026.12 each worker has its own control (core #193752) and reads
        its source only through update_source() (core #194217), which also wakes
        it from the wait. So the assignment is kept only while the old restart
        flag, ``_fast_restart_once``, exists, and any newer stream gets
        update_source().
        """
        if stream.available or not hasattr(stream, "_fast_restart_once"):
            stream.update_source(source)
        else:
            stream.source = source

    async def _stop_discarded_stream(self, stream: Any) -> None:
        """Best-effort cleanup for a stream removed from HA's cache.

        Stream.stop() leaves the worker of a preloaded stream running, since
        preload keeps it reading with nobody watching. Nothing reads a
        discarded stream again, so that worker would retry its old URL for
        good: after a reload, a port that is gone (#230). Stream._stop() ends
        the worker whatever the preload setting, and returns at once when
        stop() already did.

        Before Home Assistant 2026.12, a source switch that the worker has not
        picked up yet leaves its restart flag set, and the worker would take
        the stop for that restart and carry on. The flag is cleared first.
        """
        try:
            async with asyncio.timeout(_STREAM_STOP_TIMEOUT):
                if getattr(stream, "_fast_restart_once", False) is True:
                    stream._fast_restart_once = False
                await stream.stop()
                stop_worker = getattr(stream, "_stop", None)
                if stop_worker is None:
                    _warn_no_stream_stop()
                else:
                    await stop_worker()
        except TimeoutError:
            # A worker blocked in a read (a cloud stream of a camera that went
            # to sleep) only sees the stop when that read gives up.
            _LOGGER.debug(
                "Discarded Nanit stream still stopping after %.0fs, it ends on its own",
                _STREAM_STOP_TIMEOUT,
            )
        except Exception:
            _LOGGER.debug("Failed to stop discarded Nanit stream", exc_info=True)

    def _renewal_overdue(self) -> bool:
        """Return whether a source past its age waits for a renewal retry."""
        return (
            self._stream_source_started_at != 0.0
            and self._renewal_retry_at > self._stream_source_started_at
            and time.monotonic() - self._stream_source_started_at >= _STREAM_SOURCE_MAX_AGE
        )

    def _invalidate_stream_if_expired(self) -> None:
        """Renew or release the source shortly before its RTMPS token expires."""
        if self._stream_source_started_at == 0.0 or time.monotonic() < self._renewal_retry_at:
            return

        stream_age = time.monotonic() - self._stream_source_started_at
        if stream_age >= _STREAM_SOURCE_MAX_AGE:
            self._refresh_or_expire_stream_source(f"stream source age {stream_age:.0f}s")

    @callback
    def close_webrtc_session(self, session_id: str) -> None:
        """Close a WebRTC session, ignoring duplicate go2rtc close callbacks.

        Also passes it to detached providers, which core no longer reaches
        and which before HA 2026.8.3 kept the session open after unregister.
        """
        try:
            super().close_webrtc_session(session_id)
        except KeyError:
            _LOGGER.debug("WebRTC session %s was already closed", session_id)
        tracked = self._tracked_provider
        if tracked is not None and session_id in tracked.sessions:
            # Core doesn't pass it on while the camera has no provider.
            tracked.async_close_session(session_id)
        for provider in self._session_providers:
            if provider is self._webrtc_provider:
                continue
            # Unknown ids raise KeyError before 2026.8.3; any provider error
            # must not stop the others.
            try:
                provider.async_close_session(session_id)
            except KeyError:
                pass
            except Exception:
                _LOGGER.debug("Error closing WebRTC session %s", session_id, exc_info=True)

    # ------------------------------------------------------------------
    # Streaming
    # ------------------------------------------------------------------

    async def stream_source(self) -> str | None:
        """Return the RTMPS stream URL.

        Sends PUT_STREAMING *before* returning the URL so the camera is
        already pushing to the RTMPS ingest when HA opens the connection.
        This eliminates the race condition where HA tries to connect before
        the camera has started streaming.

        The URL embeds the access token, so a freshly built URL is a
        *different* source string. HA/go2rtc treat a changed source as a new
        stream and tear down the warm producer — several seconds of black
        video for viewers. To keep the source stable, the URL is cached and
        reused for repeat calls (card reloads, extra viewers, HomeKit) until
        the existing expiry window lapses.

        The entry log matters for support: when HA never asks for a source
        at all (the frontend silently falls back to still images if the
        ``stream`` integration is missing), the only way to tell that apart
        from a failed stream is the absence of this line.
        """
        source = await self._async_stream_source()
        if source is None:
            return None
        local = self._local is not None and source == self._local.flv_url()
        # Also asks what Home Assistant itself is about to read.
        if not local and (
            self._must_not_get_cloud()
            or (
                asyncio.current_task() in self._tracked_tasks
                and await async_go2rtc_rotates(self.hass, self)
            )
        ):
            _LOGGER.debug("No cloud stream for go2rtc from camera %s any more", self._camera.uid)
            return None
        tracked = self._tracked_provider
        if tracked is not None:
            noted = tracked.async_note_source("local" if local else "cloud", source)
            if noted and self._cached_stream_source is not None:
                # It can have been replaced while the camera was asked.
                self._tell_viewers_of_a_new_source()
            elif noted and not local and self.is_on and not self._removed:
                # Or dropped, by an expiry that saw nobody watching yet. Its
                # renewal is still due, so that comes soon.
                self._cache_cloud_source(source)
                self._schedule_renewal_retry(_RENEWAL_RETRY_DELAY)
        return source

    def _must_not_get_cloud(self) -> bool:
        """Return whether the current task is a provider's that may not have the cloud URL.

        A call to a provider can read the source only after its REST calls, a
        trial or the camera's answer, by when a fallback may have moved the
        route to cloud, or the camera may have been rotated. _local_only_tasks
        covers every call to a provider that may never have the cloud URL,
        which panics go2rtc before 1.10.0, and _tracked_tasks those to a go2rtc
        that may have it unless the camera is rotated. _local_register_task
        covers a refresh for the local route on any setup: the pick, and the
        register of a go2rtc that may have it, which is registered again for
        cloud anyway. Only those tasks are refused, so HLS and every other
        caller still get the cloud.
        """
        task = asyncio.current_task()
        return (
            task in self._local_only_tasks
            or (task in self._tracked_tasks and not self._cloud_webrtc)
            or (self._local_register_task is not None and task is self._local_register_task)
        )

    async def _async_stream_source(self) -> str | None:
        """Return the source for stream_source(), which says who is given it."""
        _LOGGER.debug("Stream source requested for camera %s", self._camera.uid)
        if not self.is_on:
            _LOGGER.debug("Camera %s is powered off — no stream source", self._camera.uid)
            return None
        if self._provider_pick_task is not None and (
            asyncio.current_task() is self._provider_pick_task
        ):
            # Home Assistant only wants to know the scheme. Nobody watches yet,
            # so the camera is not asked to push.
            return self._local_stream_source() or _CLOUD_PICK_SOURCE

        # Within this wait a trial's outcome decides the URL, and a cloud request
        # can't take the camera's push back from it.
        await self._async_wait_for_local_trial(_STREAM_SOURCE_TRIAL_WAIT)
        if not self.is_on:
            # Put to sleep during that wait (#286).
            _LOGGER.debug("Camera %s went to sleep, no stream source", self._camera.uid)
            return None
        if (url := self._local_stream_source()) is not None:
            return url
        if self._must_not_get_cloud():
            _LOGGER.debug("No local stream for camera %s to give go2rtc", self._camera.uid)
            return None

        # A register's start is a background send, so it must not reconnect.
        registering = self._register_task is not None and (
            asyncio.current_task() is self._register_task
        )
        source = self._cached_stream_source
        source_age = time.monotonic() - self._stream_source_started_at
        if (
            source is None
            or self._stream_source_started_at == 0.0
            or (source_age >= _STREAM_SOURCE_MAX_AGE)
        ):
            try:
                source = await self._camera.async_get_stream_rtmps_url()
            except Exception:
                _LOGGER.warning("Failed to build RTMPS stream URL", exc_info=True)
                self._handle_failed_start(registering)
                return None

            if not await self._async_start_streaming_safe(
                source, reconnect_on_failure=not registering
            ):
                self._handle_failed_start(registering)
                return None
            if self._local_reclaimed_stream(after_put=True):
                return self._local_stream_source()

            replaced = self._cached_stream_source
            self._cache_cloud_source(source)
            if replaced not in (None, source) and self._go2rtc_plays_cloud() and not registering:
                # The renewal is overdue, and a go2rtc Preload would stay on
                # the old source.
                self._rebind_due = True
                self._schedule_stream_keepalive_timer(_REPLACED_SOURCE_DELAY)
            return source

        # Cached URL is still valid — re-send PUT_STREAMING with the same URL
        # so a camera that lapsed while unwatched resumes pushing, without
        # changing the source string HA already consumes.
        _LOGGER.debug(
            "Reusing cached RTMPS stream URL for camera %s (age %.0fs)",
            self._camera.uid,
            source_age,
        )
        if not await self._async_start_streaming_safe(source, reconnect_on_failure=not registering):
            self._handle_failed_start(registering)
            return None
        if self._local_reclaimed_stream(after_put=True):
            return self._local_stream_source()
        # PUT_STREAMING just went out — restart the keepalive countdown, unless
        # the next one is brought forward to register go2rtc again.
        if not self._rebind_due or self._cancel_stream_keepalive_timer is None:
            self._schedule_stream_keepalive_timer()
        return source

    @callback
    def _handle_failed_start(self, registering: bool) -> None:
        """Have go2rtc registered again later after its register got no source.

        A Preload or a viewer already playing needs it. Any other reader sees
        the failure and asks again by itself.
        """
        if registering and self._cloud_webrtc:
            self._plan_rebind()

    def _cache_cloud_source(self, source: str) -> None:
        """Keep ``source`` as the cloud URL, with its renewal and keepalive timers.

        WebRTC viewers on another URL are told to start over with this one.
        """
        self._cached_stream_source = source
        self._stream_source_started_at = time.monotonic()
        self._renewal_retry_at = 0.0
        self._schedule_stream_expiry_timer()
        self._schedule_stream_keepalive_timer()
        self._tell_viewers_of_a_new_source()

    @property
    def _sleep_requested(self) -> bool:
        """Return whether a turn_off is waiting for the camera to sleep."""
        return self._turn_offs > 0

    def _local_stream_source(self) -> str | None:
        """Return the receiver's FLV URL while local streaming is active.

        Its only side effect is letting readers in, and only while the camera
        is awake. Home Assistant asks for the source when it picks a WebRTC
        provider at startup and on every WebRTC offer, not only when someone
        watches. The camera is started by the receiver's first subscriber
        (_async_local_start).
        """
        if self._local is None or not self._local.active:
            return None
        self._local.channel.accepting = (
            self.is_on and not self._shutting_down and not self._sleep_requested
        )
        return self._local.flv_url()

    def _schedule_stream_expiry_timer(self, delay: float = _STREAM_SOURCE_MAX_AGE) -> None:
        """Schedule backend stream invalidation so token expiry is not update-dependent."""
        if self._cancel_stream_expiry_timer is not None:
            self._cancel_stream_expiry_timer()
        try:
            hass = self.hass
        except (AttributeError, RuntimeError):
            self._cancel_stream_expiry_timer = None
            return

        if hass is None:
            self._cancel_stream_expiry_timer = None
            return

        self._cancel_stream_expiry_timer = async_call_later(
            hass,
            delay,
            self._handle_stream_expiry,
        )

    def _schedule_stream_keepalive_timer(self, delay: float = _STREAM_KEEPALIVE_INTERVAL) -> None:
        """Schedule the next PUT_STREAMING keepalive for the cached source."""
        if self._cancel_stream_keepalive_timer is not None:
            self._cancel_stream_keepalive_timer()
        if self._shutting_down:
            self._cancel_stream_keepalive_timer = None
            return
        try:
            hass = self.hass
        except (AttributeError, RuntimeError):
            self._cancel_stream_keepalive_timer = None
            return

        if hass is None:
            self._cancel_stream_keepalive_timer = None
            return

        self._cancel_stream_keepalive_timer = async_call_later(
            hass,
            delay,
            self._handle_stream_keepalive,
        )

    @callback
    def _handle_stream_keepalive(self, _now: object = None) -> None:
        """Re-send PUT_STREAMING so the camera's push outlives Nanit's session.

        The camera stops pushing to the RTMPS ingest roughly 20 minutes
        after the last PUT_STREAMING. Without a keepalive, every
        continuously watched stream starves at that mark, trips HA's 30s
        demux timeout ("Immediate exit requested"), and drops frames until
        frontend recovery re-requests the stream. Only streams with active
        consumers are kept alive — an idle camera is left to lapse. WebRTC
        viewers don't show on the HLS stream, so they are counted on their own,
        and go2rtc is asked about a Preload.

        Also invoked directly on reconnect transitions to resume the push
        immediately; the pending timer is cancelled so it cannot double up.

        The send is best-effort (no reconnect-on-failure): forcing a control
        reconnect on a late ACK could itself kill the RTMPS push and re-enter
        this handler on the reconnect transition — an endless teardown loop.
        A genuinely dead session is still recovered by aionanit's periodic
        health check, whose reconnect lands back here to resume the push.
        """
        if self._cancel_stream_keepalive_timer is not None:
            self._cancel_stream_keepalive_timer()
            self._cancel_stream_keepalive_timer = None
        if self._shutting_down:
            return
        # Route by what is being consumed, not by mode: a cloud stream that
        # outlived a local miss still needs its keepalive.
        if self._local is not None and self._local.channel.consumer_count:
            self._handle_local_keepalive()
        # Before a register below, which clears the route until it is done. One
        # that fails early asks the camera for nothing, and a viewer needs it.
        on_cloud = self._go2rtc_on_cloud()
        # While asleep it stays due: at the wake core may only register, which
        # leaves a Preload that go2rtc still has on its old source. There may be
        # no timer until then. The wake drops the source, and that plans one
        # (see _cancel_stream_timers).
        if self._rebind_due and self.is_on and self._control_connected():
            self._rebind_due = False
            if self._go2rtc_plays_cloud():
                self._request_rebind()
        source = self._cached_stream_source
        if source is None:
            return
        stream = self.stream
        hls = stream is not None and bool(stream.outputs())
        if (
            self.is_on
            and (hls or on_cloud)
            and (self._stream_keepalive_task is None or self._stream_keepalive_task.done())
        ):
            self._stream_keepalive_task = self.hass.async_create_task(
                self._async_start_streaming_safe(source, reconnect_on_failure=False)
                if hls
                else self._async_webrtc_keepalive(source),
                name=f"nanit_stream_keepalive_{self._camera.uid}",
            )
        self._schedule_stream_keepalive_timer()

    def _go2rtc_on_cloud(self) -> bool:
        """Return whether go2rtc may be playing the cloud stream."""
        return self._go2rtc_plays_cloud() and self._registered_route == "cloud"

    def _control_connected(self) -> bool:
        """Return whether the camera can be asked for anything right now."""
        data = self.coordinator.data
        return data is None or data.connection.state is ConnectionState.CONNECTED

    async def _async_webrtc_watched(self) -> bool | None:
        """Return whether a WebRTC viewer or a go2rtc Preload uses the cloud stream.

        go2rtc can leave viewers out, so ours are counted first. None if there
        are none and go2rtc doesn't say.
        """
        return bool(self._cloud_viewers()) or await async_go2rtc_watched(self.hass, self)

    async def _async_webrtc_keepalive(self, source: str) -> bool:
        """Keep the cloud push going if go2rtc has viewers."""
        if not self._control_connected():
            # The CONNECTED transition calls the keepalive again. A Preload
            # counts as a viewer for as long as the camera is unreachable.
            return False
        if not await self._async_webrtc_watched():
            return False
        if self._cached_stream_source != source or not self.is_on:
            # Renewed, moved to local or put to sleep while go2rtc was asked.
            return False
        return await self._async_start_streaming_safe(source, reconnect_on_failure=False)

    @callback
    def _handle_stream_expiry(self, _now: object = None) -> None:
        """Renew or release the cached source before its token expires."""
        self._cancel_stream_expiry_timer = None
        self._refresh_or_expire_stream_source("stream source age timer")

    def _expire_stream_source(self) -> None:
        """Drop the cached source URL without touching a running stream."""
        self._cached_stream_source = None
        self._stream_source_started_at = 0.0
        self._cancel_stream_timers()

    @callback
    def _cancel_stream_timers(self) -> None:
        """Cancel the expiry and keepalive timers for the cached source.

        A keepalive is still planned while go2rtc has to register again.
        """
        if self._cancel_stream_expiry_timer is not None:
            self._cancel_stream_expiry_timer()
            self._cancel_stream_expiry_timer = None
        if self._cancel_stream_keepalive_timer is not None:
            self._cancel_stream_keepalive_timer()
            self._cancel_stream_keepalive_timer = None
        if self._rebind_due:
            self._plan_rebind()

    @callback
    def _refresh_or_expire_stream_source(self, reason: str) -> None:
        """Route an aging source to in-place renewal or cache discard."""
        if self._stream_refresh_task is not None and not self._stream_refresh_task.done():
            return
        hass = getattr(self, "hass", None)
        if hass is None:
            self._expire_stream_source()
            return
        self._stream_refresh_task = hass.async_create_task(
            self._async_refresh_stream_source(reason),
            name=f"nanit_stream_source_refresh_{self._camera.uid}",
        )

    async def _async_refresh_stream_source(self, reason: str) -> None:
        """Renew the RTMPS source URL as its embedded token ages out.

        A stream with active consumers is rotated in place via
        Stream.update_source() — stopping it would blank every open card
        mid-viewing and set off the frontend recovery cascade. WebRTC viewers
        can't be rotated. If the URL is new, which it is once per Nanit token
        (about 3 hours), they are told to start over and go2rtc is registered
        again for a Preload. Without consumers the stream and cache are
        discarded so the next viewer starts fresh.
        """
        old_source, started_at = self._cached_stream_source, self._stream_source_started_at
        watched: bool | None = False
        if self.is_on and self._go2rtc_on_cloud():
            watched = await self._async_webrtc_watched()
        if (self._cached_stream_source, self._stream_source_started_at) != (old_source, started_at):
            # Renewed for a new viewer, or dropped, while go2rtc was asked.
            return
        stream = self.stream
        if self._local_reclaimed_stream():
            return
        hls = stream is not None and bool(stream.outputs())
        if self.is_on and watched is None and not hls:
            # Dropping the source would leave viewers there may be without a
            # keepalive, and renewing it would start a camera nobody may watch.
            self._schedule_renewal_retry(_RENEWAL_RETRY_DELAY)
            return
        # With the source renewed for HLS anyway, moving nobody costs nothing.
        webrtc = watched is not False
        if self.is_on and webrtc and not hls and not self._control_connected():
            self._schedule_renewal_retry(_STREAM_KEEPALIVE_INTERVAL)
            return
        if self.is_on and (hls or webrtc):
            # A retry is a background send, so it must not reconnect (see
            # _async_start_streaming_safe).
            first_try = self._renewal_retry_at < started_at
            try:
                source = await self._camera.async_get_stream_rtmps_url()
            except Exception:
                # Leave the running stream alone — playing until the token
                # actually dies beats killing it because renewal failed.
                _LOGGER.warning("Failed to renew RTMPS stream URL", exc_info=True)
                self._handle_failed_renewal(stream, old_source, webrtc=webrtc)
                return
            if not await self._async_start_streaming_safe(source, reconnect_on_failure=first_try):
                self._handle_failed_renewal(stream, old_source, webrtc=webrtc)
                return
            # A stream discarded meanwhile would take the switch as a restart,
            # and the source and timers are a newer stream's by now.
            if self._local_reclaimed_stream(after_put=True) or (
                self.stream is not stream and not webrtc
            ):
                return
            _LOGGER.debug(
                "Rotating RTMPS source in place for camera %s after %s",
                self._camera.uid,
                reason,
            )
            self._cache_cloud_source(source)
            if stream is not None and self.stream is stream:
                if hls or stream.outputs():
                    self._switch_stream_source(stream, source)
                else:
                    # It would hand its next viewer the old URL.
                    self._drop_idle_stream(stream)
            if webrtc and source != old_source:
                # After the cache holds the new URL, so that is what a Preload
                # gets.
                self._request_rebind()
            return

        # No active consumers — discard so the next viewer starts fresh.
        self._invalidate_stream(reason)

    @callback
    def _handle_failed_renewal(
        self, stream: Stream | None, old_source: str | None, *, webrtc: bool
    ) -> None:
        """Drop the source for the next viewer to renew, or keep it to try again.

        A go2rtc Preload never asks for a source again by itself, and without
        one nothing keeps the camera pushing, so for go2rtc it is tried again.
        """
        if not webrtc:
            if self.stream is stream:
                self._expire_stream_source()
        elif old_source is not None and self._cached_stream_source == old_source:
            self._schedule_renewal_retry(_STREAM_KEEPALIVE_INTERVAL)

    def _schedule_renewal_retry(self, delay: float) -> None:
        """Try the renewal again after ``delay``, and not on every camera update until then."""
        if self._shutting_down:
            return
        self._renewal_retry_at = time.monotonic() + delay
        self._schedule_stream_expiry_timer(delay)

    @callback
    def _drop_idle_stream(self, stream: Stream) -> None:
        """Discard an HLS stream nobody reads, leaving the cached source alone."""
        self.stream = None
        if (hass := getattr(self, "hass", None)) is not None:
            hass.create_task(
                self._stop_discarded_stream(stream),
                name=f"nanit_stop_discarded_stream_{self._camera.uid}",
            )

    async def _async_start_streaming_safe(
        self,
        rtmps_url: str | None = None,
        *,
        reconnect_on_failure: bool = True,
        local: bool = False,
    ) -> bool:
        """Send PUT_STREAMING with retry.  Returns True on success.

        ``reconnect_on_failure=False`` makes each send best-effort: aionanit
        will not force-reconnect the control WebSocket when the ACK is late.
        Background keepalives must use this — a control-session reconnect
        can stop the camera's RTMPS push, so a keepalive that reconnects on a
        slow ACK tears down the very stream it is keeping alive and loops
        (reconnect → resume PUT_STREAMING → slow ACK → reconnect …).

        ``local`` says ``rtmps_url`` is the receiver's, for the push record.
        """
        maybe_sent = False
        for attempt in range(1, _STREAM_START_ATTEMPTS + 1):
            if self._shutting_down or not self.is_on or self._sleep_requested:
                # Home Assistant is stopping and our pushes were stopped
                # (#279), or the camera sleeps or is being put to sleep (#277).
                # Also while the request was prepared or a retry waited.
                return False
            try:
                status = await self._async_send_put_streaming(rtmps_url, reconnect_on_failure)
                if rtmps_url is not None:
                    if maybe_sent and status == STREAM_LIMIT_STATUS:
                        # An earlier attempt may have been accepted with its
                        # answer lost, and this 403 is then the camera
                        # declining because of that push of ours.
                        status = None
                    self._record_push(rtmps_url, status, local=local)
                return True
            except Exception as err:
                # A request that may have reached the camera can have started
                # a push, and in testing a push outlived the session that
                # started it. Only a camera that was never reached (not
                # connected) is sure to have started nothing.
                maybe_sent = maybe_sent or isinstance(
                    err, (NanitRequestTimeout, NanitTransportError)
                )
                if attempt < _STREAM_START_ATTEMPTS:
                    _LOGGER.debug(
                        "PUT_STREAMING attempt %d/%d failed for camera %s, retrying in %.0fs",
                        attempt,
                        _STREAM_START_ATTEMPTS,
                        self._camera.uid,
                        _STREAM_RETRY_DELAY,
                    )
                    await asyncio.sleep(_STREAM_RETRY_DELAY)
                else:
                    _LOGGER.warning(
                        "PUT_STREAMING failed after %d attempts for camera %s",
                        _STREAM_START_ATTEMPTS,
                        self._camera.uid,
                        exc_info=True,
                    )
        return False

    async def _async_send_put_streaming(
        self, rtmps_url: str | None, reconnect_on_failure: bool
    ) -> object:
        """Send one PUT_STREAMING, degrading gracefully on older aionanit wheels.

        Returns what the client returned, the camera's status on current
        aionanit.
        """
        if not reconnect_on_failure:
            try:
                return await self._camera.async_start_streaming(
                    rtmps_url=rtmps_url, reconnect_on_failure=False
                )
            except TypeError as err:
                if "reconnect_on_failure" not in str(err):
                    raise
                _LOGGER.debug(
                    "Nanit client does not support best-effort PUT_STREAMING; "
                    "falling back to default send for camera %s",
                    self._camera.uid,
                )
        try:
            return await self._camera.async_start_streaming(rtmps_url=rtmps_url)
        except TypeError as err:
            if "rtmps_url" not in str(err):
                raise
            _LOGGER.debug(
                "Nanit client does not support explicit RTMPS URL reuse; "
                "falling back to legacy stream start for camera %s",
                self._camera.uid,
            )
            await self._camera.async_start_streaming()
            return None

    @callback
    def _record_push(self, url: str, status: object, *, local: bool) -> None:
        """Remember the push the camera accepted, so it can be stopped by name.

        In testing the camera serves one push per client and declines a
        start (403) while ours is live, keeping the push it had. So only an
        accepted or unknown answer is recorded, and an accepted one also
        means the other kind of push is gone. A cloud 403 while the record
        is still current only renews the record's clock, whatever URL it
        was for (every cloud URL we send is ours, and it moves on when the
        source is renewed): a watched push gets that 403 on every keepalive,
        and forgetting it while live brings #190 back. A record past its
        lifetime is never brought back.
        """
        if isinstance(status, int) and status != 200:
            if (
                status == STREAM_LIMIT_STATUS
                and not local
                and self._live_cloud_push_url() is not None
            ):
                self._cloud_push_at = time.monotonic()
                self._persist_cloud_push()
            return
        if local:
            self._local_push_url = url
            self._derived_stop_attempts = 0
            if status == 200:
                self._cloud_push_url = None
        else:
            self._cloud_push_url = url
            self._cloud_push_at = time.monotonic()
            # A stop already under way must not clear this newer record.
            self._cloud_push_generation += 1
            if status == 200:
                self._local_push_url = None
        self._persist_cloud_push()

    async def _async_stop_push(self, url: str) -> bool:
        """Ask the camera to stop pushing to ``url``. Best effort.

        Doesn't reconnect after a failed send, and never logs the error text,
        which could carry the URL and its token. Only a 200, or an answer
        with no status, counts as stopped.
        """
        stopped, _reached = await self._async_send_stop(url)
        return stopped

    async def _async_send_stop(self, url: str) -> tuple[bool, bool]:
        """Stop a push like _async_stop_push, also saying whether it reached the camera.

        Reached means answered, or timed out while the control session was
        connected (the camera answers a stop for a push it isn't making very
        late). A timeout with the session down may have been spent waiting to
        reconnect, before anything was sent.
        """
        connected = getattr(self._camera, "connected", True) is True
        try:
            async with asyncio.timeout(ACK_TIMEOUT):
                status = await self._camera.async_stop_streaming(
                    rtmps_url=url, reconnect_on_failure=False
                )
        except (TimeoutError, NanitRequestTimeout):
            _LOGGER.debug("Timed out stopping a push for camera %s", self._camera.uid)
            return False, connected
        except TypeError as err:
            if "rtmps_url" not in str(err):
                _LOGGER.debug("Could not stop a push for camera %s: TypeError", self._camera.uid)
                return False, False
            if not self._warned_stop_unsupported:
                self._warned_stop_unsupported = True
                _LOGGER.warning(
                    "The installed aionanit can't stop a stream by URL, so camera %s may "
                    "stay on the cloud stream after a fallback. Reinstall the integration",
                    self._camera.uid,
                )
            return False, False
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug(
                "Could not stop a push for camera %s: %s", self._camera.uid, type(err).__name__
            )
            return False, False
        if isinstance(status, int) and status != 200:
            _LOGGER.debug("Camera %s declined to stop a push: %s", self._camera.uid, status)
            return False, True
        _LOGGER.debug("Stopped a push for camera %s", self._camera.uid)
        return True, True

    @callback
    def _stop_cloud_push(self) -> None:
        """Start stopping our cloud push in the background, once at a time."""
        url = self._live_cloud_push_url()
        hass = getattr(self, "hass", None)
        if url is None or hass is None or self._shutting_down:
            # The shutdown stop is the only one sent once it has begun.
            return
        if self._cloud_stop_task is not None and not self._cloud_stop_task.done():
            return
        self._cloud_stop_task = hass.async_create_task(
            self._async_stop_cloud_push(url, self._cloud_push_generation),
            name=f"nanit_stop_cloud_push_{self._camera.uid}",
        )

    async def _async_stop_cloud_push(self, url: str, generation: int) -> None:
        if not await self._async_stop_push(url):
            return
        self._push_stopped_at = time.monotonic()
        if self._cloud_push_generation == generation:
            self._cloud_push_url = None
            self._persist_cloud_push()

    async def _async_wait_for_cloud_stop(self) -> None:
        task = self._cloud_stop_task
        if task is not None and not task.done():
            await asyncio.wait((task,))

    async def _async_release_cloud_push(self) -> None:
        """Stop our cloud push and wait for it before a local PUT_STREAMING.

        The camera declines a new push while ours is live, so the local
        request must not overtake the stop. A stop already under way is
        awaited first. If a push is still recorded after it (the stop failed,
        or it was for an older URL), one more stop is sent. Each is bounded
        by ACK_TIMEOUT.
        """
        await self._async_wait_for_cloud_stop()
        if self._live_cloud_push_url() is not None:
            self._stop_cloud_push()
            await self._async_wait_for_cloud_stop()

    def _restore_cloud_push(self, stored: object) -> None:
        """Bring back a cloud push recorded before a restart, if it may still run."""
        if not isinstance(stored, Mapping):
            return
        url, at = stored.get("url"), stored.get("at")
        if not isinstance(url, str) or not url or not isinstance(at, int | float):
            return
        # The push may have been renewed up to a persist interval after the
        # stored time, so it is treated as that much younger. A clock behind
        # at boot (no RTC before NTP) reads as no time passed.
        stored_age = time.time() - at
        age = max(0.0, stored_age - _CLOUD_PUSH_PERSIST_INTERVAL)
        if age > _CLOUD_PUSH_LIFETIME:
            return
        self._cloud_push_url = url
        self._cloud_push_at = time.monotonic() - age
        _LOGGER.debug(
            "Restored camera %s's cloud push, stored %.0f s ago and treated as %.0f s old,"
            " to stop it by name",
            self._camera.uid,
            stored_age,
            age,
        )

    @callback
    def _persist_cloud_push(self) -> None:
        """Store the cloud push record in the entry data, so a restart keeps it.

        A renewal of the same URL is written at most once per
        _CLOUD_PUSH_PERSIST_INTERVAL.
        """
        entry = getattr(self.coordinator, "config_entry", None)
        hass = getattr(self, "hass", None)
        if not isinstance(entry, ConfigEntry) or hass is None:
            return
        stored = entry.data.get(ENTRY_CLOUD_PUSH)
        pushes = dict(stored) if isinstance(stored, Mapping) else {}
        uid = self._camera.uid
        old = pushes.get(uid)
        url = self._cloud_push_url
        if url is None:
            if old is None:
                return
            del pushes[uid]
        else:
            at = time.time() - (time.monotonic() - self._cloud_push_at)
            if (
                isinstance(old, Mapping)
                and old.get("url") == url
                and isinstance(old.get("at"), int | float)
                and at - old["at"] < _CLOUD_PUSH_PERSIST_INTERVAL
            ):
                return
            pushes[uid] = {"url": url, "at": at}
        hass.config_entries.async_update_entry(entry, data={**entry.data, ENTRY_CLOUD_PUSH: pushes})

    def _live_cloud_push_url(self) -> str | None:
        """Return our recorded cloud push, forgetting one that ran out on its own."""
        if (
            self._cloud_push_url is not None
            and time.monotonic() - self._cloud_push_at > _CLOUD_PUSH_LIFETIME
        ):
            self._cloud_push_url = None
        return self._cloud_push_url

    def _push_just_stopped(self) -> bool:
        """Return True right after we stopped a push, cloud or local."""
        return time.monotonic() - self._push_stopped_at < _STOP_SETTLE_WINDOW

    # ------------------------------------------------------------------
    # Local streaming
    # ------------------------------------------------------------------

    @callback
    def _update_local_accepting(self) -> None:
        """Turn local consumers away at once while the camera can't push."""
        local = self._local
        if local is None:
            return
        data = self.coordinator.data
        connected = data is None or data.connection.state is ConnectionState.CONNECTED
        # Readers get a 503 at once while the camera can't be asked to push.
        accepting = (
            self.is_on
            and local.active
            and connected
            and not self._shutting_down
            and not self._sleep_requested
        )
        local.channel.accepting = accepting
        if not self.is_on:
            local.channel.close_subscribers()

    @callback
    def _close_local_subscribers(self) -> None:
        """Make local consumers reconnect, as a fresh cloud URL would."""
        if self._local is not None:
            self._local.channel.close_subscribers()

    async def _async_local_start(self) -> bool:
        """Start the camera's push for the receiver's first subscriber.

        One best-effort PUT_STREAMING, then a short wait for the camera to
        publish. Also run by a trial at a cooldown end, with the cooldown
        still in force. A miss of any kind moves the camera to the cloud
        stream for a cooldown. Only a clean miss (the camera acked and nothing
        ever connected) counts toward pausing local streaming.

        A camera that already streams to as many apps as it allows answers
        STREAM_LIMIT_STATUS. That says nothing about the network, so it is
        never a strike. It still grows the backoff: the slot can stay taken
        for hours (other apps watching overnight), and a retry every
        cooldown would stall the viewer each time. Our own cloud push is
        stopped first (best effort), so it shouldn't be what holds the slot,
        and a 403 right after that stop gets one more try in case the camera
        is still winding the push down.

        Connections are counted per peer once the camera's address is
        learned from an earlier publish, so a LAN scanner or another camera
        landing in the window doesn't disguise a miss.
        Without a known address the server-wide counts are the best signal.
        """
        local = self._local
        if (
            local is None
            or self._shutting_down
            or not self.is_on
            or not (local.active or self._local_trial_running())
        ):
            return False
        data = self.coordinator.data
        if data is not None and data.connection.state is not ConnectionState.CONNECTED:
            # The relay is reconnecting (HA starting, a token refresh). The
            # request would just time out, so end this read quietly: the
            # player retries, by when the camera is reachable again.
            return False
        server = local.owner.server
        peer = local.channel.publisher_peer
        if peer is not None:
            # asyncio reports peer addresses in canonical form.
            try:
                peer = str(ipaddress.ip_address(peer))
            except ValueError:
                peer = None

        def counts() -> tuple[int, int]:
            if peer is None:
                return server.connection_attempts, server.protocol_failures
            return server.attempts_by_peer.get(peer, 0), server.failures_by_peer.get(peer, 0)

        attempts_before, failures_before = counts()
        try:
            url, host = await local.async_publish_url()
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Nanit local streaming has no address to advertise: %s", err)
            # Usually lasting (no routable address), so it grows the backoff.
            self._fall_back_to_cloud("no local address to advertise")
            return False
        await self._async_release_cloud_push()

        async def put() -> object:
            # Put to sleep while this start waited (on the address, the cloud
            # push release or the settle delay): a sleeping camera gets no
            # request (#277).
            if not self.is_on or self._sleep_requested:
                raise _CameraAsleepError
            # aionanit leaves a late ACK to resolve a future nobody awaits,
            # which is harmless.
            async with asyncio.timeout(ACK_TIMEOUT):
                return await self._camera.async_start_streaming(
                    rtmps_url=url, reconnect_on_failure=False
                )

        try:
            status = await put()
            if status == STREAM_LIMIT_STATUS and self._push_just_stopped():
                await asyncio.sleep(_STOP_SETTLE_DELAY)
                status = await put()
        except _CameraAsleepError:
            # Sleep stopped this start, not the camera, so nothing to fall back
            # from: sleep turns readers away, and waking serves local again.
            return False
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Local PUT_STREAMING failed for camera %s: %s", self._camera.uid, err)
            self._fall_back_to_cloud("camera did not accept the local stream request")
            return False
        self._record_push(url, status, local=True)
        if not isinstance(status, int):
            status = None  # unknown: judge by whether the camera connects
        busy = status == STREAM_LIMIT_STATUS
        if status is not None and status != 200 and not busy:
            _LOGGER.debug(
                "Camera %s declined the local stream request: %s", self._camera.uid, status
            )
            self._fall_back_to_cloud(f"camera declined the local stream request ({status})")
            return False

        if await local.channel.wait_for_publish(BUSY_PUBLISH_WAIT if busy else PUBLISH_WAIT):
            return True  # _handle_local_publish cleared the strikes

        if busy:
            reason = "the camera is already streaming to as many apps as it allows"
            _LOGGER.info("Nanit local stream for %s skipped: %s", self._camera.uid, reason)
            # Our own WebRTC views hold slots too; they end when the views
            # close, so they don't count toward the backoff.
            own_sessions = (
                self._native_provider is not None and self._native_provider.session_count > 0
            )
            self._fall_back_to_cloud(reason, count_miss=not own_sessions)
            return False

        if not self.is_on:
            # Put to sleep while we waited: not the network's fault.
            self._fall_back_to_cloud("camera went to sleep", count_miss=False)
            return False
        attempts_after, failures_after = counts()
        if attempts_after > attempts_before:
            if failures_after > failures_before:
                local.owner.record_protocol_failure()
            reason = "a connection arrived but never published"
        else:
            local.owner.record_strike(host)
            reason = "the camera never connected"
        _LOGGER.info("Nanit local stream for %s missed: %s", self._camera.uid, reason)
        self._fall_back_to_cloud(reason)
        return False

    @callback
    def _fall_back_to_cloud(self, reason: str, *, count_miss: bool = True) -> None:
        """Move this camera to the cloud stream for the cooldown.

        The mode flips at once. Moving a running HLS stream to the cloud
        happens in the background, so the FLV request that triggered the
        miss is not held open through the cloud start's retries.
        """
        local = self._local
        if local is None:
            return
        local.start_cooldown(reason, count_miss=count_miss)
        local.channel.accepting = False
        # Published at once with WebRTC taken off first, or just before
        # go2rtc's viewers are told if it plays the cloud stream. That can be
        # before the HLS stream below has moved. A card remount before the move
        # is fine: it joins the same stream, whose playlist waits for the cloud
        # segments.
        self._write_route_state()
        if self._cached_stream_source is None and self._cloud_viewers():
            # Dropped by a reset while the last cooldown had run out by the
            # clock, so nothing read it again and no keepalive is due.
            self._restart_cloud_webrtc()
        self._schedule_local_cooldown_end(max(0.0, local.cooldown_until - time.monotonic()))
        stream = self.stream
        hass = getattr(self, "hass", None)
        cached = self._cached_stream_source
        if (
            self._local_trial_running()
            and cached is not None
            and (stream is None or stream.source == cached)
        ):
            # A trial missed while the stream (or only viewers outside it,
            # such as HomeKit) stayed on the cloud. Nothing to move, but the
            # trial may have stopped our push, so it is asked for again.
            if (
                hass is not None
                and self.is_on
                and (self._local_fallback_task is None or self._local_fallback_task.done())
            ):
                self._local_fallback_task = hass.async_create_task(
                    self._async_resend_cloud_push(cached),
                    name=f"nanit_local_fallback_{self._camera.uid}",
                )
            return
        if stream is not None and not stream.outputs():
            # An idle HLS stream keeps the FLV URL forever (HA never asks for
            # the source again), so drop it and the next viewer gets the cloud.
            self._invalidate_stream("local stream unavailable")
            return
        if hass is None or stream is None or not self.is_on:
            return
        if self._local_fallback_task is None or self._local_fallback_task.done():
            self._local_fallback_task = hass.async_create_task(
                self._async_move_hls_to_cloud(),
                name=f"nanit_local_fallback_{self._camera.uid}",
            )

    async def _async_resend_cloud_push(self, source: str) -> None:
        """Ask for the cloud push the running stream already plays."""
        if not await self._async_start_streaming_safe(source, reconnect_on_failure=False):
            return
        if self._local_reclaimed_stream(after_put=True):
            return
        self._schedule_stream_keepalive_timer()

    async def _async_move_hls_to_cloud(self) -> None:
        """Point a running HLS stream at the cloud URL.

        WebRTC viewers are moved by the provider refresh that the route change
        started, or lost WebRTC with it, so the HLS stream is the only player
        to move here.
        """
        stream = self.stream
        if stream is None or self._local_reclaimed_stream():
            return
        try:
            source = await self._camera.async_get_stream_rtmps_url()
        except Exception:
            _LOGGER.debug("Could not build the cloud URL after a local miss", exc_info=True)
            return
        if not await self._async_start_streaming_safe(source, reconnect_on_failure=False):
            return
        if self._local_reclaimed_stream(after_put=True) or self.stream is not stream:
            return  # a discarded stream would take the switch as a restart
        self._cache_cloud_source(source)
        self._switch_stream_source(stream, source)

    def _local_reclaimed_stream(self, *, after_put: bool = False) -> bool:
        """Hand the stream to local if local took over while a cloud task waited.

        This can happen without the cooldown-end handler having run first,
        when the pause lapses by the wall clock before its timer fires (a
        host suspend). Finishing the move here keeps the stream from being
        left half switched. A lapsed cooldown doesn't mean the camera
        publishes, so a watched cloud stream gets a trial first, and the
        cloud request stands until it decides (False is returned).
        """
        if self._local is None or not self._local.active:
            return False
        self._handle_local_cooldown_end()
        if not self._local.active:
            return False
        if after_put and self._local.channel.consumer_count:
            # The cloud request already went out and took the push away from
            # local readers, so point the camera back at them right away.
            self._handle_local_keepalive()
        return True

    @callback
    def _write_route_state(self) -> None:
        """Publish stream_route once the entity is in Home Assistant.

        A changed route refreshes the WebRTC provider first, and the refresh
        writes the state.
        """
        if getattr(self, "hass", None) is None or not self.entity_id or not self.platform:
            return
        route = self._stream_route()
        if self._cloud_webrtc and route != self._seen_route:
            # A register under way may have read the source of the other route,
            # also when the route is back by the time it ends.
            self._seen_route = route
            self._rebind_requests += 1
        if route == "cloud":
            # WebRTC is gone before anyone sees the cloud route. If go2rtc can
            # play it, the route task publishes it and then tells the viewers.
            self._detach_provider_for_cloud()
            if not self._go2rtc_plays_cloud():
                self._published_route = "cloud"
        if route == self._published_route:
            self.async_write_ha_state()
        if self._detached_providers or self._go2rtc_plays_cloud() or not self._route_settled(route):
            self._ensure_route_task()

    @callback
    def _ensure_route_task(self) -> None:
        if self._removed or getattr(self, "hass", None) is None:
            return
        if self._route_refresh_task is None or self._route_refresh_task.done():
            self._route_refresh_task = self.hass.async_create_task(
                self._async_publish_route(), name=f"nanit_publish_route_{self._camera.uid}"
            )

    async def _async_publish_route(self) -> None:
        """Tell detached providers, and refresh until the provider fits the route."""
        try:
            while not self._removed:
                await self._async_unregister_detached()
                if self._route_settled(self._stream_route()):
                    # A cooldown can run out by the clock before its timer
                    # fires, and a view opened then is on a route that was
                    # never moved to. A camera asleep refuses new offers, so
                    # its viewers are told when it wakes. A rotated camera's
                    # are told only here then, since its refresh tells nobody.
                    if self.is_on and (self._go2rtc_plays_cloud() or self._rotated):
                        self._tell_moved_viewers(unregistered=False)
                    return
                await self.async_refresh_providers()
        except Exception:
            # Fails safe, with no provider or one that plays both routes. The
            # next route change tries again, so a camera that stays local keeps
            # HLS only until then.
            _LOGGER.exception("Error updating the WebRTC provider for %s", self.entity_id)

    def _route_settled(self, route: str) -> bool:
        """Whether the provider was last picked for ``route`` and it is published.

        A go2rtc kept across routes also has to be registered for this one.
        """
        if self._go2rtc_plays_cloud() and self._registered_route != route:
            return False
        return route == self._settled_route == self._published_route

    @callback
    def _schedule_local_cooldown_end(self, delay: float = COOLDOWN) -> None:
        if self._cancel_local_cooldown_timer is not None:
            self._cancel_local_cooldown_timer()
        hass = getattr(self, "hass", None)
        if hass is None:
            self._cancel_local_cooldown_timer = None
            return
        self._cancel_local_cooldown_timer = async_call_later(
            hass, delay, self._handle_local_cooldown_end
        )

    @callback
    def _handle_local_cooldown_end(self, _now: object = None) -> None:
        """Move the camera back to local streaming (cooldown or pause over).

        While someone watches the cloud stream and the camera isn't already
        publishing locally, local is tried first (_start_local_trial) and this
        runs again once the camera publishes.

        The camera has one push target for all of Home Assistant, so the
        cloud stream is wound down here instead of waiting for it to idle
        (a preloaded or always-on stream never does), and the camera is told
        to stop pushing to the cloud URL. A watched HLS stream is switched
        in place to the local URL. The cached cloud URL and its timers are
        dropped so nothing later moves the push back. The Nanit card remounts
        its player when the route turns local. WebRTC viewers on the cloud
        URL are moved by the provider refresh _write_route_state starts.
        """
        if self._cancel_local_cooldown_timer is not None:
            # Also reached early, from the repair's retry or the pause end.
            self._cancel_local_cooldown_timer()
            self._cancel_local_cooldown_timer = None
        local = self._local
        if local is None or self._shutting_down:
            return
        self._update_local_accepting()
        if not local.active:
            return
        if not local.channel.publishing:
            if self._local_trial_running():
                # Another end during the trial (its hold timer, the repair's
                # retry) leaves the outcome to it.
                return
            if self._cloud_stream_watched():
                self._start_local_trial()
                return
        self._write_route_state()
        # A cloud task already waiting would move the stream back to cloud.
        for task in (self._local_fallback_task, self._stream_refresh_task):
            if task is not None and not task.done() and task is not asyncio.current_task():
                task.cancel()
        # Stop our cloud push now rather than at the next local request: a
        # watched or preloaded stream never goes idle on its own, and an idle
        # camera frees the slot for Nanit's own apps instead of holding it for
        # up to 20 minutes.
        self._stop_cloud_push()
        if self._cached_stream_source is not None:
            self._expire_stream_source()
            keepalive = self._stream_keepalive_task
            if keepalive is not None and not keepalive.done():
                # A cloud keepalive in flight would point the camera back.
                keepalive.cancel()
            if local.channel.consumer_count:
                # The keepalive timer is shared, and local readers still need it.
                self._schedule_stream_keepalive_timer()
        stream = self.stream
        flv_url = local.flv_url()
        # Keyed on what the stream plays, not on the cached URL: a failed
        # cloud renewal leaves the stream on the old URL with nothing cached.
        if stream is None or stream.source == flv_url:
            return
        if stream.outputs() and self.is_on:
            self._switch_stream_source(stream, flv_url)
        else:
            # Drop only the idle HLS stream: local readers are already on
            # the URL we're switching to and keep the shared keepalive.
            self._drop_idle_stream(stream)

    def _cloud_stream_watched(self) -> bool:
        """Return True when someone may be watching the cloud stream.

        HLS viewers show as outputs of a stream not on the local URL. go2rtc's
        WebRTC viewers, HomeKit and other stream_source() readers pull the
        cloud URL directly and aren't counted here, so a live cloud push of
        ours stands in for them.
        """
        if not self.is_on or self._local is None:
            return False
        stream = self.stream
        if stream is not None and stream.source != self._local.flv_url() and stream.outputs():
            return True
        return self._live_cloud_push_url() is not None

    @callback
    def _start_local_trial(self) -> None:
        """Try local in the background before moving anyone off the cloud.

        The cooldown stays in force while the camera is asked to push locally,
        so viewers keep the cloud stream and new ones are handed it. A publish
        ends the cooldown through _handle_local_publish, and only then is the
        running stream switched, to a URL that already plays. A miss starts
        the next cooldown with the stream left alone.
        """
        local = self._local
        hass = getattr(self, "hass", None)
        if local is None or hass is None:
            return
        local.cooldown_until = time.monotonic() + _LOCAL_TRIAL_HOLD
        self._update_local_accepting()
        # The route is cloud again for the trial, so WebRTC goes first, as on
        # any move to cloud. A provider registered while the cooldown had
        # lapsed (a host suspend) would otherwise be offered the cloud URL. A
        # go2rtc that plays the cloud stream stays, registered for it again.
        self._write_route_state()
        # Ends the hold if the trial gives up without an outcome (the relay
        # reconnecting), and is replaced by a miss's own cooldown.
        self._schedule_local_cooldown_end(_LOCAL_TRIAL_HOLD)
        self._local_trial_task = hass.async_create_task(
            self._async_local_trial(local),
            name=f"nanit_local_trial_{self._camera.uid}",
        )

    async def _async_local_trial(self, local: LocalStreamCamera) -> None:
        """Ask the camera to push locally. The outcome is handled elsewhere."""
        _LOGGER.debug(
            "Cloud stream for %s is being watched, trying local before switching",
            self._camera.uid,
        )
        # Through the channel, so a reader let in meanwhile (the repair's
        # retry ends the cooldown) shares this start instead of sending another.
        await local.channel.ensure_publishing()

    def _local_trial_running(self) -> bool:
        """Return True while a cooldown-end trial is under way."""
        task = self._local_trial_task
        return task is not None and not task.done()

    async def _async_wait_for_local_trial(self, timeout: float) -> None:
        """Wait for a running trial, at most ``timeout``."""
        task = self._local_trial_task
        if task is not None and not task.done():
            await asyncio.wait((task,), timeout=timeout)

    def _attach_local(self) -> None:
        """Connect the entity to its receiver channel and local-stream state."""
        local = self._local
        if local is None:
            return
        local.channel.start_callback = self._async_local_start
        local.channel.on_consumers_changed = self._handle_local_consumers
        local.channel.on_publish = self._handle_local_publish
        local.on_mode_changed = self._handle_local_cooldown_end
        local.on_route_changed = self._write_route_state

    @callback
    def _handle_local_publish(self) -> None:
        """Any accepted push proves the path works, asked for or not."""
        self._local_idle_delay = _LOCAL_IDLE_STOP_AFTER
        if self._local is not None and not self._local.channel.consumer_count:
            # A push nobody asked for, such as one that outlived an HA restart.
            # A long recheck left over from an earlier push is replaced.
            self._cancel_local_idle_stop()
            self._arm_local_idle_stop()
        if self._local is not None:
            self._local.owner.record_success()
            self._local.record_publish()
            if not self._local.active:
                # The path works after all, so end the cooldown too.
                self._local.end_cooldown()
            elif self._local_trial_running():
                # The cooldown was ended under the trial (the repair's retry),
                # so the handover it was waiting for happens here.
                self._handle_local_cooldown_end()

    @callback
    def _handle_local_consumers(self, count: int) -> None:
        """Start the keepalive for local consumers, the idle stop without."""
        if count:
            self._cancel_local_idle_stop()
            self._local_idle_delay = _LOCAL_IDLE_STOP_AFTER
            if self._cancel_stream_keepalive_timer is None:
                self._schedule_stream_keepalive_timer()
            return
        self._arm_local_idle_stop()

    @callback
    def _arm_local_idle_stop(self) -> None:
        hass = getattr(self, "hass", None)
        if (
            hass is None
            or self._removed
            or self._shutting_down
            or self._cancel_local_idle_timer is not None
        ):
            return
        self._cancel_local_idle_timer = async_call_later(
            hass, self._local_idle_delay, self._handle_local_idle
        )

    @callback
    def _cancel_local_idle_stop(self) -> None:
        if self._cancel_local_idle_timer is not None:
            self._cancel_local_idle_timer()
            self._cancel_local_idle_timer = None

    @callback
    def _handle_local_idle(self, _now: object = None) -> None:
        """Stop the camera's push to the receiver after it went unread."""
        self._cancel_local_idle_timer = None
        local = self._local
        if local is None or local.channel.consumer_count:
            return
        if not local.channel.publishing:
            # Nothing to stop, and the camera answers a stop for a push it
            # isn't making very late, which could end the next one.
            return
        if self._local_stop_task is not None and not self._local_stop_task.done():
            return
        self._local_stop_task = self.hass.async_create_task(
            self._async_stop_idle_local_push(),
            name=f"nanit_stop_idle_local_push_{self._camera.uid}",
        )

    async def _async_stop_idle_local_push(self) -> None:
        local = self._local
        if local is None:
            return
        url = self._local_push_url
        if url is None:
            # A push that outlived an HA restart was asked for by the old
            # process. The receiver hands out the same URL to the same host.
            if self._derived_stop_attempts >= _DERIVED_STOP_ATTEMPTS:
                _LOGGER.debug(
                    "Camera %s keeps pushing to the receiver unread, and our stops did not end it",
                    self._camera.uid,
                )
                return
            try:
                url, _host = await local.async_publish_url()
            except Exception as err:  # noqa: BLE001
                _LOGGER.debug("No local URL to stop the push with: %s", err)
                self._arm_local_idle_recheck()
                return
        if local.channel.consumer_count or not local.channel.publishing:
            return  # a viewer arrived, or the push ended, while we got here
        derived = url != self._local_push_url
        stopped, reached = await self._async_send_stop(url)
        if reached:
            self._local_stop_reached_at = time.monotonic()
        if stopped:
            self._push_stopped_at = time.monotonic()
            if self._local_push_url == url:
                self._local_push_url = None
        if derived and reached:
            # A send that never left says nothing about the URL. One that
            # reached the camera counts, answered or not: a stop naming a push
            # the camera isn't making is answered about 70 s late.
            self._derived_stop_attempts += 1
        # Checked again later: a stop can fail, or be answered and ignored.
        self._arm_local_idle_recheck()

    @callback
    def _arm_local_idle_recheck(self) -> None:
        if self._local is None or self._local.channel.consumer_count:
            return
        self._local_idle_delay = min(self._local_idle_delay * 2, _LOCAL_IDLE_RECHECK_MAX)
        self._arm_local_idle_stop()

    @callback
    def _handle_local_keepalive(self) -> None:
        """Re-send the local push URL while anyone reads the local stream."""
        local = self._local
        if local is None:
            return
        channel = local.channel
        if not channel.consumer_count or not self.is_on or not local.active:
            return
        data = self.coordinator.data
        if data is not None and data.connection.state is not ConnectionState.CONNECTED:
            # The CONNECTED transition calls the keepalive again.
            self._schedule_stream_keepalive_timer()
            return
        if self._stream_keepalive_task is None or self._stream_keepalive_task.done():
            self._stream_keepalive_task = self.hass.async_create_task(
                self._async_local_keepalive(),
                name=f"nanit_local_keepalive_{self._camera.uid}",
            )
        self._schedule_stream_keepalive_timer()

    async def _async_local_keepalive(self) -> bool:
        local = self._local
        if local is None:
            return False
        try:
            url, _host = await local.async_publish_url()
        except Exception as err:  # noqa: BLE001
            # Nothing to advertise this time. The camera is still pushing, so
            # unlike the first start this is not a miss, and the next tick retries.
            _LOGGER.debug("Nanit local keepalive has no address to advertise: %s", err)
            return False
        await self._async_release_cloud_push()
        if not self.is_on:
            # Put to sleep while we waited: a sleeping camera gets no request (#277).
            return False
        return await self._async_start_streaming_safe(url, reconnect_on_failure=False, local=True)

    # ------------------------------------------------------------------
    # Snapshot (with caching)
    # ------------------------------------------------------------------

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return a still image, using a cached snapshot when possible.

        Cache strategy:
        - Fresh cache (< TTL): return immediately.
        - Stale cache (> TTL): attempt a fresh fetch; return stale on failure.
        - No cache: fetch synchronously.

        A background prefetch is scheduled when the cache reaches
        ``_SNAPSHOT_PREFETCH_AGE`` so subsequent requests hit a warm cache.

        A failed cloud fetch may also start a background frame grab from the
        live stream (see ``_maybe_start_stream_still``): from a stream Home
        Assistant already runs, or with stream stills on, from one it starts.
        The request never waits for it.
        """
        if not self.is_on:
            return None

        now = time.monotonic()
        cache_age = now - self._cached_snapshot_at

        if self._cached_snapshot is not None and cache_age < _SNAPSHOT_CACHE_TTL:
            if cache_age >= _SNAPSHOT_PREFETCH_AGE:
                self.hass.async_create_background_task(
                    self._async_refresh_snapshot(),
                    name=f"nanit_snapshot_refresh_{self._camera.uid}",
                )
            return self._cached_snapshot

        fresh = await self._async_fetch_snapshot()
        if fresh is not None:
            return fresh

        self._maybe_start_stream_still()
        return self._cached_snapshot

    async def _async_refresh_snapshot(self) -> None:
        """Background task: update the snapshot cache without blocking callers."""
        await self._async_fetch_snapshot()

    async def _async_fetch_snapshot(self) -> bytes | None:
        """Fetch a snapshot from the cloud and update the cache."""
        try:
            image = await self._camera.async_get_snapshot()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Failed to fetch snapshot for %s", self._camera.uid)
            return None
        if image is not None:
            self._cached_snapshot = image
            self._cached_snapshot_at = time.monotonic()
            # A working cloud ends any streak of failed stream stills.
            self._stream_still_failures = 0
        return image

    # ------------------------------------------------------------------
    # Stills from the live stream (opt-in)
    # ------------------------------------------------------------------

    def _stream_still_retry_delay(self) -> float:
        """Return the wait after the last attempt, doubled per failure in a row."""
        doublings = min(max(self._stream_still_failures - 1, 0), _STREAM_STILL_MAX_DOUBLINGS)
        return float(min(_STREAM_STILL_RETRY_DELAY * 2**doublings, _STREAM_STILL_RETRY_CAP))

    @callback
    def _maybe_start_stream_still(self) -> None:
        """Start one background frame grab if the cached image is too old.

        Called only after the cloud snapshot failed. With stream stills off,
        a grab only reads a stream Home Assistant already runs (preload or a
        viewer), which sends nothing to the camera, so a cached image older
        than the cloud TTL is replaced then, not only one older than ten
        minutes. At most one grab runs
        per camera, the next one waits out the retry delay after the last one
        ended, and a camera that is asleep or unreachable is left alone.
        """
        running = self._running_stream() is not None
        if not self._stream_stills and not running:
            return
        if self._stream_still_task is not None and not self._stream_still_task.done():
            return
        if not self.is_on or self._sleep_requested or not self.available:
            return
        now = time.monotonic()
        max_age = _SNAPSHOT_CACHE_TTL if running else _STREAM_STILL_MAX_AGE
        if self._cached_snapshot is not None and now - self._cached_snapshot_at < max_age:
            return
        if (
            self._stream_still_finished_at is not None
            and now - self._stream_still_finished_at < self._stream_still_retry_delay()
        ):
            return
        # Not eager: the image request must never run any of the grab inline.
        self._stream_still_task = self.hass.async_create_background_task(
            self._async_run_stream_still(),
            name=f"nanit_stream_still_{self._camera.uid}",
            eager_start=False,
        )

    def _running_stream(self) -> Stream | None:
        """Return Home Assistant's own stream while it serves HLS (preload or a viewer).

        A recorder alone does not count: reading a frame adds an HLS output,
        which would keep the stream and its keepalive going after the
        recording ends.
        """
        stream = self.stream
        if stream is not None and "hls" in stream.outputs():
            return stream
        return None

    @callback
    def _cancel_stream_still(self) -> None:
        """Cancel a running grab, e.g. because the camera is going to sleep."""
        task = self._stream_still_task
        if task is not None and not task.done():
            task.cancel()
        self._stream_still_task = None

    async def _async_ffmpeg_found(self) -> bool:
        """Return whether the ffmpeg binary exists, checked once per run.

        Home Assistant OS and Container ship ffmpeg. A Core install may not,
        and without this check every grab would send PUT_STREAMING for
        nothing and ha-ffmpeg would log an error. The check is shared by all
        cameras, so a missing binary is reported once.
        """
        check: asyncio.Task[bool] | None = self.hass.data.get(_FFMPEG_CHECK)
        if check is None:
            check = self.hass.async_create_task(
                _async_check_ffmpeg(self.hass), name="nanit_stream_still_ffmpeg_check"
            )
            self.hass.data[_FFMPEG_CHECK] = check
        try:
            # Shielded: cancelling one grab must not cancel the shared check.
            return await asyncio.shield(check)
        except Exception as err:  # noqa: BLE001
            # A check that could not run (e.g. the executor shutting down) is
            # not a verdict. Drop it so a later grab checks again.
            if self.hass.data.get(_FFMPEG_CHECK) is check:
                self.hass.data.pop(_FFMPEG_CHECK)
            _LOGGER.debug("Could not check for ffmpeg: %s", type(err).__name__)
            return False

    def _stream_still_failed(self, reason: str) -> None:
        """Count a failed grab, and warn once when failures keep coming."""
        self._stream_still_failures += 1
        _LOGGER.debug("No still from camera %s: %s", self._camera.uid, reason)
        if self._stream_still_failures == _STREAM_STILL_WARN_AFTER:
            _LOGGER.warning(
                "Stills from the camera's stream keep failing for camera %s (last: %s). "
                "Retrying less often, up to every %.0f minutes",
                self._camera.uid,
                reason,
                _STREAM_STILL_RETRY_CAP / 60,
            )

    async def _async_run_stream_still(self) -> None:
        """Run one grab, and start the retry delay when it ends.

        A grab can take most of a minute (PUT_STREAMING retries on a slow
        camera, then the read), so the delay counts from its end rather than
        its start. The in-flight task check keeps grabs from overlapping
        meanwhile.
        """
        try:
            await self._async_grab_stream_still()
        finally:
            self._stream_still_finished_at = time.monotonic()

    async def _async_grab_stream_still(self) -> None:
        """Read one frame from the live stream into the snapshot cache.

        With a viewer of Home Assistant's own stream, the frame comes from that
        running stream and nothing is sent to the camera. The read waits for
        the next keyframe: without a new one Home Assistant hands back the
        last frame it decoded, so a stream stuck retrying would pass an old
        frame off as new, where this times out and counts a failure. Otherwise it is read
        with a one-shot ffmpeg process, not through the stream worker, so
        nothing keeps running afterwards. The read starts the camera's push
        like a viewer would: on the cloud, ``stream_source()`` sends
        PUT_STREAMING, and in local mode the receiver's first subscriber does.
        The cloud keepalive renews the push only while a stream has outputs,
        so a grab leaves the camera to stop pushing on its own about 20
        minutes later, and a local push is stopped 90 s after the grab.
        During a local cooldown each grab re-sends the cloud PUT_STREAMING,
        which keeps that push alive until the cooldown ends, when the push
        is stopped by name. A grab sends no STOPPED itself,
        since a viewer may be using the push it started. The source URL
        carries an access token and is never logged here.

        WebRTC (go2rtc) and HomeKit viewers do not use that stream, so for
        them the ffmpeg path runs and re-sends PUT_STREAMING, usually for the
        URL already cached. With stream stills off there is no ffmpeg path: a
        stream that stopped before the grab ran is left alone. With it on, that
        case reads with ffmpeg only if the cached image is older than
        ``_STREAM_STILL_MAX_AGE``.

        Cancelling this task cannot stop an ffmpeg read already under way,
        because Home Assistant shields that call. ffmpeg's stall timeout and
        ha-ffmpeg's own 15 second read timeout bound it.
        """
        if not self.is_on:
            # Put to sleep before the task ran. Not a failure.
            return
        stream = self._running_stream()
        if stream is not None:
            await self._async_read_still(
                partial(stream.async_get_image, wait_for_next_keyframe=True),
                "the running stream",
            )
            return
        if not self._stream_stills:
            return
        if (
            self._cached_snapshot is not None
            and time.monotonic() - self._cached_snapshot_at < _STREAM_STILL_MAX_AGE
        ):
            # Scheduled for a running stream that stopped before this ran.
            # Starting the camera's push still waits out the ten minutes.
            return

        if not await self._async_ffmpeg_found():
            return
        source = await self.stream_source()
        if source is None:
            if self.is_on and not self._sleep_requested:
                self._stream_still_failed("no stream source")
            return
        if not self.is_on:
            # Put to sleep while the source was being prepared.
            return
        await self._async_read_still(lambda: self._ffmpeg_read(source), "ffmpeg")

    def _ffmpeg_read(self, source: str) -> Awaitable[bytes | None]:
        """Start a one-frame ffmpeg read of ``source`` that ends on its own if it stalls.

        ha-ffmpeg takes input options in the same string as the input, so the
        URL is quoted to stay one argument whatever it holds.
        """
        stall_us = int(_STREAM_STILL_STALL_TIMEOUT * 1_000_000)
        return ffmpeg_get_image(self.hass, f"-rw_timeout {stall_us} -i {shlex.quote(source)}")

    async def _async_read_still(
        self, read: Callable[[], Awaitable[bytes | None]], via: str
    ) -> None:
        """Await one bounded frame read and store a frame in the snapshot cache."""
        try:
            async with asyncio.timeout(_STREAM_STILL_TIMEOUT):
                image = await read()
        except TimeoutError:
            self._stream_still_failed(f"timed out reading a frame from {via}")
            return
        except Exception as err:  # noqa: BLE001
            # The type only: the message or traceback could carry the URL.
            self._stream_still_failed(f"{type(err).__name__} reading a frame from {via}")
            return
        if not image:
            self._stream_still_failed(f"no frame from {via}")
            return
        self._cached_snapshot = image
        self._cached_snapshot_at = time.monotonic()
        self._still_info.last_taken = dt_util.utcnow()
        self._stream_still_failures = 0
        _LOGGER.debug("Took a still of camera %s from %s", self._camera.uid, via)

    # ------------------------------------------------------------------
    # On/off
    # ------------------------------------------------------------------

    def _raise_if_read_only(self) -> None:
        """Refuse a power change when the entry is in read-only mode."""
        if self._read_only:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="read_only",
            )

    async def async_turn_on(self) -> None:
        """Turn the camera on (disable sleep/standby mode)."""
        self._raise_if_read_only()
        async with self._power_lock:
            self._cancel_stream_still()
            self._invalidate_stream()
            self._restart_cloud_webrtc()
            await self._camera.async_set_settings(sleep_mode=False)

    async def async_turn_off(self) -> None:
        """Turn the camera off (enable sleep/standby mode)."""
        self._raise_if_read_only()
        # A grab still waiting on its stream source would otherwise resume
        # after the STOPPED below and send PUT_STREAMING to a sleeping camera.
        self._cancel_stream_still()
        # So would a local start waiting on the address to advertise or on our
        # cloud push's release, or any request sent before the camera reports
        # itself asleep (#277).
        self._turn_offs += 1
        done = False
        try:
            if self._local is not None:
                self._local.channel.accepting = False
                self._local.channel.cancel_start()
            self._invalidate_stream()
            # Held from the stop on, so a turn_on sent meanwhile goes out after
            # this sleep instead of before it (#292).
            async with self._power_lock:
                try:
                    await self._camera.async_stop_streaming()
                except Exception:
                    _LOGGER.debug("Failed to stop streaming before sleep", exc_info=True)
                await self._camera.async_set_settings(sleep_mode=True)
                done = True
        finally:
            # Asleep now, or still awake if this failed or was cancelled: the
            # camera's own state decides again once no turn_off waits.
            self._turn_offs -= 1
            self._update_local_accepting()
            if not done and not self._sleep_requested:
                # The source was dropped above, and viewers may still be there.
                self._restart_cloud_webrtc()


def _is_go2rtc(provider: object) -> bool:
    return getattr(provider, "domain", None) == GO2RTC_DOMAIN


class _CameraAsleepError(Exception):
    """The camera went to sleep while a local start was under way."""


async def _async_check_ffmpeg(hass: HomeAssistant) -> bool:
    """Look for the ffmpeg binary, and warn once if it is missing."""
    try:
        binary = get_ffmpeg_manager(hass).binary
    except ValueError:
        binary = "ffmpeg"
        found = False
    else:
        found = await hass.async_add_executor_job(_ffmpeg_binary_exists, binary)
    if not found:
        _LOGGER.warning(
            "Stills from the live stream need FFmpeg, and %s was not found. "
            "Home Assistant OS and Container include it. Install FFmpeg and restart "
            "Home Assistant, or turn the option off",
            binary,
        )
    return found


def _ffmpeg_binary_exists(binary: str) -> bool:
    """Return whether the binary can run (blocking, run in the executor)."""
    return is_official_image() or shutil.which(binary) is not None


@functools.cache
def _warn_no_stream_stop() -> None:
    """Say once that a discarded preloaded stream's worker may keep running."""
    _LOGGER.warning(
        "Home Assistant's stream has no _stop(), so a dropped preloaded Nanit "
        "stream may keep retrying its old address. Please open an issue"
    )
