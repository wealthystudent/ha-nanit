"""Coordinators for the Nanit integration.

NanitPushCoordinator: Push-based coordinator that wraps NanitCamera.subscribe().
    Fires async_set_updated_data on every CameraEvent callback (sensor, settings,
    control, status, connection changes). No polling — all data arrives via
    WebSocket push.

    Entity availability uses a grace period so that brief reconnections (e.g.,
    pre-emptive token refresh) do not surface as "Unavailable" in HA.

NanitCloudCoordinator: Polls the Nanit cloud API for motion/sound events every
    CLOUD_POLL_INTERVAL seconds.

NanitActivityCoordinator: Polls a baby's activity timeline every
    ACTIVITY_POLL_INTERVAL seconds and keeps the sleep state it shows.

NanitCareLogCoordinator: Polls a baby's Care Logs (diaper changes, feedings,
    pumping, sleep) every CARE_LOG_POLL_INTERVAL seconds.

NanitSoundLightCoordinator: Push-based coordinator wrapping NanitSoundLight.subscribe().
    Receives state updates from the S&L device's local WebSocket.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import math
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from aionanit.exceptions import (
    NanitAuthError,
    NanitConnectionError,
    NanitRateLimited,
    NanitRequestRefused,
    NanitResponseTooLarge,
)
from aionanit.models import (
    ActivityEvent,
    Baby,
    CameraEvent,
    CameraState,
    CareLog,
    CloudEvent,
    NetworkInfo,
    NewCareLog,
)

from .aionanit_sl.models import SoundLightEvent, SoundLightEventKind, SoundLightFullState
from .aionanit_sl.sound_light import NanitSoundLight
from .baby_code import baby_code
from .care_log_sleep import (
    NO_SLEEP,
    SleepRead,
    SleepRecord,
    SleepSummary,
    day_bounds,
    read_sleep,
)
from .const import (
    ACTIVITY_FEED_GAP,
    ACTIVITY_FEED_MAX_ROWS,
    ACTIVITY_FEED_WINDOW,
    ACTIVITY_LAPSE_FORGIVEN,
    ACTIVITY_PLAN_RECHECK,
    ACTIVITY_PLAN_RECHECK_LAPSED,
    ACTIVITY_POLL_INTERVAL,
    ACTIVITY_RESEED_INTERVAL,
    ACTIVITY_SEED_LIMIT,
    CARE_LOG_POLL_INTERVAL,
    CARE_LOG_SEED_DAYS,
    CLOUD_POLL_INTERVAL,
    DOMAIN,
    NETWORK_POLL_INTERVAL,
)
from .sleep_state import SleepStatus, sleep_status, update_sleep_log

if TYPE_CHECKING:
    from aionanit import NanitCamera

    from . import NanitConfigEntry
    from .hub import NanitHub

_LOGGER = logging.getLogger(__name__)

# How long to wait before marking entities unavailable after a disconnect.
# If the WebSocket reconnects within this window, entities never go unavailable.
_AVAILABILITY_GRACE_SECONDS: float = 30.0

# Waits before each retry of a cloud poll that failed to connect. Nanit's REST
# API answers a single request with HTTP 5xx or times out several times a day;
# retrying a few seconds later gets fresh data, and the entities stay available
# meanwhile. Setup gets no retries, so it still fails fast.
_POLL_RETRY_DELAYS: tuple[float, ...] = (5.0, 10.0)

# Failures a retry seconds later can't fix: Nanit refused the request, is
# throttling them, or answered with more than the library reads. They end
# the poll at once.
_NOT_RETRIED: tuple[type[NanitConnectionError], ...] = (NanitRequestRefused, NanitResponseTooLarge)


def loop_time(hass: HomeAssistant) -> float:
    """Return the event loop's monotonic clock, which a wall clock step doesn't move.

    How long a plan lapse lasted is measured on it. Its own function so that
    tests can drive it apart from the wall clock.
    """
    return hass.loop.time()


async def _async_fetch_with_retries[T](
    coordinator: DataUpdateCoordinator[Any], fetch: Callable[[], Awaitable[T]]
) -> T:
    """Return ``fetch()``, retrying a NanitConnectionError except during setup.

    A refusal or throttling (``_NOT_RETRIED``) is never retried.
    """
    entry = coordinator.config_entry
    in_setup = entry is not None and entry.state is ConfigEntryState.SETUP_IN_PROGRESS
    delays = () if in_setup else _POLL_RETRY_DELAYS
    for delay in delays:
        try:
            return await fetch()
        except _NOT_RETRIED:
            raise
        except NanitConnectionError as err:
            _LOGGER.debug("%s poll failed, retrying in %.0fs: %s", coordinator.name, delay, err)
            await asyncio.sleep(delay)
    return await fetch()


class NanitPushCoordinator(DataUpdateCoordinator[CameraState]):
    """Push-based coordinator that receives state updates from NanitCamera.subscribe().

    No polling is configured — async_set_updated_data() is called by the camera
    callback on every state change. Entity availability is driven by the
    ``connected`` flag which tracks the WebSocket connection state, debounced
    by a grace period so brief reconnections don't flash "Unavailable".
    """

    config_entry: NanitConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: NanitConfigEntry,
        camera: NanitCamera,
        baby: Baby,
    ) -> None:
        """Initialize the push coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{camera.uid}",
        )
        self.camera = camera
        # Local preference shared by the duration select and this camera's player.
        self.playback_duration: int | None = None
        self.baby = baby
        self.connected: bool = False
        self._unsubscribe: Callable[[], None] | None = None
        self._availability_timer: CALLBACK_TYPE | None = None

    async def async_setup(self) -> None:
        """Start the camera and subscribe to push events.

        Called once from async_setup_entry after the coordinator is created.
        """
        self._unsubscribe = self.camera.subscribe(self._on_camera_event)
        await self.camera.async_start()
        self.connected = self.camera.connected
        self.async_set_updated_data(self.camera.state)

    @callback
    def _on_camera_event(self, event: CameraEvent) -> None:
        """Handle a push event from NanitCamera.subscribe()."""
        transport_connected = self.camera.connected

        if transport_connected:
            # Connection is up — cancel any pending unavailability timer
            # and mark connected immediately.
            self._cancel_availability_timer()
            if not self.connected:
                _LOGGER.info("Camera %s reconnected", self.camera.uid)
            self.connected = True
        elif self.connected:
            # Connection just dropped — start the grace period.
            # Don't mark unavailable yet; give the transport time to reconnect.
            _LOGGER.debug(
                "Camera %s disconnected (grace period %.0fs): %s",
                self.camera.uid,
                _AVAILABILITY_GRACE_SECONDS,
                event.state.connection.last_error,
            )
            self._start_availability_timer()
        # If already disconnected (self.connected is False) and transport is
        # still disconnected, do nothing — timer is already running or fired.

        self.async_set_updated_data(event.state)

    @callback
    def _on_availability_timeout(self, _now: object) -> None:
        """Grace period expired — mark entities unavailable."""
        self._availability_timer = None
        if not self.camera.connected:
            _LOGGER.warning(
                "Camera %s still disconnected after %.0fs grace period",
                self.camera.uid,
                _AVAILABILITY_GRACE_SECONDS,
            )
            self.connected = False
            self.async_update_listeners()

    def _start_availability_timer(self) -> None:
        """Start (or restart) the grace period timer."""
        self._cancel_availability_timer()
        self._availability_timer = async_call_later(
            self.hass, _AVAILABILITY_GRACE_SECONDS, self._on_availability_timeout
        )

    def _cancel_availability_timer(self) -> None:
        """Cancel the grace period timer if running."""
        if self._availability_timer is not None:
            self._availability_timer()
            self._availability_timer = None

    async def async_shutdown(self) -> None:
        """Stop the camera and unsubscribe."""
        self._cancel_availability_timer()
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        await self.camera.async_stop()
        await super().async_shutdown()


class NanitCloudCoordinator(DataUpdateCoordinator[list[CloudEvent]]):
    """Polling coordinator for Nanit cloud motion/sound events.

    Polls GET /babies/{uid}/messages every CLOUD_POLL_INTERVAL seconds.
    Entities check event timestamps against a window to determine on/off state.
    """

    config_entry: NanitConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: NanitConfigEntry,
        hub: NanitHub,
        baby: Baby,
    ) -> None:
        """Initialize the cloud coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{baby.uid}_cloud",
            update_interval=timedelta(seconds=CLOUD_POLL_INTERVAL),
        )
        self._hub = hub
        self.baby = baby

    async def _async_update_data(self) -> list[CloudEvent]:
        """Fetch cloud events from the Nanit API."""
        try:
            client = self._hub.client
            return await _async_fetch_with_retries(
                self, lambda: client.async_get_events(self.baby.uid)
            )
        except NanitAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="auth_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except NanitConnectionError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cloud_fetch_failed",
                translation_placeholders={"error": str(err)},
            ) from err


class NanitActivityCoordinator(DataUpdateCoordinator[SleepStatus]):
    """Polling coordinator for a baby's sleep state.

    The first poll reads the newest ACTIVITY_SEED_LIMIT timeline entries
    (GET /babies/{uid}/events), which reach back days. Every
    ACTIVITY_POLL_INTERVAL seconds after that it reads the entries of the
    last ACTIVITY_FEED_WINDOW seconds by when they happened
    (GET /babies/{uid}/feed), so an event Nanit records late is still in
    range when it arrives, however much motion and sound come with it. The
    state changes go into a log of the last SLEEP_LOG_HOURS
    (``update_sleep_log``), and the state is the newest one in it
    (``sleep_status``).

    It reads the newest entries again instead when the last good poll is
    older than ACTIVITY_FEED_GAP (the range would no longer cover what
    happened since), when the range came back full (Nanit returns at most
    ACTIVITY_FEED_MAX_ROWS, the newest), or when the last such read is older
    than ACTIVITY_RESEED_INTERVAL: a withdrawal is only seen inside what a
    poll reads, so this catches one Nanit makes after the hour has passed.

    After Nanit refuses or throttles a request it holds every request as the
    Care Log reader does (``care_log_hold``): an account without the
    feature is asked hourly, not every poll, and a manual refresh while
    held asks Nanit nothing.

    When an Insights plan ends Nanit keeps answering but records no more
    sleep events, so the last state would stay forever. Each baby's /babies
    row says how many days of sleep history its plan shows
    (``Baby.sleep_window_days``), and the hub keeps the newest answer. While
    that is 0 the reader sends no timeline request and its state is unknown,
    and once it is above 0 again it reads the newest entries afresh. Those
    still hold the events from before the plan ended (Nanit records none
    after), so events older than the lapse are ignored for the rest of the
    run, and the state stays unknown until Nanit records a new one. A lapse
    shorter than ACTIVITY_LAPSE_FORGIVEN, counted from the last answer that
    showed sleep tracking, is taken for a blip and hides nothing. When
    no row has said (None) it reads the timeline as before.
    """

    config_entry: NanitConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: NanitConfigEntry,
        hub: NanitHub,
        baby: Baby,
    ) -> None:
        """Initialize the activity coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            # Home Assistant prints the name in its debug lines: the baby's
            # code, never its raw uid.
            name=f"{DOMAIN}_{baby_code(baby.uid)}_activity",
            update_interval=timedelta(seconds=ACTIVITY_POLL_INTERVAL),
        )
        self._hub = hub
        self.baby = baby
        self._log: dict[str, ActivityEvent] = {}
        # When the last poll that filled the log started (Unix time).
        self._last_good: float | None = None
        # When the last read of the newest entries started (Unix time).
        self._last_seed: float | None = None
        # Until when, on the loop's monotonic clock, no request may be sent
        # after a refusal or throttling, and that refusal's status and the
        # wait it asked for (only these: the error itself is not kept).
        self._held_until: float | None = None
        self._held_status: int | None = None
        self._held_retry_after: int | None = None
        # Days of sleep history the baby's plan shows, as last read: 0 is a
        # plan without sleep tracking, None a /babies row that doesn't say
        # (and, until the first poll, not read yet).
        self.sleep_window_days: int | None = None
        # The row's subscription status and level, for diagnostics only.
        self.subscription_status: str | None = None
        self.subscription_level: str | None = None
        # Timeline events from before this time (Unix time) are not trusted
        # again this run: the start of the last lapse that was not a blip.
        self._lapse_floor: float | None = None
        # When the current lapse was first seen (Unix time), and when (on
        # ``loop_time``) an answer last showed the plan with sleep tracking
        # before it (None: not in this run, so the lapse's length is unknown).
        self._lapse_seen_at: float | None = None
        self._lapse_tracked_until: float | None = None

    @property
    def sleep_tracking_off(self) -> bool:
        """Return whether the account's plan has no sleep tracking, as last read."""
        return self.sleep_window_days == 0

    async def _async_read_sleep_window(self) -> int | None:
        """Return the baby's sleep window from the newest /babies answer.

        The hub keeps it from the reads it already makes. Only when that
        answer is old does it read /babies again: after a little over a poll
        while the plan has no sleep tracking (in place of the timeline
        request), after an hour otherwise. With no window to go on (None) it
        asks nothing, as before the window was read.
        """
        uid = self.baby.uid
        if self.sleep_window_days is None:
            window = self._hub.sleep_window_days(uid)
        else:
            max_age = (
                ACTIVITY_PLAN_RECHECK_LAPSED if self.sleep_tracking_off else ACTIVITY_PLAN_RECHECK
            )
            window = await self._hub.async_sleep_window_days(uid, max_age)
        self.subscription_status, self.subscription_level = self._hub.subscription(uid)
        return window

    def _end_lapse(self, now: float) -> None:
        """Note that the plan has sleep tracking again, and which events still count.

        The lapse is measured from the last /babies answer that showed sleep
        tracking, not from when it was noticed: with the network sensors
        disabled the plan is read hourly, so a lapse can be noticed late. Under
        ACTIVITY_LAPSE_FORGIVEN it was a blip, and the timeline counts as it
        was, late events included. After a longer one, or one with no such
        answer in this run (its start is unknown), events from before the
        moment it was noticed don't. The length is measured on the loop's
        monotonic clock, so a wall clock step can't shorten it. The floor is
        wall time, since it is compared with Nanit's timestamps.
        """
        seen_at = self._lapse_seen_at if self._lapse_seen_at is not None else now
        tracked_until = self._lapse_tracked_until
        blip = (
            tracked_until is not None
            and loop_time(self.hass) - tracked_until < ACTIVITY_LAPSE_FORGIVEN
        )
        if not blip:
            self._lapse_floor = seen_at
        self._lapse_seen_at = None
        _LOGGER.info(
            "Nanit's plan for baby %s has sleep tracking again; reading its timeline",
            baby_code(self.baby.uid),
        )

    def _without_sleep_tracking(self, now: float) -> SleepStatus:
        """Forget the sleep log, and return an unknown state, while the plan has none."""
        if not self.sleep_tracking_off:
            # A warning, so it shows at Home Assistant's default log level.
            _LOGGER.warning(
                "Nanit's plan for baby %s has no sleep tracking, so Nanit records no sleep "
                "events. The sleep state is unknown until the plan includes it again",
                baby_code(self.baby.uid),
            )
            self._lapse_seen_at = now
            self._lapse_tracked_until = self._hub.tracking_seen_at(self.baby.uid)
        self.sleep_window_days = 0
        # The log stops at the plan's end: once it is back, the newest
        # entries are read afresh rather than trusting it.
        self._log = {}
        self._last_good = self._last_seed = None
        # No timeline request goes out meanwhile, so a refusal or throttling
        # from before has nothing left to hold back. Kept, it would turn the
        # renewal's first poll into an unavailable one.
        self._held_until = self._held_status = self._held_retry_after = None
        self.update_interval = timedelta(seconds=ACTIVITY_POLL_INTERVAL)
        return SleepStatus()

    @property
    def requests_held(self) -> bool:
        """Return whether Nanit refused or throttled the timeline a moment ago."""
        return self._held_until is not None and self.hass.loop.time() < self._held_until

    def _held_error(self) -> NanitRequestRefused:
        """Return the refusal or throttling the hold answers with."""
        if self._held_status == 429:
            return NanitRateLimited("Activity events fetch", self._held_retry_after)
        return NanitRequestRefused("Activity events fetch", self._held_status or 403)

    def _hold(self, err: NanitRequestRefused) -> None:
        """Hold every request after a refusal or throttling, for as long as it asks."""
        until = self.hass.loop.time() + care_log_hold(err).total_seconds()
        if self._held_until is None or until > self._held_until:
            self._held_until = until
        self._held_status = err.status
        self._held_retry_after = err.retry_after if isinstance(err, NanitRateLimited) else None

    async def _async_fetch(self, now: float) -> tuple[list[ActivityEvent], float | None]:
        """Fetch timeline entries, and the time after which they are complete.

        Every row newer than the returned time is in the answer, so a logged
        event newer than it that is missing was withdrawn. None when the
        answer says nothing about withdrawals (an empty seed).
        """
        client = self._hub.client
        uid = self.baby.uid
        if (
            self._last_good is not None
            and now - self._last_good <= ACTIVITY_FEED_GAP
            and self._last_seed is not None
            and now - self._last_seed < ACTIVITY_RESEED_INTERVAL
        ):
            start = int(now) - ACTIVITY_FEED_WINDOW
            feed = await _async_fetch_with_retries(
                self, lambda: client.async_get_activity_feed(uid, start, int(now) + 60)
            )
            # Counted before withdrawn rows are skipped: a full answer with a
            # hidden row in it is still one Nanit cut short.
            if feed.rows < ACTIVITY_FEED_MAX_ROWS:
                return feed.events, float(start)
            # A full range lost its oldest rows: read the newest instead.
        events = await _async_fetch_with_retries(
            self, lambda: client.async_get_activity_events(uid, ACTIVITY_SEED_LIMIT)
        )
        self._last_seed = now
        return events, (min(event.timestamp for event in events) if events else None)

    async def _async_update_data(self) -> SleepStatus:
        """Fetch the timeline and work out the sleep state."""
        normal = timedelta(seconds=ACTIVITY_POLL_INTERVAL)
        now = dt_util.utcnow().timestamp()
        try:
            window = await self._async_read_sleep_window()
            if window == 0:
                return self._without_sleep_tracking(now)
            if self.sleep_tracking_off:
                self._end_lapse(now)
            self.sleep_window_days = window
            if self.requests_held:
                # A manual refresh inside the wait: ask Nanit nothing.
                raise self._held_error()
            events, complete_after = await self._async_fetch(now)
        except NanitAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="auth_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except NanitRequestRefused as err:
            if self.requests_held:
                # A refresh inside the hold: poll again when it ends.
                wait = timedelta(seconds=(self._held_until or 0.0) - self.hass.loop.time())
            else:
                self._hold(err)
                wait = care_log_hold(err)
            self.update_interval = max(wait, normal)
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="activity_fetch_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except NanitConnectionError as err:
            self.update_interval = normal
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="activity_fetch_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self.update_interval = normal
        self._held_until = self._held_status = self._held_retry_after = None
        self._last_good = now
        if self._lapse_floor is not None:
            # Nanit records nothing while a plan has lapsed, so what the
            # newest entries hold from before it is a stale state: only
            # events since the lapse count.
            floor = self._lapse_floor
            events = [event for event in events if event.timestamp >= floor]
        self._log = update_sleep_log(self._log, events, now, complete_after)
        return sleep_status(self._log.values())


class NanitNetworkCoordinator(DataUpdateCoordinator[NetworkInfo | None]):
    """Polling coordinator for camera WiFi network diagnostics.

    Polls GET /babies every NETWORK_POLL_INTERVAL seconds and extracts
    the network info for a single camera.
    """

    config_entry: NanitConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: NanitConfigEntry,
        hub: NanitHub,
        baby: Baby,
    ) -> None:
        """Initialize the network coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{baby.camera_uid}_network",
            update_interval=timedelta(seconds=NETWORK_POLL_INTERVAL),
        )
        self._hub = hub
        self.baby = baby

    async def _async_update_data(self) -> NetworkInfo | None:
        """Fetch network info from the Nanit API."""
        try:
            # The hub's tolerant fetch parses camera-less baby rows (mixed
            # accounts), including on published aionanit wheels whose strict
            # parser raises KeyError on them.
            babies = await _async_fetch_with_retries(self, self._hub.async_get_babies_tolerant)
        except NanitAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="auth_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except NanitConnectionError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="cloud_fetch_failed",
                translation_placeholders={"error": str(err)},
            ) from err

        for baby in babies:
            if baby.camera_uid == self.baby.camera_uid:
                return baby.network
        return None


# Care Log types the care sensors summarise. The calendar also returns naps
# ("sleep") and the camera's own sleep sessions ("auto_sleep",
# "semi_auto_sleep"), which the sleep sensors use (see care_log_sleep).
CARE_LOG_DIAPER = "diaper_change"
CARE_LOG_BOTTLE = "bottle_feed"
CARE_LOG_NURSING = "nursing"
CARE_LOG_PUMPING = "pumping"
CARE_LOG_TYPES = frozenset({CARE_LOG_DIAPER, CARE_LOG_BOTTLE, CARE_LOG_NURSING, CARE_LOG_PUMPING})

# The fetch runs a little past now, so an entry logged for a few minutes
# ahead still counts.
_CARE_LOG_END_SLACK = timedelta(hours=1)

# How far back each poll after the first looks. Parents often log after the
# fact (a night feed entered in the morning), and an entry from before
# midnight still has to be seen, as do later edits and deletions of it.
_CARE_LOG_LOOKBACK = timedelta(hours=24)

# How long the reader waits after Nanit refuses its request (HTTP 403)
# before it asks again. A refusal is about the account (its role on the
# baby, or what Nanit offers it), which changes when a person changes it,
# not between two polls: hourly is 12 times fewer requests than the normal
# poll, and a permission given back still shows within the hour (at once
# on a reload).
CARE_LOG_REFUSED_RECHECK = timedelta(hours=1)
# How long Nanit has to keep refusing before the statistics import hands its
# writing to another sign-in that reads the baby: three hourly rechecks, so
# an outage of an hour or two changes nothing.
CARE_LOG_REFUSED_HANDOVER = timedelta(hours=3)

# After Nanit throttles a request (HTTP 429): the wait it asks for, and never
# less than the normal poll interval. With no wait given,
# CARE_LOG_THROTTLED_DEFAULT, three normal intervals.
CARE_LOG_THROTTLED_DEFAULT = timedelta(minutes=15)
# The longest the reader goes between two polls while requests are held: a
# longer wait is checked again hourly, and no request goes out before it ends.
CARE_LOG_HELD_POLL_MAX = timedelta(hours=1)


def care_log_hold(err: NanitRequestRefused) -> timedelta:
    """Return how long to wait before asking Nanit for a baby's Care Logs again."""
    normal = timedelta(seconds=CARE_LOG_POLL_INTERVAL)
    if not isinstance(err, NanitRateLimited):
        return CARE_LOG_REFUSED_RECHECK
    if err.retry_after is None:
        return CARE_LOG_THROTTLED_DEFAULT
    return max(timedelta(seconds=err.retry_after), normal)


@dataclass(frozen=True)
class CareLogRequestCoverage:
    """What the last successful Care Log fetch asked Nanit for.

    This is request coverage: the range that was asked for, not a promise
    that Nanit's answer held everything in it (its answer carries no sign
    of being complete). ``start`` and ``end`` are the Unix seconds sent,
    both inclusive, as Nanit matches an entry by its start, and ``dropped``
    how many of its rows were skipped as malformed. ``CareLogData`` leaves
    out every row dated outside the range, of any kind.
    """

    start: int
    end: int
    dropped: int = 0


@dataclass(frozen=True)
class CareLogData:
    """A summary of one baby's Care Logs.

    ``latest`` holds the newest entry of each type and ``today`` every entry
    on the local day that starts at ``day_start`` (local midnight), oldest
    first. ``entries`` is every entry the last fetch returned, and
    ``before_window`` the newest entry of each type older than that fetch's
    start: the next summary needs both to know what came before its own,
    shorter, fetch. ``needs_seed`` is set when an entry from before the
    window turned up again inside it (its date was edited), so what came
    before it is no longer known and the next fetch has to look back as far
    as the first one did.

    The fields above hold the kinds in ``CARE_LOG_TYPES``.
    ``request_coverage`` is the range the last fetch asked for. When it is
    known, every row, of any kind, is checked against it before a copy is
    chosen per uid: one dated outside it is left out, so it never displaces
    a copy inside the range.

    ``sleep`` is what the sleep sensors show, and ``sleep_records`` the
    sleep records it was worked out from, kept for the next summary. They
    come from the same answer in a step of their own, with their own rules
    for the range (``care_log_sleep.read_sleep``), and change nothing above.
    """

    latest: Mapping[str, CareLog]
    today: tuple[CareLog, ...]
    day_start: datetime
    entries: tuple[CareLog, ...] = ()
    before_window: Mapping[str, CareLog] = field(default_factory=dict)
    needs_seed: bool = False
    request_coverage: CareLogRequestCoverage | None = None
    sleep: SleepSummary = NO_SLEEP
    sleep_records: tuple[SleepRecord, ...] = ()


def _order(log: CareLog) -> tuple[float, str]:
    """Sort key for entries: by time, and by uid between entries at the same time."""
    return (log.timestamp, log.uid)


def _keep_newest(newest: dict[str, CareLog], log: CareLog) -> None:
    """Store ``log`` under its type unless a newer entry of that type is there."""
    current = newest.get(log.log_type)
    if current is None or _order(log) > _order(current):
        newest[log.log_type] = log


def _by_uid(logs: Iterable[CareLog]) -> dict[str, CareLog]:
    """Index entries by uid, so a row the API repeats counts only once."""
    unique: dict[str, CareLog] = {}
    for log in logs:
        current = unique.get(log.uid)
        if current is None or log.timestamp > current.timestamp:
            unique[log.uid] = log
    return unique


def _latest(
    before_window: Mapping[str, CareLog], entries: Iterable[CareLog]
) -> Mapping[str, CareLog]:
    """Return the newest entry of each type, starting from those before the window."""
    latest = dict(before_window)
    for log in entries:
        _keep_newest(latest, log)
    return latest


def _on_day(entries: Iterable[CareLog], day_start: datetime) -> tuple[CareLog, ...]:
    """Return the entries on the local day that starts at ``day_start``, oldest first.

    Only that day itself. A fetch runs a little past now, so close to
    midnight it can return an entry dated just after it; that entry belongs
    to tomorrow's totals and must not count in today's as well. Adding a day
    to the local midnight keeps a 23 or 25 hour day whole.
    """
    start = day_start.timestamp()
    end = (day_start + timedelta(days=1)).timestamp()
    return tuple(sorted((log for log in entries if start <= log.timestamp < end), key=_order))


def add_to_care_log_data(data: CareLogData, added: CareLog, *, day_start: datetime) -> CareLogData:
    """Return ``data`` with an entry Nanit just saved, before a fetch returns it.

    What came before the window, what the last fetch asked for and the sleep
    stay as that fetch left them.
    """
    entries = tuple(_by_uid((*data.entries, added)).values())
    return dataclasses.replace(
        data,
        latest=_latest(data.before_window, entries),
        today=_on_day(entries, day_start),
        day_start=day_start,
        entries=entries,
    )


def build_care_log_data(
    logs: Iterable[CareLog],
    *,
    window_start: float,
    day_start: datetime,
    previous: CareLogData | None,
    request_coverage: CareLogRequestCoverage | None = None,
    now: datetime | None = None,
    carry_camera: bool = True,
) -> CareLogData:
    """Summarise one calendar fetch covering ``window_start`` up to now.

    Later polls fetch a shorter window than the first, so a type with no
    entry since ``window_start`` falls back to the newest older entry an
    earlier fetch returned. An entry inside the window that the API no
    longer returns was deleted in the app, so it no longer counts.

    Sleep needs the bounds the fetch sent and when it was made: without
    ``request_coverage`` and ``now`` there is none. ``carry_camera`` is
    False while the baby's plan is known to have no sleep tracking: camera
    sleep kept from earlier fetches is then not carried
    (``care_log_sleep.read_sleep``). It changes nothing else.
    """
    logs = tuple(logs)
    sleep = _read_sleep(logs, request_coverage, now, day_start, previous, carry_camera)
    if request_coverage is not None:
        # Every row is checked against the range asked for before one copy
        # per uid is chosen (see ``CareLogData``).
        low, high = request_coverage.start, request_coverage.end
        logs = tuple(log for log in logs if low <= log.timestamp <= high)
    fetched = _by_uid(logs)
    entries = tuple(log for log in fetched.values() if log.log_type in CARE_LOG_TYPES)

    before_window: dict[str, CareLog] = {}
    needs_seed = False
    if previous is not None:
        for log in (*previous.before_window.values(), *previous.entries):
            if log.timestamp >= window_start:
                continue
            current = fetched.get(log.uid)
            if current is None:
                _keep_newest(before_window, log)
            elif current != log:
                # The same entry, edited since: the older copy is stale, and
                # must not come back if the entry is deleted later.
                needs_seed = True

    return CareLogData(
        latest=_latest(before_window, entries),
        today=_on_day(entries, day_start),
        day_start=day_start,
        entries=entries,
        before_window=before_window,
        needs_seed=needs_seed,
        request_coverage=request_coverage,
        sleep=sleep.summary if sleep is not None else NO_SLEEP,
        sleep_records=sleep.records if sleep is not None else (),
    )


def _read_sleep(
    logs: tuple[CareLog, ...],
    request_coverage: CareLogRequestCoverage | None,
    now: datetime | None,
    day_start: datetime,
    previous: CareLogData | None,
    carry_camera: bool,
) -> SleepRead | None:
    """Pick the sleep out of one fetch's whole answer, with the records the last summary kept."""
    if request_coverage is None or now is None:
        return None
    day_start_ts, day_end_ts = day_bounds(day_start)
    return read_sleep(
        logs,
        request_start=request_coverage.start,
        request_end=request_coverage.end,
        now=now.timestamp(),
        kept=previous.sleep_records if previous is not None else (),
        day_start=day_start_ts,
        day_end=day_end_ts,
        carry_camera=carry_camera,
    )


class NanitCareLogCoordinator(DataUpdateCoordinator[CareLogData]):
    """Polling coordinator for a baby's Care Logs.

    Polls GET /babies/{uid}/calendar every CARE_LOG_POLL_INTERVAL seconds.
    The first poll looks back CARE_LOG_SEED_DAYS days to find the newest
    entry of each type; later polls fetch the last 24 hours (and at least
    since midnight) and carry older entries forward, which keeps each poll
    small. A poll looks back the full CARE_LOG_SEED_DAYS again when the last
    successful one is more than 24 hours old, so entries logged during an
    outage are not skipped, and when the last summary asks for it
    (``CareLogData.needs_seed``).

    Camera sleep kept from earlier polls is carried unless the baby's plan,
    as the hub last read it, has no sleep tracking
    (``care_log_sleep.read_sleep``). After a poll that succeeded without it,
    the poll that finds the plan has it again looks back the full
    CARE_LOG_SEED_DAYS too, to find the camera sleep that was not carried
    meanwhile, if Nanit marks it eligible again. While the hub's last known
    limit is 0 (not while the limit is unknown), a poll first has the hub
    read the device list again if its last read is more than
    ACTIVITY_PLAN_RECHECK seconds old, unless this baby's requests are held.
    So a renewed plan can be noticed when nothing else reads the list.

    An entry added from Home Assistant is sent by ``async_add_entry``, which
    also shows it on the sensors at once.
    """

    config_entry: NanitConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: NanitConfigEntry,
        hub: NanitHub,
        baby: Baby,
    ) -> None:
        """Initialize the care log coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            # Home Assistant prints the name in its debug lines: the baby's
            # code, never its raw uid.
            name=f"{DOMAIN}_{baby_code(baby.uid)}_care_logs",
            update_interval=timedelta(seconds=CARE_LOG_POLL_INTERVAL),
        )
        self._hub = hub
        self.baby = baby
        # When the last successful fetch started.
        self._last_fetch: datetime | None = None
        # Whether that fetch was made while the baby's plan had no sleep
        # tracking, so that no kept camera sleep was carried through it.
        self._read_without_sleep_tracking = False
        # The hold every Care Log request of this sign-in for this baby goes
        # through (``async_request``). Until when, on the loop's monotonic
        # clock, no request may be sent; None when one may.
        self._held_until: float | None = None
        # The status of the newest refusal or throttling, and the wait a
        # throttling asked for, until a request sent after it succeeds. Only
        # these: the error itself, with its traceback, is not kept.
        self._held_status: int | None = None
        self._held_retry_after: int | None = None
        # The same for a throttling alone, which holds back entries too. Of
        # its own, since a refusal during the wait replaces the status above.
        self._throttled_until: float | None = None
        # Every refusal or throttling the hold saw, and every refusal (403).
        self._holds = 0
        self._refusals = 0
        # When the first and the newest refusal since the last request that
        # got through arrived, on the loop's monotonic clock.
        self._refused_first: float | None = None
        self._refused_last: float | None = None
        # Whether the reader's own poll is under way.
        self._polling = False
        # Every entry sent that Nanit saved, or may have.
        self._writes = 0
        # One for each entry on its way, done when its request ends.
        self._sending: set[asyncio.Future[None]] = set()

    @property
    def writes(self) -> int:
        """Return how many entries this sign-in added, or may have added, for this baby.

        A calendar compares it like ``refusals``: once it changed, what was
        fetched before may lack an entry.
        """
        return self._writes

    @property
    def requests_held(self) -> bool:
        """Return whether Nanit refused or throttled this baby's Care Logs a moment ago.

        For as long as ``care_log_hold`` says after the newest refusal or
        throttling, unless a request sent after it succeeded.
        """
        return self._held_until is not None and self.hass.loop.time() < self._held_until

    @property
    def throttled(self) -> bool:
        """Return whether the wait of a throttling (HTTP 429) of this baby's Care Logs goes on.

        It holds back an entry to add too. A refusal (HTTP 403) of a read
        doesn't: one entry is one request, and says itself how it went.
        """
        return self._throttled_until is not None and self.hass.loop.time() < self._throttled_until

    @property
    def refusals(self) -> int:
        """Return how many refusals (HTTP 403) this sign-in got for this baby so far.

        A calendar compares it before and after a fetch: one that changed
        means what it fetched or kept may no longer be shown.
        """
        return self._refusals

    @property
    def refused_for_long(self) -> bool:
        """Return whether Nanit has kept refusing this sign-in this baby's Care Logs.

        True once a refusal (HTTP 403) arrives ``CARE_LOG_REFUSED_HANDOVER``
        or more after the first one since a request last got through. Only
        refusals Nanit sends count: a throttling, a connection error or a
        request answered from the hold neither starts nor confirms it. The
        statistics import then lets another sign-in write the baby's
        statistics.
        """
        return (
            self._refused_first is not None
            and self._refused_last is not None
            and self._refused_last - self._refused_first
            >= CARE_LOG_REFUSED_HANDOVER.total_seconds()
        )

    async def async_request[T](self, request: Callable[[], Awaitable[T]]) -> T:
        """Send one Care Log request of this sign-in for this baby, unless requests are held.

        Every request for them goes through here just before it is sent: the
        reader's polls and their retries, and each calendar piece. While
        requests are held it raises the refusal or throttling again, asking
        Nanit nothing. A refusal or throttling a request gets holds every
        request (``care_log_hold``), and a success clears the hold only when
        no refusal or throttling arrived while it was on its way: an older
        request finishing late leaves a newer hold in place. One that a
        refusal (not a throttling) arrived during raises that refusal
        instead of returning its answer. One that gets through ends a run of
        refusals (``refused_for_long``).
        """
        if self.requests_held and self._held_status is not None:
            if self._held_status == 429:
                raise NanitRateLimited("Calendar fetch", self._held_retry_after)
            raise NanitRequestRefused("Calendar fetch", self._held_status)
        holds = self._holds
        refusals = self._refusals
        try:
            result = await request()
        except NanitRequestRefused as err:
            self._hold(err)
            raise
        if self._refusals != refusals:
            # Nanit refused another request while this one was on its way:
            # its answer reaches nobody, as if it had been refused too.
            del result
            raise NanitRequestRefused("Calendar fetch", 403)
        self._refused_first = self._refused_last = None
        if self._holds == holds:
            self._held_until = None
            self._held_status = None
        return result

    async def async_add_entry(self, access_token: str, entry: NewCareLog) -> None:
        """Send one new entry to Nanit, once, and show it on the sensors at once.

        Not through ``async_request``: a refused entry (HTTP 403) says
        nothing about whether Nanit lets this sign-in read. A throttling
        holds every request, like one a read gets. The caller checks
        ``throttled`` just before.

        Raises the library's errors: a NanitAuthError or NanitRequestRefused
        when Nanit did not save the entry, and any other NanitError when it
        may have.
        """
        maybe_saved = True
        on_its_way: asyncio.Future[None] = self.hass.loop.create_future()
        self._sending.add(on_its_way)
        try:
            saved = await self._hub.client.async_add_care_log(access_token, self.baby.uid, entry)
        except (NanitAuthError, NanitRequestRefused) as err:
            maybe_saved = False
            if isinstance(err, NanitRateLimited):
                self._hold(err)
            raise
        finally:
            # Also when the caller was cancelled while the entry was on its way.
            if maybe_saved:
                self._writes += 1
            self._sending.discard(on_its_way)
            on_its_way.set_result(None)
        if saved is not None:
            self._show_added(saved)
        if self.hass.is_stopping:
            return
        # Not awaited: the entry is saved, and a fetch can take a while.
        self.config_entry.async_create_background_task(
            self.hass, self.async_request_refresh(), f"{self.name} refresh after an entry"
        )

    async def async_shutdown(self) -> None:
        """Stop reading, then wait for the entries on their way.

        A reload reads Care Logs again right after this, and that read must
        not miss an entry Nanit is still saving. Each request ends by itself,
        with a timeout. Nothing reads after Home Assistant stops.
        """
        await super().async_shutdown()
        while self._sending and not self.hass.is_stopping:
            await asyncio.wait(self._sending)

    @callback
    def _show_added(self, added: CareLog) -> None:
        """Put an entry Nanit just saved in the summary, without waiting for a fetch.

        Only when the last fetch succeeded, so unavailable sensors stay so,
        and when the entry lies in the range a fetch now would ask for and
        the last one did: later fetches could not tell when an older one is
        deleted in the app.
        """
        data = self.data
        # A reader that has not fetched yet counts as successful, without data.
        if data is None or not self.last_update_success or added.log_type not in CARE_LOG_TYPES:
            return
        day_start = dt_util.start_of_local_day()
        window_start = min(day_start, dt_util.utcnow() - _CARE_LOG_LOOKBACK).timestamp()
        if data.request_coverage is not None:
            window_start = max(window_start, data.request_coverage.start)
        if added.timestamp < window_start:
            return
        self.data = add_to_care_log_data(data, added, day_start=day_start)
        try:
            self.async_update_listeners()
        except Exception:
            # Home Assistant 2025.12 passes a sensor's error on. The entry is
            # saved, so the action must not fail for it.
            _LOGGER.exception("%s: Error showing an added entry", self.name)

    def _hold(self, err: NanitRequestRefused) -> None:
        """Hold every request after a refusal or throttling, for as long as it asks."""
        now = self.hass.loop.time()
        until = now + care_log_hold(err).total_seconds()
        if self._held_until is None or until > self._held_until:
            self._held_until = until
        if isinstance(err, NanitRateLimited):
            self._throttled_until = max(until, self._throttled_until or until)
        self._held_status = err.status
        self._held_retry_after = err.retry_after if isinstance(err, NanitRateLimited) else None
        self._holds += 1
        if not isinstance(err, NanitRateLimited):
            self._refusals += 1
            if self._refused_first is None:
                self._refused_first = now
            self._refused_last = now
            if not self._polling:
                # Another caller was refused: the care sensors say so now,
                # not at the next poll (a poll under way reports it itself).
                self.async_set_update_error(
                    UpdateFailed(
                        translation_domain=DOMAIN,
                        translation_key="care_log_fetch_failed",
                        translation_placeholders={"error": "Calendar fetch failed with HTTP 403"},
                    )
                )

    def _held_poll_interval(self) -> timedelta:
        """Return when the reader polls next while requests are held."""
        normal = timedelta(seconds=CARE_LOG_POLL_INTERVAL)
        if self._held_until is None:
            return normal
        left = timedelta(seconds=self._held_until - self.hass.loop.time())
        return min(max(left, normal), CARE_LOG_HELD_POLL_MAX)

    async def _async_update_data(self) -> CareLogData:
        """Fetch Care Logs from the Nanit API and summarise them."""
        previous = self.data
        self._polling = True
        try:
            # Only a known lapse is checked again: at 0 the hub reads the
            # device list if its last read is over an hour old, which other
            # readers usually keep it from being. Not while requests are
            # held: the calendar isn't asked then either. Above 0, and while
            # the limit is unknown, this stays a plain look.
            uid = self.baby.uid
            plan_days = self._hub.sleep_window_days(uid)
            if plan_days == 0 and not self.requests_held:
                plan_days = await self._hub.async_sleep_window_days(uid, ACTIVITY_PLAN_RECHECK)
            carry_camera = plan_days != 0
            # Taken after that read, which can take a while.
            now = dt_util.utcnow()
            day_start = dt_util.start_of_local_day()
            seed = (
                self.data is None
                or self.data.needs_seed
                or self._last_fetch is None
                or now - self._last_fetch > _CARE_LOG_LOOKBACK
                # The plan has sleep tracking again: the camera sleep that was
                # not carried meanwhile ended before the usual range.
                or (carry_camera and self._read_without_sleep_tracking)
            )
            lookback = timedelta(days=CARE_LOG_SEED_DAYS) if seed else _CARE_LOG_LOOKBACK
            window_start = min(day_start, now - lookback)
            start = int(window_start.timestamp())
            end = int((now + _CARE_LOG_END_SLACK).timestamp())
            client = self._hub.client
            fetch = await _async_fetch_with_retries(
                self,
                lambda: self.async_request(
                    lambda: client.async_get_calendar_result(uid, start, end)
                ),
            )
        except NanitAuthError as err:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN,
                translation_key="auth_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except NanitRequestRefused as err:
            # Not retried, and the next poll waits while requests are held
            # (async_request): asking again in five minutes would get the
            # same answer. Reported like any failure.
            self.update_interval = self._held_poll_interval()
            _LOGGER.debug(
                "%s: Nanit answered HTTP %s, next poll in %.0fs",
                self.name,
                err.status,
                self.update_interval.total_seconds(),
            )
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="care_log_fetch_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        except NanitConnectionError as err:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="care_log_fetch_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        finally:
            self._polling = False

        self.update_interval = timedelta(seconds=CARE_LOG_POLL_INTERVAL)
        if self.data is not previous:
            # An entry was added while this fetch was on its way (_show_added),
            # so its answer may lack it. The fetch asked for then follows, and
            # looks back as far as the first one did: this one's range is lost.
            self._last_fetch = None
            return self.data
        self._last_fetch = now
        self._read_without_sleep_tracking = not carry_camera
        coverage = CareLogRequestCoverage(
            start=fetch.start,
            end=fetch.end,
            dropped=fetch.dropped,
        )
        return build_care_log_data(
            fetch.logs,
            window_start=start,
            day_start=day_start,
            previous=previous,
            request_coverage=coverage,
            now=now,
            carry_camera=carry_camera,
        )


_SL_STORE_VERSION = 1
# Fields from SoundLightFullState that we persist across restarts.
_SL_PERSIST_FIELDS = (
    "brightness",
    "light_enabled",
    "clock_enabled",
    "clock_brightness",
    "color_r",
    "color_g",
    "sound_on",
    "current_track",
    "volume",
    "power_on",
    "temperature_c",
    "humidity_pct",
)

# Fields that must be float in [0.0, 1.0].
_UNIT_FLOAT_FIELDS = frozenset({"brightness", "color_r", "color_g", "volume"})
# Fields that must be bool.
_BOOL_FIELDS = frozenset({"light_enabled", "sound_on", "power_on", "clock_enabled"})
# Fields that must be finite float (no range constraint).
_FINITE_FLOAT_FIELDS = frozenset({"temperature_c", "humidity_pct"})


def _clamp_restored_value(field: str, value: Any) -> Any:
    """Validate/clamp a restored value, returning ``None`` if invalid."""
    if field in _UNIT_FLOAT_FIELDS:
        if not isinstance(value, int | float):
            return None
        fval = float(value)
        if not math.isfinite(fval):
            return None
        return max(0.0, min(1.0, fval))

    if field in _BOOL_FIELDS:
        return value if isinstance(value, bool) else None

    if field == "clock_brightness":
        return value if type(value) is int and 0 <= value <= 8 else None

    if field == "current_track":
        return value if isinstance(value, str) else None

    if field in _FINITE_FLOAT_FIELDS:
        if not isinstance(value, int | float):
            return None
        fval = float(value)
        return fval if math.isfinite(fval) else None

    return None


class NanitSoundLightCoordinator(DataUpdateCoordinator[SoundLightFullState]):
    """Push-based coordinator for the Nanit Sound & Light Machine.

    Wraps NanitSoundLight.subscribe() — receives state updates from
    the S&L device via WebSocket (cloud relay or local).
    No polling — all state is pushed by the device.

    Persists the last known state to HA storage so that entities show
    their previous values on restart (instead of "unknown") until the
    first live update arrives from the device.

    Uses a grace period for disconnections so brief reconnections
    (e.g. during hourly access-token refresh) do not flash entities
    as "Unavailable" in HA.
    """

    config_entry: NanitConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: NanitConfigEntry,
        sound_light: NanitSoundLight,
        baby: Baby,
        via_camera_uid: str | None = None,
    ) -> None:
        """Initialize the Sound & Light coordinator.

        via_camera_uid links the S&L device to the baby's camera device in
        the registry; None when the baby has no camera (standalone speaker).
        """
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{sound_light.speaker_uid}_sound_light",
        )
        self.sound_light = sound_light
        self.baby = baby
        self.via_camera_uid = via_camera_uid
        self._unsubscribe: Callable[[], None] | None = None
        self._store: Store[dict[str, Any]] = Store(
            hass,
            _SL_STORE_VERSION,
            f"{DOMAIN}_sl_state_{sound_light.speaker_uid}",
        )
        self._sl_connected: bool = False
        self._availability_timer: CALLBACK_TYPE | None = None
        self._save_timer: CALLBACK_TYPE | None = None
        self._pending_save_state: SoundLightFullState | None = None

    @property
    def connected(self) -> bool:
        """Return debounced connection state (survives brief reconnections)."""
        return self._sl_connected

    async def async_setup(self) -> None:
        """Start the S&L device and subscribe to push events."""
        self._unsubscribe = self.sound_light.subscribe(self._on_sl_event)
        await self.sound_light.async_start()
        self._sl_connected = self.sound_light.connected

        # If the device hasn't sent initial state yet (cloud relay),
        # restore the last known state from disk so entities aren't "unknown".
        state = self.sound_light.state
        if state.power_on is None:
            restored = await self._async_restore_state()
            if restored is not None:
                # Feed restored state into the sound_light instance so
                # entities and coordinator data are consistent.
                self.sound_light.restore_state(restored)
                state = restored
                _LOGGER.debug(
                    "S&L %s: restored saved state (power=%s, track=%s, vol=%s)",
                    self.sound_light.speaker_uid,
                    restored.power_on,
                    restored.current_track,
                    restored.volume,
                )

        self.async_set_updated_data(state)

    async def _async_restore_state(self) -> SoundLightFullState | None:
        """Load persisted S&L state from HA storage."""
        try:
            data = await self._store.async_load()
            if not data or not isinstance(data, dict):
                return None
            kwargs = {}
            for field_name in _SL_PERSIST_FIELDS:
                if field_name in data and data[field_name] is not None:
                    value = data[field_name]
                    clamped = _clamp_restored_value(field_name, value)
                    if clamped is not None:
                        kwargs[field_name] = clamped
            if not kwargs:
                return None
            if data.get("available_tracks"):
                tracks = data["available_tracks"]
                if isinstance(tracks, list) and all(isinstance(t, str) for t in tracks):
                    kwargs["available_tracks"] = tuple(tracks)
            return SoundLightFullState(**kwargs)
        except Exception:
            _LOGGER.debug("Failed to restore S&L state", exc_info=True)
            return None

    async def _async_save_state(self, state: SoundLightFullState) -> None:
        """Persist current S&L state to HA storage."""
        try:
            data = {}
            for field_name in _SL_PERSIST_FIELDS:
                val = getattr(state, field_name, None)
                if val is not None:
                    data[field_name] = val
            # Also save available_tracks
            if state.available_tracks:
                data["available_tracks"] = list(state.available_tracks)
            if data:
                await self._store.async_save(data)
        except Exception:
            _LOGGER.debug("Failed to save S&L state", exc_info=True)

    @callback
    def _on_sl_event(self, event: SoundLightEvent) -> None:
        """Handle a push event from NanitSoundLight.subscribe()."""
        if event.kind == SoundLightEventKind.CONNECTION_CHANGE:
            transport_connected = self.sound_light.connected
            if transport_connected:
                # Connection is up — cancel any pending unavailability timer
                # and mark connected immediately.
                self._cancel_availability_timer()
                if not self._sl_connected:
                    _LOGGER.info(
                        "S&L %s reconnected",
                        self.sound_light.speaker_uid,
                    )
                self._sl_connected = True
            elif self._sl_connected:
                # Connection just dropped — start the grace period.
                # Don't mark unavailable yet; give the transport time to reconnect.
                _LOGGER.debug(
                    "S&L %s disconnected (grace period %.0fs)",
                    self.sound_light.speaker_uid,
                    _AVAILABILITY_GRACE_SECONDS,
                )
                self._start_availability_timer()
            # If already disconnected and transport still disconnected,
            # do nothing — timer is already running or fired.

        self.async_set_updated_data(event.state)

        # Debounce state saves — at most every 5 seconds to avoid
        # overlapping writes from rapid state/sensor updates.
        if event.kind in (
            SoundLightEventKind.STATE_UPDATE,
            SoundLightEventKind.SENSOR_UPDATE,
        ):
            self._schedule_save(event.state)

    @callback
    def _schedule_save(self, state: SoundLightFullState) -> None:
        """Schedule a debounced state save (at most every 5 seconds)."""
        self._pending_save_state = state
        if self._save_timer is not None:
            # Timer already running — it will pick up the latest state
            return
        self._save_timer = async_call_later(self.hass, 5, self._do_save)

    @callback
    def _do_save(self, _now: object) -> None:
        """Execute the debounced state save."""
        self._save_timer = None
        if self._pending_save_state is not None:
            state = self._pending_save_state
            self._pending_save_state = None
            self.hass.async_create_task(self._async_save_state(state))

    @callback
    def _on_availability_timeout(self, _now: object) -> None:
        """Grace period expired — mark S&L entities unavailable."""
        self._availability_timer = None
        if not self.sound_light.connected:
            _LOGGER.warning(
                "S&L %s still disconnected after %.0fs grace period",
                self.sound_light.speaker_uid,
                _AVAILABILITY_GRACE_SECONDS,
            )
            self._sl_connected = False
            self.async_update_listeners()

    def _start_availability_timer(self) -> None:
        """Start (or restart) the grace period timer."""
        self._cancel_availability_timer()
        self._availability_timer = async_call_later(
            self.hass, _AVAILABILITY_GRACE_SECONDS, self._on_availability_timeout
        )

    def _cancel_availability_timer(self) -> None:
        """Cancel the grace period timer if running."""
        if self._availability_timer is not None:
            self._availability_timer()
            self._availability_timer = None

    async def async_shutdown(self) -> None:
        """Stop the S&L device and unsubscribe."""
        self._cancel_availability_timer()
        # Cancel debounced save timer and flush final state
        if self._save_timer is not None:
            self._save_timer()
            self._save_timer = None
        self._pending_save_state = None
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        # Save final state before stopping
        await self._async_save_state(self.sound_light.state)
        await self.sound_light.async_stop()
        await super().async_shutdown()
