"""A baby's sleep state, and the day's sleep summary, from the activity timeline.

Pure functions, kept free of Home Assistant's runtime so they are quick to
test: timeline entries in, the sleep log, the state and the summary out.
The summary's rules are in ``build_sleep_day``.

The rules:

- A state-changing event starts a state: falling asleep or being put down
  asleep makes the baby asleep; waking up or being put in bed, awake; being
  taken out of bed, out of bed. A visit only changes the state when the baby
  fell asleep or woke up during it (``ActivityEvent.detail_key``). Motion and
  sound change nothing.
- A fetch returns only the newest few entries, and motion and sound can fill
  it, so the coordinator keeps a log of state-changing events
  (``update_sleep_log``) and the state is the newest event in it
  (``sleep_status``).
- Nanit picks a fetch's entries by when they happened, not by when it
  recorded them, whether it is the newest few or a time range. So a logged
  event that is newer than the start of what a fetch covers but missing
  from it was withdrawn by Nanit, and is dropped; the state then falls back
  to the newest event still logged. An event in the same second as the
  oldest entry of the newest few could sit either side of the cut, so it is
  kept.
- The log keeps SLEEP_LOG_HOURS of events, and always its newest one, so a
  state that lasts longer than that (a camera switched off for a weekend)
  is not forgotten.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta

from homeassistant.util import dt as dt_util

from aionanit.models import ActivityEvent

from .const import (
    BEDTIME_FROM_HOUR,
    BEDTIME_REJOIN_MINUTES,
    MORNING_END_HOUR,
    MORNING_REJOIN_MINUTES,
    NIGHT_END_HOUR,
    NIGHT_MIN_HOURS,
    NIGHT_REJOIN_HOURS,
    NIGHT_START_HOUR,
    SLEEP_EVENT_DELAY_MINUTES,
    SLEEP_LOG_HOURS,
    SLEEP_MERGE_MINUTES,
)

SLEEP_STATE_ASLEEP = "asleep"
SLEEP_STATE_AWAKE = "awake"
SLEEP_STATE_OUT_OF_BED = "out_of_bed"
SLEEP_STATES = (SLEEP_STATE_ASLEEP, SLEEP_STATE_AWAKE, SLEEP_STATE_OUT_OF_BED)
_SLEEP_STATE_BY_EVENT: dict[str, str] = {
    "FELL_ASLEEP": SLEEP_STATE_ASLEEP,
    "PUT_TO_SLEEP": SLEEP_STATE_ASLEEP,
    "VISIT_FELL_ASLEEP": SLEEP_STATE_ASLEEP,
    "WOKE_UP": SLEEP_STATE_AWAKE,
    "PUT_IN_BED": SLEEP_STATE_AWAKE,
    "VISIT_WOKE_UP": SLEEP_STATE_AWAKE,
    "REMOVED": SLEEP_STATE_OUT_OF_BED,
    "REMOVED_ASLEEP": SLEEP_STATE_OUT_OF_BED,
}


def sleep_state_of(event: ActivityEvent) -> str | None:
    """Return the sleep state an event starts, or None when it starts none."""
    return _SLEEP_STATE_BY_EVENT.get(event.detail_key) or _SLEEP_STATE_BY_EVENT.get(event.key)


@dataclass(frozen=True)
class SleepBlock:
    """A stretch of sleep: times asleep with only short wakes between them.

    ``end`` is None while it goes on. ``asleep`` leaves the wakes out, and
    ``wakings`` counts them.
    """

    start: datetime
    end: datetime | None
    asleep: timedelta
    wakings: int


@dataclass(frozen=True)
class SleepDay:
    """Today's sleep summary: wake window, naps and the night around them.

    ``last_woke`` is when the baby's last sleep ended, the start of the wake
    window. ``woke_for_day`` is the end of the night that ended today, None
    until it has. ``bedtime`` is the start of the newest night, tonight's
    once it has begun. ``last_night`` is the newest night that has ended.
    ``naps`` are today's blocks after the night, the last one possibly still
    going (its ``end`` is None).
    """

    last_woke: datetime | None = None
    woke_for_day: datetime | None = None
    bedtime: datetime | None = None
    last_night: SleepBlock | None = None
    naps: tuple[SleepBlock, ...] = ()

    @property
    def nap_sleep(self) -> timedelta:
        """Return the time asleep in today's naps that have ended.

        A nap still going counts once it ends: its wake reaches the timeline
        about 15 minutes late, so counting it up to now would add minutes
        and then take them back.
        """
        return sum((nap.asleep for nap in self.naps if nap.end is not None), timedelta())


@dataclass(frozen=True)
class SleepStatus:
    """A baby's sleep state, the timeline event that started it, and the day's summary.

    ``event`` is None (and the state unknown) until a fetch has returned an
    event that starts a state.
    """

    event: ActivityEvent | None = None
    day: SleepDay = field(default_factory=SleepDay)

    @property
    def state(self) -> str | None:
        """Return the sleep state, or None when it is not known yet."""
        return sleep_state_of(self.event) if self.event is not None else None

    @property
    def since(self) -> datetime | None:
        """Return when the current state started."""
        return dt_util.utc_from_timestamp(self.event.timestamp) if self.event else None


def order_event(event: ActivityEvent) -> tuple[float, str]:
    """Return a sort key for events: by time, then uid to settle ties."""
    return (event.timestamp, event.uid)


def update_sleep_log(
    log: Mapping[str, ActivityEvent],
    events: Iterable[ActivityEvent],
    now: float,
    complete_after: float | None = None,
) -> dict[str, ActivityEvent]:
    """Return the sleep log, by event uid, with a fetch's state changes added.

    ``complete_after`` is the time after which the fetch holds every row:
    the start of a time range, or the oldest row of the newest few (the
    default). A logged event newer than it that the fetch doesn't have was
    withdrawn, and is dropped. So are events older than SLEEP_LOG_HOURS
    before ``now`` (Unix time), except the newest.
    """
    events = tuple(events)
    kept = dict(log)
    if complete_after is None and events:
        complete_after = min(event.timestamp for event in events)
    if complete_after is not None:
        uids = {event.uid for event in events}
        kept = {
            uid: event
            for uid, event in kept.items()
            if event.timestamp <= complete_after or uid in uids
        }
    for event in events:
        if sleep_state_of(event) is not None:
            kept[event.uid] = event
    newest = max(kept.values(), key=order_event, default=None)
    cutoff = now - SLEEP_LOG_HOURS * 3600
    return {
        uid: event for uid, event in kept.items() if event.timestamp >= cutoff or event is newest
    }


def sleep_status(log: Iterable[ActivityEvent]) -> SleepStatus:
    """Return the sleep status the newest logged event gives."""
    return SleepStatus(event=max(log, key=order_event, default=None))


@dataclass
class _Block:
    start: float
    end: float | None
    asleep: float
    periods: int


def _sleep_periods(events: Iterable[ActivityEvent]) -> tuple[list[_Block], float | None]:
    """Return the times asleep, oldest first, and when the last one ended.

    Being taken out of bed, awake or asleep, ends a time asleep: the timeline
    doesn't see the baby again until they are back in bed.
    """
    periods: list[_Block] = []
    start: float | None = None
    last_woke: float | None = None
    for event in sorted(events, key=order_event):
        state = sleep_state_of(event)
        if state == SLEEP_STATE_ASLEEP:
            if start is None:
                start = event.timestamp
        elif state is not None and start is not None:
            periods.append(_Block(start, event.timestamp, event.timestamp - start, 1))
            last_woke = event.timestamp
            start = None
    if start is not None:
        periods.append(_Block(start, None, 0.0, 1))
    return periods, last_woke


def _join(block: _Block, other: _Block) -> None:
    block.end = other.end
    block.asleep += other.asleep
    block.periods += other.periods


def _in_night_window(at: datetime) -> bool:
    return at.hour >= NIGHT_START_HOUR or at.hour < NIGHT_END_HOUR


def _rejoin_seconds(at: datetime) -> float:
    """Return how soon after a night's end sleep starting at ``at`` still joins it."""
    if _in_night_window(at):
        return NIGHT_REJOIN_HOURS * 3600
    if at.hour < MORNING_END_HOUR:
        return MORNING_REJOIN_MINUTES * 60
    return 0


def build_sleep_day(
    events: Iterable[ActivityEvent],
    now: datetime,
    logged: Iterable[tuple[float, float, float]] = (),
) -> SleepDay:
    """Return the sleep summary the timeline's state changes give at ``now``.

    ``now`` is timezone-aware, and its zone decides "today" and the night
    window. The rules, with the thresholds in const.py:

    - Sleep with a wake shorter than SLEEP_MERGE_MINUTES in it is one block.
    - A night is a block that starts in the night window (NIGHT_START_HOUR
      to NIGHT_END_HOUR) and lasts NIGHT_MIN_HOURS or more. A block in the
      window that is still going is neither a night nor a nap until it has
      lasted that long or has ended, so neither *Bedtime* nor *Naps today*
      counts it and then takes it back.
    - A later block joins the night when it starts soon after the night's
      end (``_rejoin_seconds``): within hours at night, within the hour early
      in the morning (a feed, then back to sleep). An earlier block that
      starts from BEDTIME_FROM_HOUR and ends within BEDTIME_REJOIN_MINUTES
      of the night's start joins it too (a wake early in the night).
    - A night is over once no sleep could join it any more, judged as of
      SLEEP_EVENT_DELAY_MINUTES ago, so that sleep which would join it has
      reached the timeline by then. Its end is when the baby woke for the
      day, so that time is never shown and then taken back. Being out of bed
      doesn't end it: a feed, then back to bed, is common in the morning too.
    - Naps are the blocks that start today after the baby woke for the day
      (or after NIGHT_END_HOUR before then).
    - ``logged`` is sleep a parent logged by hand (start, end and time
      asleep, Unix times): naps outside the crib, which the camera doesn't
      see. One that overlaps sleep the camera saw is left out, since the
      camera's times are the exact ones. The others count as naps by the
      same rule, and one that ended later than the camera's last wake moves
      *Wake window start*.
    """
    tz = now.tzinfo
    events = tuple(events)
    periods, last_woke = _sleep_periods(events)
    if periods and periods[-1].end is None:
        periods[-1].asleep = max(now.timestamp() - periods[-1].start, 0.0)

    def local(ts: float) -> datetime:
        return datetime.fromtimestamp(ts, tz)

    # Short wakes join the sleep either side into one block.
    blocks: list[_Block] = []
    for period in periods:
        previous = blocks[-1] if blocks else None
        if (
            previous is not None
            and previous.end is not None
            and period.start - previous.end < SLEEP_MERGE_MINUTES * 60
        ):
            _join(previous, period)
        else:
            blocks.append(_Block(period.start, period.end, period.asleep, period.periods))

    nights: list[_Block] = []
    others: list[_Block] = []
    for block in blocks:
        starts = local(block.start)
        in_window = _in_night_window(starts)
        night = nights[-1] if nights else None
        if (
            night is not None
            and night.end is not None
            and block.start - night.end < _rejoin_seconds(starts)
        ):
            _join(night, block)
            continue
        if not in_window:
            others.append(block)
            continue
        lasted = (block.end if block.end is not None else now.timestamp()) - block.start
        if lasted < NIGHT_MIN_HOURS * 3600:
            if block.end is not None:
                others.append(block)
            # Still going and not yet long enough: undecided, so left out.
            continue
        # A night. A short block just before it, from bedtime on, is its start.
        while (
            others
            and others[-1].end is not None
            and local(others[-1].start).hour >= BEDTIME_FROM_HOUR
            and block.start - others[-1].end < BEDTIME_REJOIN_MINUTES * 60
        ):
            early = others.pop()
            _join(early, block)
            block = early
        nights.append(_Block(block.start, block.end, block.asleep, block.periods))

    def public(block: _Block) -> SleepBlock:
        return SleepBlock(
            start=local(block.start),
            end=local(block.end) if block.end is not None else None,
            asleep=timedelta(seconds=round(block.asleep)),
            wakings=block.periods - 1,
        )

    # Every event up to here has reached the timeline, and sleep starting
    # from here on can join a night only within a time that shrinks through
    # the morning, so a night over as of here stays over.
    settled = now - timedelta(minutes=SLEEP_EVENT_DELAY_MINUTES)

    def over(night: _Block) -> bool:
        if night.end is None:
            return False
        return settled.timestamp() - night.end >= _rejoin_seconds(settled)

    seen = [*blocks]
    for start, end, asleep in logged:
        overlaps = any(
            start < (block.end if block.end is not None else now.timestamp()) and block.start < end
            for block in seen
        )
        if overlaps or end > now.timestamp():
            continue
        others.append(_Block(start, end, asleep, 1))
        if last_woke is None or end > last_woke:
            last_woke = end
    others.sort(key=lambda block: block.start)

    today = now.date()
    ended = [night for night in nights if over(night)]
    last_night = ended[-1] if ended else None
    woke_for_day = (
        local(last_night.end)
        if last_night is not None
        and last_night.end is not None
        and local(last_night.end).date() == today
        else None
    )
    day_start = woke_for_day or datetime.combine(today, time(NIGHT_END_HOUR), tz)
    naps = tuple(
        public(block)
        for block in others
        if local(block.start) >= day_start and local(block.start).date() == today
    )
    return SleepDay(
        last_woke=local(last_woke) if last_woke is not None else None,
        woke_for_day=woke_for_day,
        bedtime=local(nights[-1].start) if nights else None,
        last_night=public(last_night) if last_night is not None else None,
        naps=naps,
    )
