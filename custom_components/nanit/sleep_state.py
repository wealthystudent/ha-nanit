"""A baby's sleep state and cries from the Nanit app's activity timeline.

Pure functions, kept free of Home Assistant's runtime so they are quick to
test: timeline entries in, the sleep log and the state it gives out.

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
- Cries go into a log of their own by the same rules (``is_cry``), which
  gives the last one and how many there were today.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

from homeassistant.util import dt as dt_util

from aionanit.models import ActivityEvent

from .care_log_sleep import day_bounds
from .const import SLEEP_LOG_HOURS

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


def is_cry(event: ActivityEvent) -> bool:
    """Return whether an event is a cry the camera heard."""
    return event.key == "CRY"


@dataclass(frozen=True)
class SleepStatus:
    """A baby's sleep state, the timeline event that started it, and the cries.

    ``event`` is None (and the state unknown) until a fetch has returned an
    event that starts a state. ``cries_today`` is None while cries aren't
    known (the plan has no sleep tracking), which is not the same as none.
    """

    event: ActivityEvent | None = None
    last_cry: datetime | None = None
    cries_today: int | None = None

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
    belongs: Callable[[ActivityEvent], object] = sleep_state_of,
) -> dict[str, ActivityEvent]:
    """Return the sleep log, by event uid, with a fetch's state changes added.

    ``belongs`` says which events the log is for; the cry log passes
    ``is_cry``.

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
        if belongs(event):
            kept[event.uid] = event
    newest = max(kept.values(), key=order_event, default=None)
    cutoff = now - SLEEP_LOG_HOURS * 3600
    return {
        uid: event for uid, event in kept.items() if event.timestamp >= cutoff or event is newest
    }


def sleep_status(log: Iterable[ActivityEvent]) -> SleepStatus:
    """Return the sleep status the newest logged event gives."""
    return SleepStatus(event=max(log, key=order_event, default=None))


def cry_summary(log: Collection[ActivityEvent], day_start: datetime) -> tuple[datetime | None, int]:
    """Return when the newest logged cry was, and how many the local day has.

    Only the day itself: a fetch runs a little past now, so just before
    midnight it can hold a cry that belongs to tomorrow.
    """
    first, end = day_bounds(day_start)
    newest = max((event.timestamp for event in log), default=None)
    return (
        dt_util.utc_from_timestamp(newest) if newest is not None else None,
        sum(first <= event.timestamp < end for event in log),
    )
