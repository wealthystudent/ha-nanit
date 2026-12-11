"""Sleep in the care log: which records count, what a read keeps, and what the sensors show.

Nanit's calendar returns three kinds of sleep record. ``auto_sleep`` is a
session the camera detected, ``semi_auto_sleep`` one the camera started and
a person ended, and ``sleep`` a nap a person logged by hand. The two camera
kinds carry a status, and only an ``eligible`` one is used, in any way: which
rows of a read count follows that mark alone, whatever the plan says. As
far as has been seen, Nanit marks an ``auto_sleep`` session eligible only
as far back as the account's Insights plan reaches, and none once the plan
has ended; the one ``semi_auto_sleep`` row seen was eligible well past
that. A camera row with no status, such as a ``semi_auto_sleep`` without
one, is left out on purpose, like one marked ``not_eligible``. A record is
used only when it has a start and an end after it, and an end that is not
in the future (an unfinished session is left for a later read).

Nanit returns a nap when it began inside the range asked for, and a camera
session when any part of it lies inside the range. A session that reaches
past an edge of the range can come back cut short: in a live test Nanit
cut it not at the edge itself but at a break point of its own inside the
session, at or before the range's start and at or after its end, and
kept the other end as it was. So a camera record near an edge of its
request has an untrusted start or end (``SLEEP_EDGE_MARGIN``), and a cut
copy can take back the start a kept copy was seen with
(``_with_kept_start``). Naps logged by hand are fixed rows, matched by
their uid.

The care log reader keeps the sleep records of each read for the next one
(``read_sleep``): a record stays until a read that should have returned it
doesn't, and for at most ``SLEEP_KEPT_FOR`` after it ended. The account's
plan matters in one place: while the reader is told the plan has no sleep
tracking, a kept camera record that ended before a read's range is not
carried. The read doesn't ask about it, so it can't tell whether Nanit
still marks it.

Pure and numbers only: no Home Assistant imports, and the printed form of
everything here shows counts and kinds, never a uid or a time.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum

from aionanit.models import CareLog

# A camera record whose start is closer than this to its request's start,
# or whose end is closer than this to a request end in the past, may have
# been cut by the request's range.
SLEEP_EDGE_MARGIN = timedelta(minutes=30)

# How long the reader keeps a sleep record after it ended.
SLEEP_KEPT_FOR = timedelta(days=7)

SLEEP_CAMERA = "auto_sleep"
SLEEP_CAMERA_STARTED = "semi_auto_sleep"
SLEEP_MANUAL = "sleep"
SLEEP_KINDS = frozenset({SLEEP_CAMERA, SLEEP_CAMERA_STARTED, SLEEP_MANUAL})

# The status of a camera session that may be used.
SLEEP_ELIGIBLE = "eligible"


class SleepSource(StrEnum):
    """Where a sleep record came from."""

    CAMERA = "camera"  # detected by the camera, start and end
    CAMERA_STARTED = "camera_started"  # started by the camera, ended by a person
    MANUAL = "manual"  # logged by hand


_SOURCES = {
    SLEEP_CAMERA: SleepSource.CAMERA,
    SLEEP_CAMERA_STARTED: SleepSource.CAMERA_STARTED,
    SLEEP_MANUAL: SleepSource.MANUAL,
}


def _trust(value: bool) -> str:
    return "trusted" if value else "untrusted"


@dataclass(frozen=True, slots=True, repr=False)
class SleepRecord:
    """One usable sleep record, with whether its start and end can be trusted.

    ``start`` and ``end`` are Unix seconds, ``end`` after ``start``. Only a
    camera record can have an untrusted start or end; a nap's are always
    trusted. ``uid`` is a nap's uid, and None for a camera session, which
    is never matched by uid.
    """

    source: SleepSource
    start: float
    end: float
    start_trusted: bool
    end_trusted: bool
    uid: str | None = None

    @property
    def from_camera(self) -> bool:
        """Return whether the camera detected this session (either camera kind)."""
        return self.source is not SleepSource.MANUAL

    @property
    def whole(self) -> bool:
        """Return whether both its start and its end can be trusted."""
        return self.start_trusted and self.end_trusted

    @property
    def length(self) -> float:
        """Return its span in seconds."""
        return self.end - self.start

    def __repr__(self) -> str:
        """Show the kind and trust only."""
        return (
            f"<sleep record: {self.source}, start {_trust(self.start_trusted)}, "
            f"end {_trust(self.end_trusted)}>"
        )


def _finite(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def _usable_span(log: CareLog, now: float) -> tuple[float, float] | None:
    """Return a row's start and end when it has an end after its start, not after now."""
    start = _finite(log.timestamp)
    end = _finite(log.end_timestamp)
    if start is None or end is None or end <= start or end > now:
        return None
    return start, end


def nap_record(log: CareLog, *, now: float) -> SleepRecord | None:
    """Return the record of a nap logged by hand, or None when it isn't one or can't be used.

    Its status, if it carries one, is ignored.
    """
    if log.log_type != SLEEP_MANUAL or (span := _usable_span(log, now)) is None:
        return None
    start, end = span
    return SleepRecord(SleepSource.MANUAL, start, end, True, True, log.uid)


def camera_record(
    log: CareLog, *, request_start: float, request_end: float, now: float
) -> SleepRecord | None:
    """Return the record of an eligible camera session, or None when it isn't one or can't be used.

    ``request_start`` and ``request_end`` are the bounds of the request that
    returned the row (Unix seconds); ``now`` is when it was read.
    """
    source = _SOURCES.get(log.log_type)
    # Only what Nanit marks eligible counts; a row with no status is left out on purpose.
    if source is None or source is SleepSource.MANUAL or log.status != SLEEP_ELIGIBLE:
        return None
    if (span := _usable_span(log, now)) is None:
        return None
    start, end = span
    margin = SLEEP_EDGE_MARGIN.total_seconds()
    start_trusted = start >= request_start + margin
    # Nothing can lie beyond a request end in the future, and this end is
    # not after now.
    end_trusted = request_end > now or end <= request_end - margin
    return SleepRecord(source, start, end, start_trusted, end_trusted)


def _nap_order(log: CareLog, now: float) -> tuple[float, float]:
    """Sort key between copies of one nap: by start, then by end, an unusable end lowest."""
    start = _finite(log.timestamp)
    span = _usable_span(log, now)
    return (start if start is not None else -math.inf, span[1] if span else -math.inf)


def canonical_naps(logs: Iterable[CareLog], *, now: float) -> dict[str, CareLog]:
    """Return one row per nap uid among the rows: the same one in any order.

    The copy that starts later wins, then the one that ends later, an
    unusable end (missing, not after the start, or after now) counting
    lowest. Copies equal on both are alike for everything here; the first
    is kept. Rows of other kinds are left out.
    """
    naps: dict[str, CareLog] = {}
    for log in logs:
        if log.log_type != SLEEP_MANUAL:
            continue
        current = naps.get(log.uid)
        if current is None or _nap_order(log, now) > _nap_order(current, now):
            naps[log.uid] = log
    return naps


@dataclass(frozen=True, slots=True, repr=False)
class SleepInterval:
    """Records' spans merged where they overlap or touch.

    The start is trusted when a record starting there has a trusted start,
    and the end likewise. ``records`` counts the records merged into it.
    """

    start: float
    end: float
    start_trusted: bool
    end_trusted: bool
    records: int

    @property
    def length(self) -> float:
        """Return its span in seconds."""
        return self.end - self.start

    def __repr__(self) -> str:
        """Show the count and trust only."""
        return (
            f"<sleep interval: {self.records} records, start {_trust(self.start_trusted)}, "
            f"end {_trust(self.end_trusted)}>"
        )


def merged_intervals(records: Iterable[SleepRecord]) -> tuple[SleepInterval, ...]:
    """Merge the records' spans where they overlap or touch, oldest first."""
    merged: list[SleepInterval] = []
    for record in sorted(records, key=lambda record: (record.start, record.end)):
        if merged and record.start <= merged[-1].end:
            current = merged[-1]
            start_trusted = current.start_trusted or (
                record.start == current.start and record.start_trusted
            )
            if record.end > current.end:
                end, end_trusted = record.end, record.end_trusted
            else:
                end = current.end
                end_trusted = current.end_trusted or (
                    record.end == current.end and record.end_trusted
                )
            merged[-1] = SleepInterval(
                current.start, end, start_trusted, end_trusted, current.records + 1
            )
        else:
            merged.append(
                SleepInterval(record.start, record.end, record.start_trusted, record.end_trusted, 1)
            )
    return tuple(merged)


@dataclass(frozen=True, slots=True, repr=False)
class SleepSummary:
    """What the sleep sensors show, as Unix seconds and seconds.

    ``last_sleep_start``, ``last_sleep_end`` and ``last_sleep_length``
    describe one sleep: the merged interval that ended most recently,
    whether a camera session, a nap logged by hand, or both joined. The
    start is None when it can't be trusted, the end likewise, and the
    length when either can't. ``sleep_today`` is the sleep inside the local
    day so far and ``sleep_sessions_today`` the merged intervals that
    started in it.
    """

    last_sleep_start: float | None = None
    last_sleep_end: float | None = None
    last_sleep_length: float | None = None
    sleep_today: float = 0.0
    sleep_sessions_today: int = 0

    def __repr__(self) -> str:
        """Show counts only."""
        return f"<sleep summary: {self.sleep_sessions_today} sessions today>"


NO_SLEEP = SleepSummary()


def day_bounds(day_start: datetime) -> tuple[float, float]:
    """Return the Unix seconds of an aware local midnight and the next one.

    Adding a day on the wall clock keeps a 23 or 25 hour day whole.
    """
    return day_start.timestamp(), (day_start + timedelta(days=1)).timestamp()


def summarize_sleep(
    records: Iterable[SleepRecord],
    *,
    day_start: float,
    day_end: float,
    now: float,
) -> SleepSummary:
    """Return what the sleep sensors show for a set of records.

    ``day_start`` and ``day_end`` bound the local day (Unix seconds). The
    start, the end and the length all come from the last merged interval,
    so the three describe the same sleep. An older sleep never stands in
    for a start or an end that can't be trusted.
    """
    intervals = merged_intervals(records)
    start: float | None = None
    end: float | None = None
    length: float | None = None
    if intervals:
        last = intervals[-1]
        start = last.start if last.start_trusted else None
        end = last.end if last.end_trusted else None
        length = last.length if last.start_trusted and last.end_trusted else None
    # A record with an untrusted start still counts from the start it has.
    today_end = min(day_end, now)
    today = sum(
        max(0.0, min(interval.end, today_end) - max(interval.start, day_start))
        for interval in intervals
    )
    sessions = sum(day_start <= interval.start < day_end for interval in intervals)
    return SleepSummary(
        last_sleep_start=start,
        last_sleep_end=end,
        last_sleep_length=length,
        sleep_today=today,
        sleep_sessions_today=sessions,
    )


@dataclass(frozen=True, slots=True, repr=False)
class SleepRead:
    """What one read gives: the records to keep for the next read, and the summary."""

    records: tuple[SleepRecord, ...]
    summary: SleepSummary

    def __repr__(self) -> str:
        """Show counts only."""
        return f"<sleep read: {len(self.records)} records>"


type _KeptStarts = dict[tuple[SleepSource, float], set[float]]


def _kept_starts(kept: Iterable[SleepRecord]) -> _KeptStarts:
    """Index the trusted starts of kept camera records by kind and end.

    Built once a read, so matching starts takes work in step with the rows,
    not with their square.
    """
    index: _KeptStarts = {}
    for old in kept:
        if old.from_camera and old.start_trusted:
            index.setdefault((old.source, old.end), set()).add(old.start)
    return index


def _with_kept_start(
    record: SleepRecord, kept_starts: _KeptStarts, request_start: float
) -> SleepRecord:
    """Return a camera record with an untrusted start, given the start a kept copy saw.

    Only from a kept record of the same kind with the same end and a
    trusted start, and only a start Nanit's cut can explain: the same start,
    or an earlier one when the new start is at or before the request's start.
    When no kept start fits, or more than one does, the record is returned
    as it is. Nothing else is taken from the kept record.
    """
    fits = [
        start
        for start in kept_starts.get((record.source, record.end), ())
        if start == record.start or start < record.start <= request_start
    ]
    if len(fits) != 1:
        return record
    return replace(record, start=fits[0], start_trusted=True)


def read_sleep(
    logs: Iterable[CareLog],
    *,
    request_start: float,
    request_end: float,
    now: float,
    kept: Iterable[SleepRecord],
    day_start: float,
    day_end: float,
    carry_camera: bool = True,
) -> SleepRead:
    """Return the sleep records one read gives, with those kept from earlier reads, and their summary.

    ``logs`` is the read's whole answer, every kind, and ``request_start``
    and ``request_end`` the bounds it asked for. ``kept`` holds the records
    of the read before.

    A record stays until a read that should have returned it doesn't:

    - A nap counts when it began inside the range, one copy per uid
      (``canonical_naps``). A kept nap that began before the range stays,
      unless its uid came back in this read (as any copy, usable or not).
    - A camera session counts when any part of it lies inside the range. A
      kept one that ended at or before the range's start stays; one that
      reaches into the range is replaced by the copy this read returned, cut
      short or not, which can take back the kept start
      (``_with_kept_start``).

    ``carry_camera`` is False while the baby's plan is known to have no
    sleep tracking. No kept camera session is then carried: those that ended
    at or before the range's start go too. What this read returned is used
    as ever, kept naps stay, and a cut session can still take back a kept
    start.

    Every record that ended more than ``SLEEP_KEPT_FOR`` ago is dropped, and
    so is one that ends after now. Records alike in every field, such as one
    camera session returned under two uids, are kept once.
    """
    logs = tuple(logs)
    kept = tuple(kept)
    naps = canonical_naps(
        (log for log in logs if request_start <= log.timestamp <= request_end), now=now
    )
    current = [record for log in naps.values() if (record := nap_record(log, now=now)) is not None]
    kept_starts = _kept_starts(kept)
    for log in logs:
        record = camera_record(log, request_start=request_start, request_end=request_end, now=now)
        if record is None or record.end <= request_start or record.start > request_end:
            continue
        if not record.start_trusted:
            record = _with_kept_start(record, kept_starts, request_start)
        current.append(record)
    carried = [
        record
        for record in kept
        if (record.from_camera and carry_camera and record.end <= request_start)
        or (not record.from_camera and record.start < request_start and record.uid not in naps)
    ]
    oldest = now - SLEEP_KEPT_FOR.total_seconds()
    records = tuple(
        dict.fromkeys(record for record in (*carried, *current) if oldest <= record.end <= now)
    )
    summary = summarize_sleep(records, day_start=day_start, day_end=day_end, now=now)
    return SleepRead(records, summary)
