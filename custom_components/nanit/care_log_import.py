"""Import care log totals into Home Assistant's long-term statistics.

Off unless switched on in the options (``is_care_log_statistics_enabled``).
Each Nanit sign-in with it on gets one ``CareLogImporter``, started at the
end of the entry's setup and stopped when it unloads.

Who writes a baby's statistics. The statistic ids carry only the baby's
code, which is the same whichever account sees the baby, so two sign-ins
that see one baby share its series and only one of them writes. Of the
sign-ins whose importer is running, that have polling on and that list the
baby, it is the one that has read the baby's care logs at least once and
was added to Home Assistant first (the entry's creation time, then its id),
leaving aside one that Nanit has kept refusing for three hours
(``refused_for_long`` of its care log reader). When that leaves none, and
Nanit has kept refusing at least one of them for that long, they all take
turns, those that have never read the baby's care logs included (Nanit
refused them since startup, say). At each run the one whose last failed
read is the oldest goes first, and one with none goes before all, so any
failed read passes the turn on. After a refusal each waits its own hour
before it asks Nanit again, and whichever Nanit lets in writes. While none
has read them yet and none is refused for that long, the first added of
them reads, so a failed first read is tried again. Nothing about this is
stored: it is worked out at every run, under a lock per baby that all
sign-ins share and that is held for the whole run, the wait for a second
read included. When the writer goes, the next one carries on the same
series: its next run updates the recent hours, and its next full run makes
the hours it covers match what it reads. That holds when a refused writer
is let in again and takes its turn back, also when its first run back is a
short one. While they don't take turns, a failed read is no handover unless
it makes that a refusal for three hours. After a shorter refusal, a "slow
down" from Nanit or a lost connection the writer keeps its turn, and it
waits out the hold when Nanit set one.

When it reads. A short run, about five minutes after each hour, reads the
25 whole UTC hours before the current one. A full run reads the history:
from 30 days before the earlier of the baby's birth date and the date it
was added to Nanit (three years back when Nanit gives neither), or from the
first stored row when that is earlier, in pieces of at most 90 days. A full run comes first after start or reload, then once a
day, and in place of a short run that would not join up with the hours
already covered (kept in memory, so after a restart the first run is a full
one). A full run that failed, or whose two reads disagreed, is tried again
``FULL_RETRY`` later, not at every tick; the ticks before then run short
runs, so new entries arrive with the next one that ends well. So is a full
run that held a kind back (step 3). A run starts a little earlier or later
in its hour than the one before it, so this wait and the day between full
runs both count as over ``TICK_SLACK`` early. An importer runs one run at a time,
babies one after another, at least a second between its requests, each
through the baby's care log reader and its hold. Ticks that come due
meanwhile are merged into one, and a full run that is due replaces a short
one. Before every request and every write the run checks that the importer
is not stopping, polling is on and the recorder is recording, and before a
write also that the end it fixed is still a finished hour.

A run, per baby:

1. The end is the start of the current UTC hour, fixed before the first
   request. When a row is already stored for that hour or a later one (the
   clock went back), the run stops before asking Nanit: it would see too
   little. A short run starts 25 hours before it, and carries on the stored
   sum from before. A full run starts at the history's first whole hour, or
   at the first stored row when that is earlier: so it checks every stored
   hour. The last request
   asks Nanit up to the end itself, so an entry in the hour's last second is
   not missed.
2. Each piece's entries dated outside it are left out first, then those
   outside the stretch (at the end, for one), then one copy per entry id is
   kept. A counted entry dated outside its piece, or a row the library could
   not read, means the read cannot confirm a lowering. A sleep session that
   began earlier, which Nanit returns whole, is ignored.
3. The stored rows are read once to decide. An amount the library rejected
   adds nothing, as on the sensors (``care_log_hours``). When no stored hour
   would go down, every hour is accepted. When one would (an entry deleted,
   lowered or moved, or its amount now rejected), the same stretch is read
   again, starting at least
   ``CONFIRM_DELAY`` after the first read finished, on the loop's monotonic
   clock. When the two reads agree on every entry (its id, and what it adds
   to which hour), every hour is accepted; otherwise nothing is written for
   the baby in this run, so an entry moved between two hours of the stretch
   never counts in both. A read that cannot confirm a lowering is not
   read again. Each kind of entry (diaper, bottle, nursing, pumping) with a
   stored hour that would go down is held back whole, and the other kinds
   are written. A row the library could not read can only take an entry out
   of a read, so a kind with no hour going down gets nothing but entries
   that were read. An entry keeps its kind, so one that was moved or edited
   lowers and raises within one kind and is held back or written as a
   whole. Holding back single series would not do, since a diaper changed
   from pee to poo would count in both. Such a run ends ``partial`` and
   counts as one that did not end well.
4. The running sums are worked out from the accepted hourly amounts,
   starting from the stored sum before the stretch, and every row that
   differs from what is stored is written, with both values: a value left
   out would be cleared. Each chunk of stored rows is read again just before
   its write, and when it is no longer what the decision saw (a late write
   landed), the run stops there, so nothing is lowered that a second read
   has not confirmed, unless a write is still queued then (below).

Writes are not read back. A write that is lost, or lands after a newer one,
is repaired by the next full run that reads the stored rows after it has
landed. So is a lowering written after one read: when a reload comes while
a database backup still holds back the last run's write, the full run after
it decides on rows without that write, and can lower it once it lands. An
entry moved from outside a short run's 25 hours into them counts
twice until the next full run sees both hours (stated in the README).

Privacy: log lines hold no uid, baby code or name, and diagnostics say
nothing about the baby's day.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any

from homeassistant.components.recorder.db_schema import Statistics
from homeassistant.components.recorder.models import StatisticData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistic_during_period,
    statistics_during_period,
)
from homeassistant.components.recorder.util import get_instance, session_scope
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_utc_time_change
from homeassistant.helpers.recorder import DATA_INSTANCE
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from aionanit.exceptions import NanitError
from aionanit.models import Baby, CareLogFetch

from .baby_code import baby_code
from .care_log_hours import (
    BOTTLE,
    DIAPER,
    HOUR_SECONDS,
    NURSING,
    PUMPING,
    SERIES_KINDS,
    CareLogSeries,
    EntryContribution,
    HourlyAmounts,
    entry_contribution,
    hour_start,
    latest_by_uid,
    sum_contributions,
)
from .care_log_statistics import (
    async_statistic_names,
    statistic_baby_name,
    statistic_id,
    statistic_metadata,
)
from .const import DOMAIN

if TYPE_CHECKING:
    from . import NanitConfigEntry
    from .coordinator import NanitCareLogCoordinator
    from .hub import NanitHub

_LOGGER = logging.getLogger(__name__)

SHORT_RUN_HOURS = 25
FULL_RUN_EVERY = timedelta(days=1)
# After a full run that failed, whose reads disagreed or that held a kind
# back, the next one waits this long.
FULL_RETRY = timedelta(hours=3)
# A run starts a little earlier or later in its hour than the one before it,
# so a wait between full runs that is this close to over counts as over.
TICK_SLACK = timedelta(minutes=30)
# How long after the first read finished the second one may start.
CONFIRM_DELAY = 300.0
# The least time between two requests of one importer, in seconds.
REQUEST_GAP = 1.0
TICK_MINUTE = 5
HISTORY_MARGIN = timedelta(days=30)
HISTORY_FALLBACK = timedelta(days=3 * 365)
# Nanit's care logs are younger than this (as the calendar assumes).
HISTORY_EARLIEST = datetime(2014, 1, 1, tzinfo=UTC)
PIECE_SECONDS = 90 * 24 * HOUR_SECONDS
# How many hours of stored rows are read, and written, at a time.
CHUNK_HOURS = 2000
# How far a stored value may be from its target and still count as equal.
TOLERANCE = 1e-6

_COUNTED = frozenset({DIAPER, BOTTLE, NURSING, PUMPING})

type _Rows = dict[str, dict[int, tuple[float | None, float | None]]]


# ---------------------------------------------------------------------------
# Reading Nanit (pure)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StretchRead:
    """One read of the hours ``[start, end)``.

    ``entries`` holds, by entry id, what each counted entry inside the
    stretch adds; ``amounts`` is their sum per hour. ``confirmable`` is False
    when the read cannot confirm a lowering (see the module docstring).
    """

    entries: Mapping[str, EntryContribution]
    amounts: HourlyAmounts
    confirmable: bool


def read_pieces(start: int, end: int) -> list[tuple[int, int]]:
    """Split the hours ``[start, end)`` into inclusive request ranges, oldest first.

    The last one reaches ``end`` itself: Nanit's times can have fractions of
    a second, so asking up to the second before would miss an entry in the
    last second of the last hour. Each is at most ``PIECE_SECONDS`` long.
    Nanit includes both ends, so neighbouring pieces share one second; an
    entry at it comes back twice and is kept once.
    """
    pieces: list[tuple[int, int]] = []
    low = start
    while True:
        high = min(low + PIECE_SECONDS, end)
        pieces.append((low, high))
        if high >= end:
            return pieces
        low = high


def read_stretch(fetches: Iterable[CareLogFetch], start: int, end: int) -> StretchRead:
    """Turn the answers of one read of ``[start, end)`` into its entries."""
    confirmable = True
    inside = []
    for fetch in fetches:
        if fetch.dropped:
            confirmable = False
        for log in fetch.logs:
            if not fetch.start <= log.timestamp <= fetch.end:
                if log.log_type in _COUNTED:
                    confirmable = False
            elif start <= log.timestamp < end:
                inside.append(log)
    entries: dict[str, EntryContribution] = {}
    for log in latest_by_uid(inside):
        contribution = entry_contribution(log)
        if contribution is not None:
            entries[log.uid] = contribution
    return StretchRead(
        entries=entries,
        amounts=sum_contributions(entries.values()),
        confirmable=confirmable,
    )


def history_start(baby: Baby, now: datetime) -> int:
    """Return the first whole UTC hour a full run reads."""
    known: list[float] = []
    if baby.birth_date is not None:
        known.append(datetime.combine(baby.birth_date, time(), UTC).timestamp())
    if baby.created_at is not None and math.isfinite(baby.created_at):
        known.append(baby.created_at)
    if known:
        start = min(known) - HISTORY_MARGIN.total_seconds()
    else:
        start = (now - HISTORY_FALLBACK).timestamp()
    start = max(start, HISTORY_EARLIEST.timestamp())
    return math.ceil(start / HOUR_SECONDS) * HOUR_SECONDS


def _amount(amounts: HourlyAmounts, series: CareLogSeries, hour: int) -> float:
    return amounts.amounts.get(hour, {}).get(series, 0.0)


def _first_amount_hour(amounts: HourlyAmounts, series: CareLogSeries) -> int | None:
    """Return the first hour a series has an entry in (``amounts`` is oldest first)."""
    return next((hour for hour, values in amounts.amounts.items() if series in values), None)


def _differs(stored: float | None, target: float) -> bool:
    """Return whether a stored value is missing or not within ``TOLERANCE`` of its target."""
    return stored is None or not abs(stored - target) <= TOLERANCE


def _chunks(start: int, end: int) -> Iterator[tuple[int, int]]:
    step = CHUNK_HOURS * HOUR_SECONDS
    for low in range(start, end, step):
        yield low, min(low + step, end)


def _digest(rows: _Rows) -> int:
    """Return a fingerprint of some stored rows, to tell whether they changed."""
    return hash(
        tuple(
            sorted(
                (sid, hour, *values)
                for sid, found in rows.items()
                for hour, values in found.items()
            )
        )
    )


def _utc(hour: int) -> datetime:
    return datetime.fromtimestamp(hour, UTC)


# ---------------------------------------------------------------------------
# The recorder
# ---------------------------------------------------------------------------


def recorder_ready(hass: HomeAssistant) -> bool:
    """Return whether the recorder is set up, its database ready, and it is recording.

    False while a migration runs, after the recorder stopped or gave up on a
    backlog, and while ``recorder.disable`` has paused it.
    """
    if "recorder" not in hass.config.components:
        return False
    instance = hass.data.get(DATA_INSTANCE)
    if instance is None:
        return False
    ready = instance.async_db_ready
    if not ready.done() or ready.cancelled() or not ready.result():
        return False
    return bool(not instance.migration_in_progress and instance.recording and instance.enabled)


def _read_rows(hass: HomeAssistant, sids: set[str], low: int, high: int) -> _Rows:
    """Return the stored rows of some statistics in ``[low, high)``, by id and hour."""
    found = statistics_during_period(
        hass, _utc(low), _utc(high), sids, "hour", None, {"state", "sum"}
    )
    return {
        sid: {int(row["start"]): (row.get("state"), row.get("sum")) for row in rows}
        for sid, rows in found.items()
    }


def _read_stored_from(hass: HomeAssistant, sids: set[str], hour: int) -> bool:
    """Return whether any of some statistics has a row stored at ``hour`` or later."""
    found = statistics_during_period(hass, _utc(hour), None, sids, "hour", None, {"state"})
    return any(found.values())


def _read_first_stored(hass: HomeAssistant, sids: set[str]) -> int | None:
    """Return the hour of the first stored row of any of some statistics, None without rows.

    Rows before ``HISTORY_EARLIEST`` are left out, as a full run reads no
    earlier. One row per statistic, from the recorder's index on its id and
    start: asking for months would load every hourly row to build them.
    """
    with session_scope(hass=hass, read_only=True) as session:
        metadata = get_instance(hass).statistics_meta_manager.get_many(session, statistic_ids=sids)
        starts = [
            start
            for metadata_id, _meta in metadata.values()
            if (
                start := session.scalar(
                    select(Statistics.start_ts)
                    .where(
                        Statistics.metadata_id == metadata_id,
                        Statistics.start_ts >= HISTORY_EARLIEST.timestamp(),
                    )
                    .order_by(Statistics.start_ts)
                    .limit(1)
                )
            )
            is not None
        ]
    return hour_start(min(starts)) if starts else None


def _read_sums_before(hass: HomeAssistant, sids: list[str], hour: int) -> dict[str, float | None]:
    """Return each statistic's newest stored sum before ``hour``, None when it has none.

    ``change`` with no start is that sum less 0: one row, read by time.
    """
    sums: dict[str, float | None] = {}
    for sid in sids:
        change = statistic_during_period(hass, None, _utc(hour), sid, {"change"}, None).get(
            "change"
        )
        sums[sid] = None if change is None else float(change)
    return sums


@dataclass(frozen=True)
class _Survey:
    """What the stored rows of a stretch say, read once before anything is written."""

    # The kinds of entry with a series of which a stored hour would go down.
    lowering: frozenset[str]
    first_stored: Mapping[CareLogSeries, int]
    sums_before: Mapping[CareLogSeries, float | None]
    # One fingerprint per chunk of stored rows, all series.
    digests: tuple[int, ...]


class _StopRunError(Exception):
    """The run stops before its next request or write; ``reason`` says why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


# ---------------------------------------------------------------------------
# The importer
# ---------------------------------------------------------------------------


@dataclass
class _Shared:
    """What every importer in this Home Assistant shares."""

    importers: dict[str, CareLogImporter] = field(default_factory=dict)
    locks: dict[str, asyncio.Lock] = field(default_factory=dict)


_SHARED: HassKey[_Shared] = HassKey(f"{DOMAIN}_care_log_import")


def _shared(hass: HomeAssistant) -> _Shared:
    return hass.data.setdefault(_SHARED, _Shared())


@dataclass
class _BabyState:
    """What an importer remembers about one baby, in memory only."""

    # The end of the last run that wrote every kind.
    covered_until: int | None = None
    # When the last full run finished, on the loop's monotonic clock.
    last_full: float | None = None
    # When a full run that failed, whose reads disagreed or that held a kind
    # back started. None after one that ended well.
    full_attempt: float | None = None
    # Whether a read of this importer succeeded.
    has_read: bool = False
    # How the last run ended, for diagnostics.
    result: str | None = None
    # How many kinds of entry the last full run that wrote held back. A
    # short run leaves it as it is.
    full_run_kinds_held: int = 0
    # When a run of this importer last ended in a failed read, on the loop's
    # monotonic clock. Stamped for any writer, and used only while the
    # sign-ins take turns (``is_writer``).
    read_failed_at: float | None = None


class CareLogImporter:
    """Import one Nanit sign-in's care log totals into long-term statistics."""

    def __init__(self, hass: HomeAssistant, entry: NanitConfigEntry, hub: NanitHub) -> None:
        """Initialize the importer; nothing runs until ``async_start``."""
        self.hass = hass
        self.entry = entry
        self.hub = hub
        self._babies: dict[str, _BabyState] = {}
        self._unsubscribe: list[CALLBACK_TYPE] = []
        self._task: asyncio.Task[None] | None = None
        self._started = False
        self._pending = False
        self._pending_full = False
        self._stopping = False
        self._last_request: float | None = None

    @callback
    def async_start(self) -> None:
        """Take part in choosing writers, and run after Home Assistant has started."""
        _shared(self.hass).importers[self.entry.entry_id] = self
        self._unsubscribe.append(async_at_started(self.hass, self._async_started))
        self._unsubscribe.append(
            async_track_utc_time_change(self.hass, self._async_tick, minute=TICK_MINUTE, second=0)
        )

    async def async_stop(self) -> None:
        """Stop: nothing more is read or written, and the run under way ends.

        Every caller returns only once that run has ended, a database read
        it was waiting for included.
        """
        self._stopping = True
        importers = _shared(self.hass).importers
        if importers.get(self.entry.entry_id) is self:
            del importers[self.entry.entry_id]
        for unsubscribe in self._unsubscribe:
            unsubscribe()
        self._unsubscribe.clear()
        task = self._task
        if task is None:
            return
        if not task.done() and not task.cancelling():
            # Once: another stop arriving later must not cut short the
            # run's wait for a database read.
            task.cancel()
        await asyncio.wait([task])

    @callback
    def _async_started(self, _hass: HomeAssistant) -> None:
        self._started = True
        self._request(full=True)

    @callback
    def _async_tick(self, _now: datetime) -> None:
        if self._started:
            self._request(full=False)

    @callback
    def _request(self, *, full: bool) -> None:
        if self._stopping:
            return
        self._pending = True
        self._pending_full = self._pending_full or full
        if self._task is None or self._task.done():
            self._task = self.entry.async_create_background_task(
                self.hass, self._async_work(), f"{DOMAIN} care log statistics"
            )

    async def _async_work(self) -> None:
        while self._pending and not self._stopping:
            full = self._pending_full
            self._pending = self._pending_full = False
            for coordinator in list(self.hub.care_log_coordinators.values()):
                if self._stopping:
                    return
                baby = coordinator.baby
                state = self._babies.setdefault(baby.uid, _BabyState())
                try:
                    state.result = await self.async_run_baby(baby, full=full)
                except NanitError as err:
                    state.result = "read_failed"
                    _LOGGER.debug("Care log statistics: a read failed (%s)", type(err).__name__)
                except (SQLAlchemyError, HomeAssistantError) as err:
                    state.result = "recorder_failed"
                    _LOGGER.warning(
                        "Care log statistics could not be read or written (%s)",
                        type(err).__name__,
                    )

    def is_writer(self, baby_uid: str) -> bool:
        """Return whether this sign-in writes a baby's statistics now (see the module docstring)."""
        able: list[CareLogImporter] = []
        # Every candidate, and when its last failed read was.
        failed_at: dict[CareLogImporter, float] = {}
        any_refused = False
        for importer in _shared(self.hass).importers.values():
            if importer._stopping or importer.entry.pref_disable_polling:
                continue
            coordinator = importer.hub.care_log_coordinators.get(baby_uid)
            if coordinator is None:
                continue
            state = importer._babies.get(baby_uid)
            has_read = coordinator.data is not None or (state is not None and state.has_read)
            refused = coordinator.refused_for_long
            any_refused = any_refused or refused
            if has_read and not refused:
                able.append(importer)
            # One with no failed read goes before all.
            failed = state.read_failed_at if state is not None else None
            failed_at[importer] = -math.inf if failed is None else failed

        def added(importer: CareLogImporter) -> tuple[datetime, str]:
            return importer.entry.created_at, importer.entry.entry_id

        if able:
            return min(able, key=added) is self
        if any_refused:
            # Nanit keeps refusing at least one: they take turns.
            return min(failed_at, key=lambda one: (failed_at[one], added(one))) is self
        # None has read yet. Without a long refusal a failure is no handover.
        return min(failed_at, key=added, default=None) is self

    def _check(self, end: int | None = None) -> None:
        """Stop the run unless it may go on; before a write, also unless ``end`` has passed."""
        if self._stopping:
            raise _StopRunError("stopped")
        if self.entry.pref_disable_polling:
            raise _StopRunError("polling_off")
        if not recorder_ready(self.hass):
            raise _StopRunError("recorder_unavailable")
        if end is not None and hour_start(dt_util.utcnow().timestamp()) < end:
            # The clock went back: the end would be an unfinished hour.
            raise _StopRunError("clock_changed")

    async def async_run_baby(self, baby: Baby, *, full: bool) -> str:
        """Run once for one baby and return how it ended."""
        lock = _shared(self.hass).locks.setdefault(baby_code(baby.uid), asyncio.Lock())
        async with lock:
            if self._stopping:
                return "stopped"
            if not self.is_writer(baby.uid):
                return "not_writer"
            state = self._babies.setdefault(baby.uid, _BabyState())
            attempt = state.full_attempt
            try:
                return await self._async_run(baby, state, full=full)
            except _StopRunError as stop:
                # Not Nanit's doing: this run's own full attempt does not
                # count, and an earlier one's wait stays as it was.
                state.full_attempt = attempt
                return stop.reason
            except NanitError:
                state.read_failed_at = self.hass.loop.time()
                raise

    async def _async_run(self, baby: Baby, state: _BabyState, *, full: bool) -> str:
        self._check()
        loop = self.hass.loop
        now = dt_util.utcnow()
        end = hour_start(now.timestamp())
        short_start = end - SHORT_RUN_HOURS * HOUR_SECONDS
        covered = state.covered_until is not None and state.covered_until >= short_start
        due = state.last_full is None or (
            loop.time() - state.last_full >= (FULL_RUN_EVERY - TICK_SLACK).total_seconds()
        )
        # A full run that failed stays due until one ends well: short runs
        # meanwhile cover only the last 25 hours.
        full = full or due or not covered or state.full_attempt is not None
        if state.full_attempt is not None and (
            loop.time() - state.full_attempt < (FULL_RETRY - TICK_SLACK).total_seconds()
        ):
            # A short run meanwhile, also when it does not join up with the
            # hours covered: the full run that ends well fills the gap.
            full = False
        code = baby_code(baby.uid)
        sids = {statistic_id(code, series) for series in CareLogSeries}
        if await self._async_db(_read_stored_from, self.hass, sids, end):
            return "clock_behind"
        if full:
            state.full_attempt = loop.time()
            stored = await self._async_db(_read_first_stored, self.hass, sids)
            start = history_start(baby, now)
            if stored is not None:
                start = min(start, stored)
        else:
            start = short_start
        if start >= end:
            # Nanit was not asked: no attempt for short runs to follow.
            raise _StopRunError("nothing_to_read")

        coordinator = self.hub.care_log_coordinators[baby.uid]
        first = await self._async_read(coordinator, start, end)
        state.has_read = True
        first_done = loop.time()
        survey = await self._async_survey(code, first, start, end)
        held: frozenset[str] = frozenset()
        if survey.lowering:
            confirmable = first.confirmable
            if confirmable:
                await asyncio.sleep(max(0.0, first_done + CONFIRM_DELAY - loop.time()))
                second = await self._async_read(coordinator, start, end)
                if second.entries != first.entries:
                    return "deferred"
                confirmable = second.confirmable
            if not confirmable:
                held = survey.lowering
        self._check(end)
        names = await async_statistic_names(self.hass, statistic_baby_name(baby.name, code))
        await self._async_write(code, names, first, start, end, survey, held)
        if full:
            state.full_run_kinds_held = len(held)
        if held:
            # Nothing else is kept, as after a run that wrote nothing, so a
            # full run is tried again FULL_RETRY later.
            return "partial"
        state.covered_until = end
        if full:
            state.last_full = loop.time()
            state.full_attempt = None
        return "ok"

    async def _async_read(
        self, coordinator: NanitCareLogCoordinator, start: int, end: int
    ) -> StretchRead:
        """Read a stretch from Nanit, piece by piece, through the baby's hold."""
        client = self.hub.client
        uid = coordinator.baby.uid
        fetches: list[CareLogFetch] = []
        for low, high in read_pieces(start, end):
            await self._async_space_requests()
            self._check()
            fetches.append(
                await coordinator.async_request(
                    partial(client.async_get_calendar_result, uid, low, high)
                )
            )
        # A long history is many entries: not on the event loop.
        return await self.hass.async_add_executor_job(read_stretch, fetches, start, end)

    async def _async_space_requests(self) -> None:
        loop = self.hass.loop
        if self._last_request is not None:
            wait = self._last_request + REQUEST_GAP - loop.time()
            if wait > 0:
                await asyncio.sleep(wait)
        self._last_request = loop.time()

    async def _async_db[T](self, job: Callable[..., T], *args: Any) -> T:
        """Run a database read in the recorder's executor.

        A stop does not leave the read running: the run waits for it to end,
        then stops, so the recorder never closes its database under it.
        """
        future = get_instance(self.hass).async_add_executor_job(job, *args)
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            # However often the run is cancelled meanwhile.
            while not future.done():
                try:
                    await asyncio.wait([future])
                except asyncio.CancelledError:
                    continue
            raise

    async def _async_survey(self, code: str, read: StretchRead, start: int, end: int) -> _Survey:
        """Read the stored rows once for the kinds with a lowered hour and where series start."""
        sids = {series: statistic_id(code, series) for series in CareLogSeries}
        sums = await self._async_db(_read_sums_before, self.hass, list(sids.values()), start)
        lowering: set[str] = set()
        first_stored: dict[CareLogSeries, int] = {}
        digests: list[int] = []
        for low, high in _chunks(start, end):
            rows = await self._async_db(_read_rows, self.hass, set(sids.values()), low, high)
            digests.append(_digest(rows))
            for series, sid in sids.items():
                stored = rows.get(sid)
                if not stored:
                    continue
                first_stored.setdefault(series, min(stored))
                if SERIES_KINDS[series] not in lowering and any(
                    state is not None and _amount(read.amounts, series, hour) < state - TOLERANCE
                    for hour, (state, _sum) in stored.items()
                ):
                    lowering.add(SERIES_KINDS[series])
            await asyncio.sleep(0)
        return _Survey(
            lowering=frozenset(lowering),
            first_stored=first_stored,
            sums_before={series: sums[sid] for series, sid in sids.items()},
            digests=tuple(digests),
        )

    async def _async_write(
        self,
        code: str,
        names: Mapping[CareLogSeries, str],
        read: StretchRead,
        start: int,
        end: int,
        survey: _Survey,
        held: frozenset[str] = frozenset(),
    ) -> None:
        """Write every row of the stretch that differs from what is stored, held kinds aside."""
        # Per series: the first hour it has a row in, and the running sum.
        series_from: dict[CareLogSeries, list[Any]] = {}
        for series in CareLogSeries:
            if SERIES_KINDS[series] in held:
                continue
            before = survey.sums_before[series]
            if before is not None:
                series_from[series] = [start, before]
                continue
            known = [
                hour
                for hour in (
                    survey.first_stored.get(series),
                    _first_amount_hour(read.amounts, series),
                )
                if hour is not None
            ]
            if known:
                series_from[series] = [min(known), 0.0]
        if not series_from:
            return
        all_sids = {statistic_id(code, series) for series in CareLogSeries}
        for chunk, (low, high) in enumerate(_chunks(start, end)):
            rows = await self._async_db(_read_rows, self.hass, all_sids, low, high)
            if _digest(rows) != survey.digests[chunk]:
                # A late write landed since the decision: nothing it did not see is written.
                raise _StopRunError("stored_rows_changed")
            for series, progress in series_from.items():
                first, total = progress
                stored = rows.get(statistic_id(code, series), {})
                batch: list[StatisticData] = []
                for hour in range(max(low, first), high, HOUR_SECONDS):
                    stored_state, stored_sum = stored.get(hour, (None, None))
                    state = _amount(read.amounts, series, hour)
                    total += state
                    if _differs(stored_state, state) or _differs(stored_sum, total):
                        batch.append(StatisticData(start=_utc(hour), state=state, sum=total))
                progress[1] = total
                if batch:
                    self._check(end)
                    async_add_external_statistics(
                        self.hass, statistic_metadata(code, series, names[series]), batch
                    )
            await asyncio.sleep(0)

    def diagnostics(self) -> dict[str, Any]:
        """Return, per baby by position, whether this sign-in writes, and how its runs went.

        ``full_run_kinds_held`` is how many kinds of entry the last full run
        that wrote held back. The hourly runs leave it as it is, so it can
        differ from what ``last_result`` says about the last run.
        """
        now = self.hass.loop.time()
        babies = []
        for coordinator in self.hub.care_log_coordinators.values():
            state = self._babies.get(coordinator.baby.uid, _BabyState())
            babies.append(
                {
                    "writer": self.is_writer(coordinator.baby.uid),
                    "last_result": state.result,
                    "full_run_kinds_held": state.full_run_kinds_held,
                    "hours_since_full_run": (
                        None
                        if state.last_full is None
                        else round((now - state.last_full) / HOUR_SECONDS, 1)
                    ),
                }
            )
        return {"enabled": True, "babies": babies}
