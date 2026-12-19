"""Sleep in the care log: classification, trust, merging, what a read keeps, the summary."""

from __future__ import annotations

import itertools
import time
from datetime import UTC, datetime
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from aionanit.models import CareLog
from custom_components.nanit.care_log_sleep import (
    NO_SLEEP,
    SLEEP_EDGE_MARGIN,
    SLEEP_KEPT_FOR,
    SleepRecord,
    SleepSource,
    SleepSummary,
    camera_record,
    canonical_naps,
    day_bounds,
    merged_intervals,
    nap_record,
    read_sleep,
    summarize_sleep,
)

HOUR = 3600.0
DAY = 24 * HOUR
MARGIN = SLEEP_EDGE_MARGIN.total_seconds()

# A request covering a day, read an hour after it ended (its end is in the
# past), and one reaching an hour past now (its end is in the future).
REQUEST_START = datetime(2026, 11, 19, 0, 0, tzinfo=UTC).timestamp()
REQUEST_END = REQUEST_START + DAY
AFTER = REQUEST_END + HOUR
LIVE_NOW = REQUEST_END - 600


def _log(
    kind: str,
    start: float,
    end: float | None,
    *,
    status: str | None = "eligible",
    uid: str = "zquidmarker4411",
    **fields: Any,
) -> CareLog:
    return CareLog(
        uid=uid,
        log_type=kind,
        timestamp=start,
        baby_uid="baby_1",
        end_timestamp=end,
        status=status,
        **fields,
    )


def _record(log: CareLog, *, now: float = AFTER, end: float = REQUEST_END) -> SleepRecord | None:
    if log.log_type == "sleep":
        return nap_record(log, now=now)
    return camera_record(log, request_start=REQUEST_START, request_end=end, now=now)


def _records(*logs: CareLog, now: float = AFTER) -> tuple[SleepRecord, ...]:
    found = (_record(log, now=now) for log in logs)
    return tuple(record for record in found if record is not None)


def _mid(hours: float) -> float:
    """A time this many hours into the request."""
    return REQUEST_START + hours * HOUR


def _summary(records: tuple[SleepRecord, ...], now: float = AFTER) -> SleepSummary:
    return summarize_sleep(records, day_start=REQUEST_START, day_end=REQUEST_END, now=now)


# ---------------------------------------------------------------------------
# Which rows count
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "status", "source"),
    [
        ("auto_sleep", "eligible", SleepSource.CAMERA),
        ("semi_auto_sleep", "eligible", SleepSource.CAMERA_STARTED),
        ("sleep", None, SleepSource.MANUAL),
    ],
    ids=["camera", "camera_started", "manual"],
)
def test_each_usable_kind(kind: str, status: str | None, source: SleepSource) -> None:
    """Each kind gives a start, an end and a length, a session a person ended too."""
    log = _log(kind, _mid(2), _mid(4), status=status)

    record = _record(log)

    assert record is not None
    assert record.source is source
    assert (record.start, record.end, record.length) == (_mid(2), _mid(4), 2 * HOUR)
    assert record.whole
    # Only a nap is matched by its uid.
    assert record.uid == (log.uid if source is SleepSource.MANUAL else None)
    summary = _summary((record,))
    assert summary.last_sleep_start == _mid(2)
    assert summary.last_sleep_end == _mid(4)
    assert summary.sleep_today == 2 * HOUR
    assert summary.sleep_sessions_today == 1
    assert summary.last_sleep_length == 2 * HOUR


@pytest.mark.parametrize("kind", ["auto_sleep", "semi_auto_sleep"])
@pytest.mark.parametrize("status", ["not_eligible", None, "pending", "eligible_maybe"])
def test_a_camera_row_that_is_not_eligible_is_never_used(kind: str, status: str | None) -> None:
    log = _log(kind, _mid(2), _mid(4), status=status)

    assert _record(log) is None
    read = read_sleep(
        [log],
        request_start=REQUEST_START,
        request_end=REQUEST_END,
        now=AFTER,
        kept=(),
        day_start=REQUEST_START,
        day_end=REQUEST_END,
    )
    assert read.records == ()
    assert read.summary == NO_SLEEP


def test_a_nap_is_used_whatever_status_it_carries() -> None:
    assert _record(_log("sleep", _mid(2), _mid(3), status="not_eligible")) is not None


@pytest.mark.parametrize("kind", ["auto_sleep", "semi_auto_sleep", "sleep"])
@pytest.mark.parametrize(
    "end",
    [None, _mid(2), _mid(1), float("nan"), float("inf")],
    ids=["missing", "same_as_start", "reversed", "nan", "inf"],
)
def test_a_row_without_an_end_after_its_start_is_not_used(kind: str, end: float | None) -> None:
    assert _record(_log(kind, _mid(2), end)) is None


@pytest.mark.parametrize("kind", ["auto_sleep", "semi_auto_sleep", "sleep"])
def test_a_row_ending_in_the_future_is_unfinished_and_not_used(kind: str) -> None:
    now = _mid(3)
    assert _record(_log(kind, _mid(2), now + 1), now=now) is None
    assert _record(_log(kind, _mid(2), now), now=now) is not None


def test_other_kinds_are_not_sleep() -> None:
    for kind in ("diaper_change", "nursing", "pumping"):
        log = _log(kind, _mid(2), _mid(3))
        assert nap_record(log, now=AFTER) is None
        assert (
            camera_record(log, request_start=REQUEST_START, request_end=REQUEST_END, now=AFTER)
            is None
        )
    # Each function takes its own kinds only.
    assert nap_record(_log("auto_sleep", _mid(2), _mid(3)), now=AFTER) is None
    assert (
        camera_record(
            _log("sleep", _mid(2), _mid(3)),
            request_start=REQUEST_START,
            request_end=REQUEST_END,
            now=AFTER,
        )
        is None
    )


# ---------------------------------------------------------------------------
# Trust at the request's edges
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["auto_sleep", "semi_auto_sleep"])
def test_a_camera_start_near_the_request_start_is_untrusted(kind: str) -> None:
    at_margin = _record(_log(kind, REQUEST_START + MARGIN, _mid(5)))
    inside = _record(_log(kind, REQUEST_START + MARGIN - 1, _mid(5)))
    # Nanit can return a session starting before the request's start.
    before = _record(_log(kind, REQUEST_START - 600, _mid(5)))

    assert at_margin is not None and at_margin.start_trusted
    assert inside is not None and not inside.start_trusted and inside.end_trusted
    assert before is not None and not before.start_trusted


@pytest.mark.parametrize("kind", ["auto_sleep", "semi_auto_sleep"])
def test_a_camera_end_near_a_past_request_end_is_untrusted(kind: str) -> None:
    at_margin = _record(_log(kind, _mid(20), REQUEST_END - MARGIN))
    inside = _record(_log(kind, _mid(20), REQUEST_END - MARGIN + 1))

    assert at_margin is not None and at_margin.end_trusted
    assert inside is not None and not inside.end_trusted and inside.start_trusted
    assert not inside.whole


@pytest.mark.parametrize("kind", ["auto_sleep", "semi_auto_sleep"])
def test_a_request_ending_in_the_future_trusts_every_finished_end(kind: str) -> None:
    """Nothing can lie beyond it: a session that ended just now is whole."""
    record = _record(_log(kind, _mid(20), LIVE_NOW), now=LIVE_NOW)

    assert record is not None
    assert LIVE_NOW > REQUEST_END - MARGIN
    assert record.end_trusted


def test_a_nap_near_either_edge_is_trusted() -> None:
    record = _record(_log("sleep", REQUEST_START, REQUEST_END))

    assert record is not None
    assert record.whole


# ---------------------------------------------------------------------------
# One copy of each nap
# ---------------------------------------------------------------------------


def test_one_copy_of_each_nap_the_same_whatever_the_order() -> None:
    early = _log("sleep", _mid(2), _mid(3), uid="n1")
    later_start = _log("sleep", _mid(2.5), _mid(3), uid="n1")
    later_end = _log("sleep", _mid(2.5), _mid(3.5), uid="n1")
    no_end = _log("sleep", _mid(2.5), None, uid="n1")
    future_end = _log("sleep", _mid(2.5), AFTER + HOUR, uid="n1")
    other = _log("sleep", _mid(1), _mid(1.5), uid="n2")
    bottle = _log("bottle_feed", _mid(9), None, uid="n1")

    for order in itertools.permutations([early, later_start, later_end, no_end, future_end]):
        naps = canonical_naps([*order, other, bottle], now=AFTER)
        assert naps == {"n1": later_end, "n2": other}


def test_a_nap_whose_only_copy_with_the_latest_start_is_unusable_is_that_copy() -> None:
    """The latest start wins first: an edit that left no usable end is not undone."""
    usable = _log("sleep", _mid(2), _mid(3), uid="n1")
    edited = _log("sleep", _mid(2.5), None, uid="n1")

    for order in ([usable, edited], [edited, usable]):
        assert canonical_naps(order, now=AFTER) == {"n1": edited}


# ---------------------------------------------------------------------------
# Merging
# ---------------------------------------------------------------------------


def test_overlapping_and_touching_records_merge_and_a_gap_does_not() -> None:
    records = _records(
        _log("auto_sleep", _mid(1), _mid(3)),
        _log("sleep", _mid(2), _mid(4)),  # overlaps
        _log("semi_auto_sleep", _mid(4), _mid(5)),  # touches
        _log("auto_sleep", _mid(6), _mid(7)),  # after a gap
        _log("auto_sleep", _mid(6.25), _mid(6.5)),  # inside the one before
    )

    intervals = merged_intervals(records)

    assert [(i.start, i.end, i.records) for i in intervals] == [
        (_mid(1), _mid(5), 3),
        (_mid(6), _mid(7), 2),
    ]
    assert all(i.start_trusted and i.end_trusted for i in intervals)
    assert intervals[0].length == 4 * HOUR
    assert merged_intervals([]) == ()


def test_a_merged_start_is_trusted_when_any_record_starting_there_is() -> None:
    cut = _log("auto_sleep", REQUEST_START + 60, _mid(3))
    nap = _log("sleep", REQUEST_START + 60, _mid(2))

    (alone,) = merged_intervals(_records(cut))
    (together,) = merged_intervals(_records(cut, nap))
    (later_nap,) = merged_intervals(_records(cut, _log("sleep", _mid(1), _mid(2))))

    assert not alone.start_trusted
    assert together.start_trusted
    assert not later_nap.start_trusted


def test_a_merged_end_takes_the_trust_of_the_record_ending_last() -> None:
    cut = _log("auto_sleep", _mid(22), REQUEST_END - 60)
    nap = _log("sleep", _mid(21), _mid(23))

    (interval,) = merged_intervals(_records(nap, cut))
    (same_end,) = merged_intervals(_records(cut, _log("sleep", _mid(22.5), REQUEST_END - 60)))

    assert interval.start_trusted
    assert not interval.end_trusted
    assert same_end.end_trusted


# ---------------------------------------------------------------------------
# The summary
# ---------------------------------------------------------------------------


def test_a_camera_session_inside_a_longer_nap_gives_the_naps_times() -> None:
    """Overlapping sleeps count as one, for the start and the end too."""
    records = _records(
        _log("sleep", _mid(1), _mid(6)),
        _log("auto_sleep", _mid(2), _mid(4)),
    )

    summary = _summary(records)

    assert summary.last_sleep_start == _mid(1)
    assert summary.last_sleep_end == _mid(6)
    assert summary.last_sleep_length == 5 * HOUR
    assert summary.sleep_today == 5 * HOUR
    assert summary.sleep_sessions_today == 1


def test_start_end_and_length_come_from_the_same_newest_sleep() -> None:
    records = _records(
        _log("auto_sleep", _mid(1), _mid(2)),
        _log("auto_sleep", _mid(3), _mid(5)),
        _log("semi_auto_sleep", _mid(6), _mid(6.5)),
    )

    summary = _summary(records)

    # The session a person ended is the newest: its end counts like any other.
    assert summary.last_sleep_start == _mid(6)
    assert summary.last_sleep_end == _mid(6.5)
    assert summary.last_sleep_length == 0.5 * HOUR
    assert summary.sleep_today == 3.5 * HOUR
    assert summary.sleep_sessions_today == 3


def test_a_nap_after_a_camera_session_moves_all_three_to_the_nap() -> None:
    session = _log("auto_sleep", _mid(1), _mid(4))
    nap = _log("sleep", _mid(7), _mid(8))

    before = _summary(_records(session))
    after = _summary(_records(session, nap))

    assert (before.last_sleep_start, before.last_sleep_end) == (_mid(1), _mid(4))
    assert before.last_sleep_length == 3 * HOUR
    assert (after.last_sleep_start, after.last_sleep_end) == (_mid(7), _mid(8))
    assert after.last_sleep_length == HOUR


def test_an_untrusted_end_gives_no_end_and_no_length_but_still_a_start() -> None:
    records = _records(
        _log("auto_sleep", _mid(1), _mid(2)),
        _log("auto_sleep", _mid(22), REQUEST_END - 60),
    )

    summary = _summary(records)

    # The newest sleep's end may be where Nanit cut it: the older sleep's end
    # doesn't stand in for it.
    assert summary.last_sleep_start == _mid(22)
    assert summary.last_sleep_end is None
    assert summary.last_sleep_length is None


def test_the_most_recent_interval_with_an_untrusted_start_has_no_length() -> None:
    """It still counts toward today from the start it was returned with."""
    day_start = REQUEST_START + HOUR
    records = _records(_log("auto_sleep", REQUEST_START + 60, _mid(3)), now=LIVE_NOW)

    summary = summarize_sleep(records, day_start=day_start, day_end=day_start + DAY, now=LIVE_NOW)

    assert summary.last_sleep_length is None
    assert summary.last_sleep_start is None
    assert summary.last_sleep_end == _mid(3)
    assert summary.sleep_today == 2 * HOUR
    assert summary.sleep_sessions_today == 0


def test_an_earlier_interval_with_an_untrusted_start_leaves_the_latest_length() -> None:
    records = _records(
        _log("auto_sleep", REQUEST_START + 60, _mid(3)),
        _log("auto_sleep", _mid(10), _mid(11.5)),
    )

    summary = _summary(records)

    assert summary.last_sleep_length == 1.5 * HOUR
    assert summary.last_sleep_start == _mid(10)


def test_today_stops_at_now_and_at_the_day_end() -> None:
    records = _records(_log("sleep", _mid(20), _mid(23)))

    earlier = summarize_sleep(records, day_start=_mid(0), day_end=_mid(24), now=_mid(21))
    shorter_day = summarize_sleep(records, day_start=_mid(0), day_end=_mid(22), now=AFTER)

    assert earlier.sleep_today == HOUR
    assert shorter_day.sleep_today == 2 * HOUR


def _local(zone: ZoneInfo, text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=zone)


def _day(zone: ZoneInfo, day: str) -> tuple[float, float]:
    return day_bounds(_local(zone, f"{day}T00:00:00"))


def _night(start: datetime, end: datetime) -> tuple[SleepRecord, ...]:
    record = camera_record(
        _log("auto_sleep", start.timestamp(), end.timestamp()),
        request_start=start.timestamp() - 12 * HOUR,
        request_end=end.timestamp() + 12 * HOUR,
        now=end.timestamp() + 13 * HOUR,
    )
    assert record is not None
    return (record,)


def test_a_night_across_local_midnight_counts_its_part_on_each_day() -> None:
    zone = ZoneInfo("US/Pacific")
    records = _night(_local(zone, "2026-11-19T19:30:00"), _local(zone, "2026-11-20T06:15:00"))
    now = _local(zone, "2026-11-21T12:00:00").timestamp()

    evening_start, evening_end = _day(zone, "2026-11-19")
    morning_start, morning_end = _day(zone, "2026-11-20")

    evening = summarize_sleep(records, day_start=evening_start, day_end=evening_end, now=now)
    morning = summarize_sleep(records, day_start=morning_start, day_end=morning_end, now=now)

    assert evening.sleep_today == 4.5 * HOUR
    assert evening.sleep_sessions_today == 1
    assert morning.sleep_today == 6.25 * HOUR
    assert morning.sleep_sessions_today == 0
    assert morning.last_sleep_length == 10.75 * HOUR


@pytest.mark.parametrize(
    ("day", "night_start", "night_end", "day_hours", "expected_hours"),
    [
        # 8 March: clocks go forward at 02:00, so 00:00 to 06:00 is 5 hours.
        ("2026-03-08", "2026-03-07T22:00:00", "2026-03-08T06:00:00", 23, 5),
        # 1 November: clocks go back at 02:00, so 00:00 to 06:00 is 7 hours.
        ("2026-11-01", "2026-10-31T22:00:00", "2026-11-01T06:00:00", 25, 7),
    ],
    ids=["clocks_forward", "clocks_back"],
)
def test_a_day_the_clocks_change(
    day: str, night_start: str, night_end: str, day_hours: int, expected_hours: int
) -> None:
    zone = ZoneInfo("US/Pacific")
    day_start, day_end = _day(zone, day)
    records = _night(_local(zone, night_start), _local(zone, night_end))

    summary = summarize_sleep(records, day_start=day_start, day_end=day_end, now=day_end + HOUR)

    assert day_end - day_start == day_hours * HOUR
    assert summary.sleep_today == expected_hours * HOUR
    assert summary.last_sleep_length == (expected_hours + 2) * HOUR


def test_a_time_zone_offset_by_30_minutes() -> None:
    """Asia/Kolkata (UTC+05:30): midnight falls at half past a UTC hour."""
    zone = ZoneInfo("Asia/Kolkata")
    day_start, day_end = _day(zone, "2026-11-20")
    assert datetime.fromtimestamp(day_start, UTC).minute == 30
    records = _night(_local(zone, "2026-11-19T23:00:00"), _local(zone, "2026-11-20T01:00:00"))

    today = summarize_sleep(records, day_start=day_start, day_end=day_end, now=day_end)
    yesterday_start, yesterday_end = _day(zone, "2026-11-19")
    yesterday = summarize_sleep(
        records, day_start=yesterday_start, day_end=yesterday_end, now=day_end
    )

    assert today.sleep_today == HOUR
    assert today.sleep_sessions_today == 0
    assert yesterday.sleep_today == HOUR
    assert yesterday.sleep_sessions_today == 1


def test_no_records_give_an_empty_summary() -> None:
    summary = _summary(())

    assert summary == SleepSummary() == NO_SLEEP
    assert summary.last_sleep_length is None
    assert summary.sleep_today == 0


# ---------------------------------------------------------------------------
# What a read keeps: one read after another, as the care log reader makes them
# ---------------------------------------------------------------------------

# The reader asks from 24 hours ago (7 days on the first read after a start)
# to an hour from now. Times below are hours before NOW, the second read.
NOW = datetime(2026, 11, 20, 20, 0, tzinfo=UTC).timestamp()  # 12:00 in US/Pacific
FIRST = NOW - 300  # the read before, five minutes earlier
MIDNIGHT = datetime(2026, 11, 20, 8, 0, tzinfo=UTC).timestamp()


def _ago(hours: float) -> float:
    return NOW - hours * HOUR


def _reads(
    *answers: tuple[list[CareLog], float, float, float],
    carry_camera: bool = True,
) -> list[Any]:
    """Make reads one after another: (answer, request start, request end, now) each.

    ``carry_camera`` goes to every read: False for reads made while the plan
    has no sleep tracking. The first read has nothing kept, so it reads the
    same either way.
    """
    kept: tuple[SleepRecord, ...] = ()
    made = []
    for logs, start, end, now in answers:
        read = read_sleep(
            logs,
            request_start=start,
            request_end=end,
            now=now,
            kept=kept,
            day_start=MIDNIGHT,
            day_end=MIDNIGHT + DAY,
            carry_camera=carry_camera,
        )
        made.append(read)
        kept = read.records
    return made


def _seed(logs: list[CareLog], now: float = FIRST) -> tuple[list[CareLog], float, float, float]:
    """The first read after a start: 7 days back."""
    return logs, now - 7 * DAY, now + HOUR, now


def _later(logs: list[CareLog], now: float = NOW) -> tuple[list[CareLog], float, float, float]:
    """A later read: 24 hours back."""
    return logs, now - DAY, now + HOUR, now


def test_a_nap_begun_before_the_range_keeps_the_last_sleep_length() -> None:
    """Nanit finds a nap by its start: one begun before the range is still the last sleep."""
    nap = _log("sleep", _ago(25), _ago(23), uid="n1")

    first, second = _reads(_seed([nap]), _later([]))

    assert first.summary.last_sleep_length == 2 * HOUR
    assert second.summary.last_sleep_length == 2 * HOUR
    assert (second.summary.last_sleep_start, second.summary.last_sleep_end) == (_ago(25), _ago(23))
    assert len(second.records) == 1


def test_a_night_logged_by_hand_keeps_its_part_since_midnight_in_the_evening() -> None:
    """Begun at 21:00 yesterday, ended at 06:30: still 6.5 hours today at 21:01."""
    evening = MIDNIGHT + 21 * HOUR + 60
    night = _log("sleep", MIDNIGHT - 3 * HOUR, MIDNIGHT + 6.5 * HOUR, uid="n1")

    first, second = _reads(_seed([night], now=evening - 300), _later([], now=evening))

    assert first.summary.sleep_today == 6.5 * HOUR
    assert second.summary.sleep_today == 6.5 * HOUR
    assert second.summary.sleep_sessions_today == 0


def test_deleting_one_of_two_overlapping_records_changes_the_length() -> None:
    nap = _log("sleep", _ago(5), _ago(2), uid="n1")
    session = _log("auto_sleep", _ago(4), _ago(3), uid="c1")

    first, second = _reads(_seed([nap, session]), _later([session]))

    assert first.summary.last_sleep_length == 3 * HOUR
    assert second.summary.last_sleep_length == HOUR
    assert second.summary.sleep_today == HOUR


def test_an_older_sleep_in_the_new_answer_does_not_replace_a_newer_nap_kept() -> None:
    """A nap begun before the range, ended after a session inside it, stays the last sleep."""
    nap = _log("sleep", _ago(25), _ago(1), uid="n1")
    session = _log("auto_sleep", _ago(10), _ago(9), uid="c1")

    _first, second = _reads(_seed([nap, session]), _later([session]))

    assert second.summary.last_sleep_length == 24 * HOUR
    assert second.summary.last_sleep_start == _ago(25)
    assert second.summary.last_sleep_end == _ago(1)


def test_a_kept_nap_whose_uid_comes_back_is_replaced_by_the_new_copy() -> None:
    nap = _log("sleep", _ago(25), _ago(23), uid="n1")
    moved = _log("sleep", _ago(3), _ago(2.5), uid="n1")
    unusable = _log("sleep", _ago(3), None, uid="n1")

    _first, edited = _reads(_seed([nap]), _later([moved]))
    _first, broken = _reads(_seed([nap]), _later([unusable]))

    assert [(r.start, r.end) for r in edited.records] == [(_ago(3), _ago(2.5))]
    assert edited.summary.last_sleep_length == 0.5 * HOUR
    # A copy that came back unusable still replaces the kept one.
    assert broken.records == ()
    assert broken.summary == NO_SLEEP


def test_a_nap_inside_the_range_that_no_longer_comes_back_was_deleted() -> None:
    nap = _log("sleep", _ago(5), _ago(4), uid="n1")

    _first, second = _reads(_seed([nap]), _later([]))

    assert second.records == ()
    assert second.summary.last_sleep_length is None


def test_two_copies_of_one_nap_in_one_answer_count_once_the_same_way_in_any_order() -> None:
    early = _log("sleep", _ago(5), _ago(4), uid="n1")
    late = _log("sleep", _ago(4.5), _ago(3), uid="n1")

    for order in ([early, late], [late, early]):
        (read,) = _reads(_seed(order))
        assert [(r.start, r.end) for r in read.records] == [(_ago(4.5), _ago(3))]
        assert read.summary.sleep_sessions_today == 1


def test_a_nap_dated_outside_the_range_is_left_out() -> None:
    """Nanit finds naps by their start, so one begun outside isn't what was asked for."""
    before = _log("sleep", REQUEST_START - 2 * HOUR, REQUEST_START - HOUR, uid="n1")
    at_start = _log("sleep", REQUEST_START, _mid(1), uid="n2")
    at_end = _log("sleep", REQUEST_END, REQUEST_END + 60, uid="n3")
    after = _log("sleep", REQUEST_END + 60, REQUEST_END + 120, uid="n4")

    read = read_sleep(
        [before, at_start, at_end, after],
        request_start=REQUEST_START,
        request_end=REQUEST_END,
        now=AFTER,
        kept=(),
        day_start=REQUEST_START,
        day_end=REQUEST_END,
    )

    # Both bounds are inside the range.
    assert sorted(r.uid or "" for r in read.records) == ["n2", "n3"]


def test_a_camera_row_that_does_not_reach_into_the_range_is_left_out() -> None:
    """Nor one that only touches its start, or begins after its end."""
    before = _log("auto_sleep", REQUEST_START - 3 * HOUR, REQUEST_START - HOUR, uid="c1")
    touching = _log("auto_sleep", REQUEST_START - 2 * HOUR, REQUEST_START, uid="c2")
    inside = _log("auto_sleep", REQUEST_START - HOUR, _mid(2), uid="c3")
    at_end = _log("auto_sleep", REQUEST_END, REQUEST_END + 60, uid="c4")
    after = _log("auto_sleep", REQUEST_END + 60, REQUEST_END + 120, uid="c5")

    read = read_sleep(
        [before, touching, inside, at_end, after],
        request_start=REQUEST_START,
        request_end=REQUEST_END,
        now=AFTER,
        kept=(),
        day_start=REQUEST_START,
        day_end=REQUEST_END,
    )

    assert [(r.start, r.end) for r in read.records] == [
        (REQUEST_START - HOUR, _mid(2)),
        (REQUEST_END, REQUEST_END + 60),
    ]


@pytest.mark.parametrize(
    "cut_start",
    [_ago(30), _ago(24) - 437, _ago(24)],
    ids=["its_own_start", "a_break_before_the_reads_start", "the_reads_start"],
)
def test_a_session_a_later_read_cuts_keeps_the_start_it_was_seen_with(cut_start: float) -> None:
    """Seen whole by the first read, then cut by the shorter ones.

    Nanit cuts a camera session where one of its own pieces begins, at or
    before the start of what it was asked for, and keeps its end. The cut
    copy takes back the start the kept copy was seen with, and the session
    keeps it once it has left the reads.
    """
    whole = _log("auto_sleep", _ago(30), _ago(20), uid="c1")
    cut = _log("auto_sleep", cut_start, _ago(20), uid="c2")

    first, second, third = _reads(_seed([whole]), _later([cut]), _later([], now=NOW + 5 * HOUR))

    assert first.summary.last_sleep_start == _ago(30)
    for read in (second, third):
        assert [(r.start, r.start_trusted) for r in read.records] == [(_ago(30), True)]
        assert read.summary.last_sleep_length == 10 * HOUR
        assert read.summary.last_sleep_start == _ago(30)


def test_a_session_returned_with_its_start_unchanged_keeps_it_trusted() -> None:
    """Begun 10 minutes after the later read's start: not trusted there, but the same start."""
    session = _log("auto_sleep", _ago(24) + 600, _ago(20), uid="c1")

    _first, second = _reads(_seed([session]), _later([session]))

    assert second.summary.last_sleep_length == 4 * HOUR - 600
    assert second.summary.last_sleep_start == _ago(24) + 600


@pytest.mark.parametrize(
    "moved_to",
    [_ago(24) + 600, _ago(31)],
    ids=["after_the_reads_start", "before_the_start_it_was_seen_with"],
)
def test_a_session_whose_start_changed_does_not_get_its_old_start_back(moved_to: float) -> None:
    """A cut lands at or before the read's start, and not before the session's own start."""
    whole = _log("auto_sleep", _ago(30), _ago(20), uid="c1")
    moved = _log("auto_sleep", moved_to, _ago(20), uid="c1")

    _first, second = _reads(_seed([whole]), _later([moved]))

    assert [(r.start, r.start_trusted) for r in second.records] == [(moved_to, False)]
    assert second.summary.last_sleep_length is None
    assert second.summary.last_sleep_start is None


@pytest.mark.parametrize(
    "other",
    [
        _log("semi_auto_sleep", _ago(30), _ago(20), uid="c1"),
        _log("auto_sleep", _ago(30), _ago(20) - 60, uid="c1"),
    ],
    ids=["other_kind", "other_end"],
)
def test_a_different_session_lends_no_start(other: CareLog) -> None:
    cut = _log("auto_sleep", _ago(24), _ago(20), uid="c2")

    _first, second = _reads(_seed([other]), _later([cut]))

    assert second.summary.last_sleep_length is None
    assert [(r.start, r.start_trusted) for r in second.records] == [(_ago(24), False)]


@pytest.mark.parametrize(
    "starts",
    [(_ago(30), _ago(28)), (_ago(24), _ago(30))],
    ids=["both_before_it", "one_at_it_one_before"],
)
def test_two_kept_starts_that_both_fit_lend_neither(starts: tuple[float, float]) -> None:
    """A copy cut at the read's start (24 hours ago): a kept start there fits, and any before it."""
    one = _log("auto_sleep", starts[0], _ago(20), uid="c1")
    two = _log("auto_sleep", starts[1], _ago(20), uid="c2")
    cut = _log("auto_sleep", _ago(24), _ago(20), uid="c3")

    _first, second = _reads(_seed([one, two]), _later([cut]))

    assert [(r.start, r.start_trusted) for r in second.records] == [(_ago(24), False)]
    assert second.summary.last_sleep_length is None


def test_taking_back_kept_starts_takes_time_in_step_with_the_rows() -> None:
    """Many kept sessions, then each one cut at the later read's start.

    Each cut copy takes back its own kept start. A read runs in Home
    Assistant's event loop, so each is looked up once, not checked against
    every kept record.
    """
    count = 20_000
    # Every one ends after the later read's start, so every cut copy is looked up.
    whole = [_log("auto_sleep", _ago(30) - i, _ago(18) - i, uid=f"c{i}") for i in range(count)]
    cut = [_log("auto_sleep", _ago(24), _ago(18) - i, uid=f"c{i}") for i in range(count)]

    started = time.perf_counter()
    _first, second = _reads(_seed(whole), _later(cut))
    elapsed = time.perf_counter() - started

    assert sorted((r.start, r.start_trusted) for r in second.records) == sorted(
        (_ago(30) - i, True) for i in range(count)
    )
    assert elapsed < 2.0


def test_a_later_read_that_shows_the_session_whole_replaces_the_copy_kept() -> None:
    first_seen = _log("auto_sleep", _ago(24) + 600, _ago(20), uid="c1")
    whole = _log("auto_sleep", _ago(23), _ago(20), uid="c1")

    _first, second = _reads(_seed([first_seen]), _later([whole]))

    assert [(r.start, r.start_trusted) for r in second.records] == [(_ago(23), True)]
    assert second.summary.last_sleep_length == 3 * HOUR


def test_a_wider_read_trusts_a_start_an_earlier_narrow_one_did_not() -> None:
    """The same start and end both times: the kept, untrusted copy changes nothing."""
    start = _ago(24) + 600
    session = _log("auto_sleep", start, _ago(20), uid="c1")

    first, second = _reads(
        # Starts 15 minutes after the read's start: not trusted.
        ([session], FIRST - DAY, FIRST + HOUR, FIRST),
        # Then a read 7 days back.
        ([session], NOW - 7 * DAY, NOW + HOUR, NOW),
    )

    assert [(r.start, r.start_trusted) for r in first.records] == [(start, False)]
    assert [(r.start, r.start_trusted) for r in second.records] == [(start, True)]
    assert second.summary.last_sleep_length == _ago(20) - start
    assert second.summary.last_sleep_start == start


def test_one_session_under_two_uids_is_kept_once() -> None:
    """Records alike in every field are kept once, so copies don't pile up from read to read.

    The session ended before the later read's start, so it is carried.
    """
    session = _log("auto_sleep", _ago(30), _ago(26), uid="c1")
    again = _log("auto_sleep", _ago(30), _ago(26), uid="c2")

    first, second = _reads(_seed([session, again]), _later([]))

    assert len(first.records) == 1
    assert len(second.records) == 1


@pytest.mark.parametrize("status", [None, "not_eligible"], ids=["deleted", "no_longer_eligible"])
def test_a_session_inside_the_range_that_no_longer_comes_back_eligible_goes(
    status: str | None,
) -> None:
    session = _log("auto_sleep", _ago(5), _ago(4), uid="c1")
    answer = (
        [] if status is None else [_log("auto_sleep", _ago(5), _ago(4), uid="c1", status=status)]
    )

    _first, second = _reads(_seed([session]), _later(answer))

    assert second.records == ()
    assert second.summary == NO_SLEEP


def test_a_session_that_ended_before_the_range_is_kept() -> None:
    session = _log("auto_sleep", _ago(30), _ago(26), uid="c1")

    _first, second = _reads(_seed([session]), _later([]))

    assert second.summary.last_sleep_start == _ago(30)
    assert second.summary.last_sleep_end == _ago(26)
    assert second.summary.last_sleep_length == 4 * HOUR


def test_an_older_sleeps_start_does_not_stand_in_for_the_newest_ones() -> None:
    """The newest sleep begins too near the read's start to trust: no start, and no fallback."""
    older = _log("auto_sleep", _ago(40), _ago(38), uid="c1")
    # First returned by the later read, 10 minutes after that read's start.
    newest = _log("auto_sleep", _ago(24) + 600, _ago(20), uid="c2")

    _first, second = _reads(_seed([older]), _later([newest]))

    assert [(r.start, r.start_trusted) for r in second.records] == [
        (_ago(40), True),
        (_ago(24) + 600, False),
    ]
    assert second.summary.last_sleep_start is None
    assert second.summary.last_sleep_end == _ago(20)
    assert second.summary.last_sleep_length is None


def test_until_the_reader_knows_a_plan_ended_an_older_camera_sleep_stays() -> None:
    """Reads that carry camera sleep, as a reader makes them until it sees the plan ended.

    Once a plan ends Nanit marks no session eligible. The next read drops the
    camera sleep inside its range, but a kept session that ended before the
    range isn't asked about, so it stays and the "last" values step back to
    it. A reader goes on doing this when nothing reads the device list.
    """
    older = _log("auto_sleep", _ago(30), _ago(26), uid="c1")
    last_night = _log("auto_sleep", _ago(14), _ago(5), uid="c2")
    lapsed = _log("auto_sleep", _ago(14), _ago(5), uid="c2", status="not_eligible")

    first, second = _reads(_seed([older, last_night]), _later([lapsed]))

    assert first.summary.last_sleep_end == _ago(5)
    assert first.summary.sleep_today == 7 * HOUR
    assert [(r.start, r.end) for r in second.records] == [(_ago(30), _ago(26))]
    assert second.summary.last_sleep_start == _ago(30)
    assert second.summary.last_sleep_end == _ago(26)
    assert second.summary.last_sleep_length == 4 * HOUR
    assert second.summary.sleep_today == 0
    assert second.summary.sleep_sessions_today == 0


def test_once_the_plan_has_no_sleep_tracking_the_older_camera_sleep_goes_too() -> None:
    """The same two reads, made without carrying camera sleep.

    The kept session that ended before the second read's range is no longer
    carried, so nothing is left: the three "last" values are unknown and the
    day's two totals are 0.
    """
    older = _log("auto_sleep", _ago(30), _ago(26), uid="c1")
    last_night = _log("auto_sleep", _ago(14), _ago(5), uid="c2")
    lapsed = _log("auto_sleep", _ago(14), _ago(5), uid="c2", status="not_eligible")

    first, second = _reads(_seed([older, last_night]), _later([lapsed]), carry_camera=False)

    assert first.summary.last_sleep_end == _ago(5)
    assert len(first.records) == 2
    assert second.records == ()
    assert second.summary.last_sleep_start is None
    assert second.summary.last_sleep_end is None
    assert second.summary.last_sleep_length is None
    assert second.summary.sleep_today == 0
    assert second.summary.sleep_sessions_today == 0


def test_with_no_sleep_tracking_a_kept_nap_stays_and_the_last_values_come_from_it() -> None:
    """Naps logged by hand need no plan: only the camera session kept beside one goes."""
    nap = _log("sleep", _ago(31), _ago(30), uid="n1")
    session = _log("auto_sleep", _ago(28), _ago(26), uid="c1")

    first, second = _reads(_seed([nap, session]), _later([]), carry_camera=False)

    assert first.summary.last_sleep_end == _ago(26)
    assert [(r.source, r.start, r.end) for r in second.records] == [
        (SleepSource.MANUAL, _ago(31), _ago(30))
    ]
    assert second.summary.last_sleep_start == _ago(31)
    assert second.summary.last_sleep_end == _ago(30)
    assert second.summary.last_sleep_length == HOUR


def test_with_no_sleep_tracking_only_kept_camera_sleep_is_dropped() -> None:
    """Both camera kinds go once kept, and what a read returns as eligible is used as ever.

    The records themselves are checked: in the summary a newer sleep would
    hide an older one that had wrongly stayed. A session Nanit still marks
    eligible inside the range counts, a cut one takes back the start a kept
    copy was seen with, and both go once they have left the range.
    """
    detected = _log("auto_sleep", _ago(40), _ago(36), uid="c1")
    hand_ended = _log("semi_auto_sleep", _ago(34), _ago(32), uid="c2")
    whole = _log("auto_sleep", _ago(30), _ago(20), uid="c3")
    cut = _log("auto_sleep", _ago(24) - 437, _ago(20), uid="c3")
    recent = _log("semi_auto_sleep", _ago(5), _ago(4), uid="c4")

    first, second, third = _reads(
        _seed([detected, hand_ended, whole]),
        _later([cut, recent]),
        _later([], now=NOW + 30 * HOUR),
        carry_camera=False,
    )

    assert len(first.records) == 3
    assert [(r.source, r.start, r.end, r.start_trusted) for r in second.records] == [
        (SleepSource.CAMERA, _ago(30), _ago(20), True),
        (SleepSource.CAMERA_STARTED, _ago(5), _ago(4), True),
    ]
    assert second.summary.last_sleep_end == _ago(4)
    assert third.records == ()


def test_a_record_is_kept_for_seven_days_after_it_ended() -> None:
    kept_for = SLEEP_KEPT_FOR.total_seconds()
    session = _log("auto_sleep", FIRST - kept_for + 60, FIRST - kept_for + 3600, uid="c1")

    first, second, third = _reads(
        _seed([session]),
        _later([], now=FIRST - kept_for + 3600 + kept_for),
        _later([], now=FIRST - kept_for + 3600 + kept_for + 1),
    )

    assert len(first.records) == 1
    assert len(second.records) == 1
    assert third.records == ()
    assert third.summary.last_sleep_end is None


def test_a_kept_record_that_ends_after_now_is_dropped() -> None:
    """Only a clock set back can make it so: here a nap begun before the range, so kept."""
    nap = _log("sleep", _ago(31), _ago(5), uid="n1")

    first, second = _reads(_seed([nap]), _later([], now=_ago(6)))

    assert len(first.records) == 1
    assert second.records == ()


def test_on_the_day_the_clocks_go_back_a_read_starting_at_midnight() -> None:
    """The 25th hour: 24 hours ago is local midnight, where the read then starts.

    A session from the evening before comes back cut at one of Nanit's own
    break points, before midnight, so it is not counted as begun
    today; a session or a nap that began at midnight is. Each adds its time
    since midnight to the day's total.
    """
    zone = ZoneInfo("US/Pacific")
    day_start, day_end = _day(zone, "2026-11-01")
    now = day_start + 24.5 * HOUR
    assert day_end - day_start == 25 * HOUR
    evening = _log("auto_sleep", day_start - 437, day_start + 6 * HOUR, uid="c1")
    night = _log("auto_sleep", day_start, day_start + 6 * HOUR, uid="c2")
    nap = _log("sleep", day_start, day_start + HOUR, uid="n1")

    for log, counted, total in ((evening, 0, 6 * HOUR), (night, 1, 6 * HOUR), (nap, 1, HOUR)):
        read = read_sleep(
            [log],
            request_start=day_start,
            request_end=now + HOUR,
            now=now,
            kept=(),
            day_start=day_start,
            day_end=day_end,
        )
        assert read.summary.sleep_sessions_today == counted
        assert read.summary.sleep_today == total


# ---------------------------------------------------------------------------
# Printed forms
# ---------------------------------------------------------------------------


def test_printed_forms_show_no_uid_and_no_time() -> None:
    start = REQUEST_START + 60
    logs = [
        _log("auto_sleep", start, _mid(3), uid="zquidmarker4411"),
        _log("sleep", _mid(5), _mid(6), uid="zquidmarker4412"),
    ]
    records = _records(*logs)
    intervals = merged_intervals(records)
    summary = _summary(records)
    read = read_sleep(
        logs,
        request_start=REQUEST_START,
        request_end=REQUEST_END,
        now=AFTER,
        kept=(),
        day_start=REQUEST_START,
        day_end=REQUEST_END,
    )

    texts = [
        repr(records),
        repr(intervals),
        repr(summary),
        str(summary),
        repr(NO_SLEEP),
        repr(read),
    ]

    assert repr(records[0]) == "<sleep record: camera, start untrusted, end trusted>"
    assert repr(intervals[1]) == "<sleep interval: 1 records, start trusted, end trusted>"
    assert repr(summary) == "<sleep summary: 2 sessions today>"
    assert repr(read) == "<sleep read: 2 records>"
    for text in texts:
        assert "zquidmarker" not in text
        for moment in (start, _mid(3), _mid(5), _mid(6), REQUEST_START):
            assert str(int(moment)) not in text
            assert str(int(moment))[:6] not in text
