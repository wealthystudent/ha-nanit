"""Camera sleep saved in Home Assistant, for when Nanit stops marking it eligible.

Nanit marks a camera sleep session eligible only as far back as the
account's Insights plan reaches, and the integration uses no other
(``care_log_sleep``). With "Keep camera sleep in Home Assistant" on, each
session the care log reader sees is saved while it still has that mark, and
the care log calendar goes on showing it afterwards. The sensors don't use
it.

Only each session's kind, start and end are saved, under the baby's one-way
code: no Nanit id, note or name. One private file per sign-in in Home
Assistant's ``.storage`` folder holds them. They can't be fetched again, so
one goes only when Nanit's answers show that it changed or is gone
(``saved_after_poll``).
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store

from aionanit.models import CareLog

from .baby_code import baby_code
from .care_log_sleep import (
    SLEEP_CAMERA,
    SLEEP_CAMERA_STARTED,
    SLEEP_EDGE_MARGIN,
    SleepRecord,
    SleepSource,
)
from .const import DOMAIN

_STORE_VERSION = 1

# How long after a change the file is written, in seconds.
SAVED_SLEEP_WRITE_DELAY = 30

# A longer session isn't saved: the calendar shows none.
SAVED_SLEEP_MAX_LENGTH = timedelta(hours=24)

_CAMERA_KINDS = {
    SLEEP_CAMERA: SleepSource.CAMERA,
    SLEEP_CAMERA_STARTED: SleepSource.CAMERA_STARTED,
}


@dataclass(frozen=True, slots=True)
class SavedSleeps:
    """One baby's saved camera sessions, oldest first, and which of them the last answer lacked."""

    sleeps: tuple[SleepRecord, ...] = ()
    missed: frozenset[SleepRecord] = frozenset()


def saved_after_poll(
    saved: SavedSleeps,
    *,
    logs: Iterable[CareLog],
    records: Iterable[SleepRecord],
    request_start: float,
    now: float,
    dropped: int,
) -> SavedSleeps:
    """Return what is saved after one of the reader's polls.

    ``logs`` is the poll's whole answer, ``records`` the sleep read from it
    (``care_log_sleep.read_sleep``), ``request_start`` the start of the range
    it asked for, and ``dropped`` how many rows of the answer couldn't be read.

    The poll could see a saved session whole when that began at least
    ``SLEEP_EDGE_MARGIN`` after ``request_start`` and ended before ``now``.
    Two rules, and nothing else, change what is saved. A session the answer
    still holds as it was saved, eligible or not, stays under both.

    - Each eligible session the answer holds whole, of at most
      ``SAVED_SLEEP_MAX_LENGTH``, is added in place of the saved ones it
      overlaps. If one of those reaches outside it and this
      poll could not see that one whole, the new one may be only a part of
      it, so nothing changes.
    - A saved session is removed when two polls in a row could see it whole
      and neither answer holds a camera session overlapping it, eligible or
      not. An answer with a row that couldn't be read shows nothing missing.
    """
    margin = SLEEP_EDGE_MARGIN.total_seconds()
    longest = SAVED_SLEEP_MAX_LENGTH.total_seconds()

    def seen_whole(sleep: SleepRecord) -> bool:
        return sleep.start >= request_start + margin and sleep.end <= now

    # The answer's camera sessions, whatever their mark. One without an end
    # may still be going on.
    answered = {
        (source, log.timestamp, end if (end := log.end_timestamp) is not None else math.inf)
        for log in logs
        if (source := _CAMERA_KINDS.get(log.log_type)) is not None
    }
    # A session in this answer ended after ``request_start``, so none that is
    # added begins before ``request_start - longest``: what ended by then
    # can't change.
    recent = {sleep for sleep in saved.sleeps if sleep.end > request_start - longest}
    changeable = [
        sleep for sleep in recent if (sleep.source, sleep.start, sleep.end) not in answered
    ]
    added: set[SleepRecord] = set()
    removed: set[SleepRecord] = set()
    for new in records:
        if not (new.from_camera and new.whole and new.length <= longest):
            continue
        if new.end <= request_start:
            continue  # Kept from an earlier poll, not in this answer.
        overlapped = [old for old in changeable if old.start < new.end and new.start < old.end]
        if all(
            seen_whole(old) or (new.start <= old.start and old.end <= new.end) for old in overlapped
        ):
            added.add(new)
            removed.update(overlapped)
    missed = frozenset(
        sleep
        for sleep in changeable
        if not dropped
        and seen_whole(sleep)
        and not any(start < sleep.end and sleep.start < end for _, start, end in answered)
    )
    removed |= missed & saved.missed
    if (recent - removed) | added == recent:
        return SavedSleeps(saved.sleeps, missed)
    sleeps = (set(saved.sleeps) - removed) | added
    return SavedSleeps(
        tuple(sorted(sleeps, key=lambda sleep: (sleep.start, sleep.end, sleep.source))),
        missed - removed,
    )


def _store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(
        hass,
        _STORE_VERSION,
        f"{DOMAIN}.saved_sleep_{entry_id}",
        private=True,
        atomic_writes=True,
    )


def _from_stored(row: dict[str, Any]) -> SleepRecord:
    """Return one saved session read from the file; raises when it isn't one this code wrote."""
    sleep = SleepRecord(
        SleepSource(row["kind"]), float(row["start"]), float(row["end"]), True, True
    )
    if not sleep.from_camera or not 0 < sleep.length <= SAVED_SLEEP_MAX_LENGTH.total_seconds():
        raise ValueError("not a saved camera sleep")
    return sleep


class SavedSleepFile:
    """The camera sessions saved for one sign-in's babies, in memory and in their file."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialize with nothing saved; ``async_load`` reads the file."""
        self._store = _store(hass, entry_id)
        self._babies: dict[str, SavedSleeps] = {}
        self._changed = False
        self._closed = False

    @property
    def key(self) -> str:
        """Return the file's name in ``.storage``."""
        return self._store.key

    async def async_load(self) -> None:
        """Read the file, if there is one.

        Raises whatever is wrong with a file that can't be read or that this
        code didn't write; the file is then left alone. One that isn't JSON
        is set aside by Home Assistant, which reports it as a repair, and
        saving starts again with nothing.
        """
        if (stored := await self._store.async_load()) is None:
            return
        self._babies = {
            code: SavedSleeps(tuple(_from_stored(row) for row in rows))
            for code, rows in stored["babies"].items()
        }

    def sleeps(self, baby_uid: str) -> tuple[SleepRecord, ...]:
        """Return a baby's saved camera sessions, oldest first."""
        return self._babies.get(baby_code(baby_uid), SavedSleeps()).sleeps

    @callback
    def async_poll(
        self,
        baby_uid: str,
        *,
        logs: Iterable[CareLog],
        records: Iterable[SleepRecord],
        request_start: float,
        now: float,
        dropped: int,
    ) -> None:
        """Update what is saved from one of the reader's polls (``saved_after_poll``)."""
        if self._closed:
            return
        code = baby_code(baby_uid)
        before = self._babies.get(code, SavedSleeps())
        after = saved_after_poll(
            before,
            logs=logs,
            records=records,
            request_start=request_start,
            now=now,
            dropped=dropped,
        )
        self._babies[code] = after
        if after.sleeps != before.sleeps:
            self._changed = True
            self._store.async_delay_save(self._as_stored, SAVED_SLEEP_WRITE_DELAY)

    def _as_stored(self) -> dict[str, Any]:
        return {
            "babies": {
                code: [
                    {"kind": sleep.source.value, "start": sleep.start, "end": sleep.end}
                    for sleep in saved.sleeps
                ]
                for code, saved in self._babies.items()
            }
        }

    async def async_close(self) -> None:
        """Write the file if anything changed since it was read, then save nothing more.

        For an unload or a failed setup. When Home Assistant stops, the
        store writes it by itself.
        """
        self._closed = True
        if self._changed:
            await self._store.async_save(self._as_stored())


async def async_remove_saved_sleep(hass: HomeAssistant, entry_id: str) -> None:
    """Delete a removed sign-in's file, if it has one."""
    await _store(hass, entry_id).async_remove()
