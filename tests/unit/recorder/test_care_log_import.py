"""The care log statistics import, against Home Assistant's real recorder.

Nanit is a stand-in that answers from a list of entries; everything else is
real: the recorder's database, the statistics it stores and the queries a
Statistics graph card makes. The time is frozen on a Thursday morning, and
the wait before a second read is made zero.
"""

from __future__ import annotations

import asyncio
import dataclasses
import threading
from collections.abc import AsyncIterator, Callable, Iterable, Iterator
from datetime import UTC, date, datetime, timedelta
from functools import partial
from itertools import pairwise
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder.models import StatisticData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_metadata,
    statistic_during_period,
    statistics_during_period,
)
from homeassistant.components.recorder.util import get_instance
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from aionanit.exceptions import (
    NanitAuthError,
    NanitConnectionError,
    NanitError,
    NanitRateLimited,
    NanitRequestRefused,
)
from aionanit.models import Baby, CareLog, CareLogFetch
from custom_components.nanit import care_log_import
from custom_components.nanit.baby_code import baby_code
from custom_components.nanit.care_log_hours import DIAPER, SERIES_KINDS, CareLogSeries
from custom_components.nanit.care_log_import import CareLogImporter, _shared
from custom_components.nanit.care_log_statistics import statistic_id, statistic_metadata
from custom_components.nanit.const import CONF_CARE_LOG_STATISTICS, DOMAIN
from custom_components.nanit.coordinator import CARE_LOG_REFUSED_RECHECK, NanitCareLogCoordinator
from custom_components.nanit.diagnostics import async_get_config_entry_diagnostics
from custom_components.nanit.hub import NanitHub

from ..conftest import MOCK_BABY_1, MOCK_EMAIL, mock_entry_data_v2

S = CareLogSeries
H = 3600

MON = datetime(2026, 11, 2, tzinfo=UTC)
TUE = MON + timedelta(days=1)
WED = MON + timedelta(days=2)
THU = MON + timedelta(days=3)
NOW = THU + timedelta(hours=10, minutes=20)
END = int((THU + timedelta(hours=10)).timestamp())
BIRTH = date(2026, 10, 20)
HISTORY = int(datetime(2026, 9, 20, tzinfo=UTC).timestamp())
FAR_PAST = datetime(2025, 1, 1, tzinfo=UTC)

BABY = Baby(uid="baby_stats", name="Nursery", camera_uid="cam_stats", birth_date=BIRTH)
CODE = baby_code(BABY.uid)


def _at(day: datetime, hour: int, minute: int = 0) -> datetime:
    return day + timedelta(hours=hour, minutes=minute)


def _h(day: datetime, hour: int) -> int:
    return int(_at(day, hour).timestamp())


def _log(uid: str, kind: str, when: datetime, **fields: Any) -> CareLog:
    return CareLog(uid=uid, log_type=kind, timestamp=when.timestamp(), baby_uid=BABY.uid, **fields)


def _bottle(uid: str, when: datetime, ml: float, **fields: Any) -> CareLog:
    return _log(uid, "bottle_feed", when, feed_amount_ml=ml, **fields)


def _diaper(uid: str, when: datetime, kind: str) -> CareLog:
    return _log(uid, "diaper_change", when, change_type=kind)


D1 = _diaper("d1", _at(MON, 7, 10), "pee")
B1 = _bottle("b1", _at(MON, 9, 20), 90.0)
N1 = _log("n1", "nursing", _at(WED, 8), left_duration_s=600.0, right_duration_s=300.0)
D2 = _diaper("d2", _at(WED, 12, 30), "mixed")
BASE = [D1, B1, N1, D2]


class FakeNanit:
    """Answers calendar requests from a list of entries, as Nanit does: both ends included."""

    def __init__(self, logs: Iterable[CareLog]) -> None:
        self.logs = list(logs)
        # Returned with every answer, whatever its range.
        self.extra: list[CareLog] = []
        self.dropped = 0
        self.requests: list[tuple[int, int]] = []
        # Called with the number of the request about to be answered.
        self.before_answer: Callable[[int], None] | None = None
        self.error: Exception | None = None

    async def async_get_calendar_result(self, uid: str, start: int, end: int) -> CareLogFetch:
        # Every baby of the account gets the same entries.
        del uid
        self.requests.append((start, end))
        if self.before_answer is not None:
            self.before_answer(len(self.requests))
        if self.error is not None:
            raise self.error
        logs = [log for log in self.logs if start <= log.timestamp <= end]
        return CareLogFetch(logs=(*logs, *self.extra), start=start, end=end, dropped=self.dropped)


class FakeReader:
    """A baby's care log reader: its last data, and the hold every request goes through."""

    def __init__(self, baby: Baby, *, has_data: bool = True) -> None:
        self.baby = baby
        self.data: object | None = object() if has_data else None
        self.held = False
        self.refused_for_long = False

    async def async_request(self, request: Callable[[], Any]) -> Any:
        if self.held:
            raise NanitRateLimited("Calendar fetch", 60)
        return await request()


class Sign:
    """One Nanit sign-in: its entry, the Nanit it talks to, and its importer.

    Each one made is added to Home Assistant a minute after the one before
    (the clock is frozen, so the entries' own times would be equal).
    """

    made = 0

    def __init__(self, hass: HomeAssistant, nanit: FakeNanit, *babies: Baby) -> None:
        self.nanit = nanit
        self.readers = {baby.uid: FakeReader(baby) for baby in (babies or (BABY,))}
        self.entry = MockConfigEntry(domain=DOMAIN, options={CONF_CARE_LOG_STATISTICS: True})
        Sign.made += 1
        object.__setattr__(self.entry, "created_at", NOW + timedelta(minutes=Sign.made))
        self.entry.add_to_hass(hass)
        self.hub = MagicMock(spec=NanitHub, client=nanit, care_log_coordinators=self.readers)
        self.importer = CareLogImporter(hass, self.entry, self.hub)

    @property
    def reader(self) -> FakeReader:
        return self.readers[BABY.uid]


@pytest.fixture(autouse=True)
async def _setting(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> AsyncIterator[None]:
    freezer.move_to(NOW)
    await hass.config.async_set_time_zone("UTC")
    with (
        patch.object(care_log_import, "CONFIRM_DELAY", 0.0),
        patch.object(care_log_import, "REQUEST_GAP", 0.0),
    ):
        yield


@pytest.fixture
async def signs(hass: HomeAssistant) -> AsyncIterator[list[Sign]]:
    made: list[Sign] = []
    yield made
    for sign in made:
        await sign.importer.async_stop()


@pytest.fixture
def writes() -> Iterator[list[tuple[str, int]]]:
    """Every batch the import submits: its statistic id and how many rows."""
    sent: list[tuple[str, int]] = []
    original = care_log_import.async_add_external_statistics

    def spy(hass: HomeAssistant, metadata: Any, rows: Any) -> None:
        rows = list(rows)
        sent.append((metadata["statistic_id"], len(rows)))
        original(hass, metadata, rows)

    with patch.object(care_log_import, "async_add_external_statistics", spy):
        yield sent


async def _settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)
    await async_wait_recording_done(hass)


async def _start(hass: HomeAssistant, signs: list[Sign], nanit: FakeNanit, *babies: Baby) -> Sign:
    sign = Sign(hass, nanit, *babies)
    signs.append(sign)
    sign.importer.async_start()
    await _settle(hass)
    return sign


async def _run(hass: HomeAssistant, sign: Sign, *, full: bool = False, baby: Baby = BABY) -> str:
    result = await sign.importer.async_run_baby(baby, full=full)
    await async_wait_recording_done(hass)
    return result


async def _rows(
    hass: HomeAssistant, series: CareLogSeries, code: str = CODE
) -> list[tuple[int, float, float]]:
    sid = statistic_id(code, series)
    found = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        FAR_PAST,
        None,
        {sid},
        "hour",
        None,
        {"state", "sum"},
    )
    return [(int(row["start"]), row["state"], row["sum"]) for row in found.get(sid, [])]


def _dense(amounts: dict[int, float], start: int, end: int = END, total: float = 0.0) -> list:
    """The rows a series should have: one per hour, its amount and the running total."""
    rows = []
    for hour in range(start, end, H):
        total += amounts.get(hour, 0.0)
        rows.append((hour, amounts.get(hour, 0.0), total))
    return rows


async def _day_changes(hass: HomeAssistant, series: CareLogSeries, days: int) -> list[Any]:
    """What a Statistics graph card with period Day and stat type Change shows, from Monday."""
    sid = statistic_id(CODE, series)
    found = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        MON,
        MON + timedelta(days=days) - timedelta(microseconds=1),
        {sid},
        "day",
        None,
        {"change"},
    )
    return [row["change"] for row in found[sid]]


# ---------------------------------------------------------------------------
# A first import
# ---------------------------------------------------------------------------


async def test_a_first_import_writes_every_hour_from_each_series_first_entry(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)

    # One request covers the history, from 30 days before the birth date to
    # the start of the current hour.
    assert nanit.requests == [(HISTORY, END)]
    assert await _rows(hass, S.DIAPER_CHANGES) == _dense(
        {_h(MON, 7): 1.0, _h(WED, 12): 1.0}, _h(MON, 7)
    )
    assert await _rows(hass, S.DIAPER_WET) == _dense(
        {_h(MON, 7): 1.0, _h(WED, 12): 1.0}, _h(MON, 7)
    )
    assert await _rows(hass, S.DIAPER_DIRTY) == _dense({_h(WED, 12): 1.0}, _h(WED, 12))
    assert await _rows(hass, S.DIAPER_MIXED) == _dense({_h(WED, 12): 1.0}, _h(WED, 12))
    assert await _rows(hass, S.BOTTLE_VOLUME) == _dense({_h(MON, 9): 90.0}, _h(MON, 9))
    assert await _rows(hass, S.NURSING_TIME) == _dense({_h(WED, 8): 15.0}, _h(WED, 8))
    # A series nothing was logged for gets no statistic at all.
    metadata = await get_instance(hass).async_add_executor_job(
        lambda: get_metadata(hass, statistic_ids={statistic_id(CODE, s) for s in S})
    )
    assert set(metadata) == {
        statistic_id(CODE, series)
        for series in (
            S.DIAPER_CHANGES,
            S.DIAPER_PEE,
            S.DIAPER_MIXED,
            S.DIAPER_WET,
            S.DIAPER_DIRTY,
            S.BOTTLE_FEEDS,
            S.BOTTLE_VOLUME,
            S.NURSING_SESSIONS,
            S.NURSING_TIME,
            S.NURSING_TIME_LEFT,
            S.NURSING_TIME_RIGHT,
        )
    }
    # The metadata comes back as written.
    _id, stored = metadata[statistic_id(CODE, S.BOTTLE_VOLUME)]
    expected = statistic_metadata(CODE, S.BOTTLE_VOLUME, "Nursery Bottle volume")
    assert {key: stored[key] for key in expected} == expected  # type: ignore[literal-required]
    assert sign.importer.diagnostics() == {
        "enabled": True,
        "babies": [
            {
                "writer": True,
                "last_result": "ok",
                "full_run_kinds_held": 0,
                "hours_since_full_run": 0.0,
            }
        ],
    }


async def test_a_statistics_graph_card_shows_one_bar_a_day_empty_days_included(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    await _start(hass, signs, FakeNanit(BASE))

    # Monday one diaper, Tuesday none, Wednesday a mixed one.
    assert await _day_changes(hass, S.DIAPER_CHANGES, 3) == [1.0, 0.0, 1.0]
    assert await _day_changes(hass, S.DIAPER_WET, 3) == [1.0, 0.0, 1.0]
    # A series starts at its first entry: dirty on Wednesday.
    assert await _day_changes(hass, S.DIAPER_DIRTY, 3) == [1.0]
    sid = statistic_id(CODE, S.DIAPER_CHANGES)
    tuesday = await get_instance(hass).async_add_executor_job(
        statistic_during_period, hass, TUE, WED, sid, {"change"}, None
    )
    assert tuesday["change"] == 0.0


# ---------------------------------------------------------------------------
# Later runs
# ---------------------------------------------------------------------------


async def test_an_unchanged_repeat_writes_nothing(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign], writes: list
) -> None:
    sign = await _start(hass, signs, FakeNanit(BASE))
    writes.clear()

    assert await _run(hass, sign, full=True) == "ok"
    assert await _run(hass, sign) == "ok"

    assert writes == []


async def test_a_short_run_reads_the_last_25_hours_and_adds_the_hour_just_finished(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
    writes: list,
) -> None:
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    writes.clear()
    nanit.logs.append(_bottle("b2", _at(THU, 10, 30), 60.0))
    freezer.tick(timedelta(hours=1))
    asked = len(nanit.requests)

    assert await _run(hass, sign) == "ok"

    # (Moving the clock also fires the hourly tick, which reads again later.)
    assert nanit.requests[asked] == (END + H - 25 * H, END + H)
    rows = await _rows(hass, S.BOTTLE_VOLUME)
    assert rows[-1] == (END, 60.0, 150.0)
    assert rows[-2] == (END - H, 0.0, 90.0)
    # Only the new hour of each series, nothing before it.
    assert {count for _sid, count in writes} == {1}


async def test_a_late_entry_in_an_old_hour_corrects_every_sum_after_it(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    nanit.logs.append(_diaper("d0", _at(MON, 5, 50), "dry"))

    assert await _run(hass, sign, full=True) == "ok"

    assert await _rows(hass, S.DIAPER_CHANGES) == _dense(
        {_h(MON, 5): 1.0, _h(MON, 7): 1.0, _h(WED, 12): 1.0}, _h(MON, 5)
    )


async def test_a_lowered_amount_is_written_once_the_second_read_agrees(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    nanit.logs[1] = _bottle("b1", _at(MON, 9, 20), 60.0)
    asked = len(nanit.requests)

    assert await _run(hass, sign, full=True) == "ok"

    assert len(nanit.requests) == asked + 2
    assert await _rows(hass, S.BOTTLE_VOLUME) == _dense({_h(MON, 9): 60.0}, _h(MON, 9))


async def test_a_deleted_entry_is_taken_out_once_the_second_read_agrees(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    nanit.logs.remove(D1)

    assert await _run(hass, sign, full=True) == "ok"

    # The series keeps its first row, now 0.
    assert await _rows(hass, S.DIAPER_CHANGES) == _dense({_h(WED, 12): 1.0}, _h(MON, 7))
    assert await _rows(hass, S.DIAPER_PEE) == _dense({}, _h(MON, 7))


MOVED = _bottle("b1", _at(MON, 11, 20), 90.0)


@pytest.mark.parametrize(
    ("first", "second"),
    [
        # Left out of one answer only, as Nanit sometimes does.
        ([D1, N1, D2], BASE),
        # Moved to another hour, and back in the second answer: taking the
        # first read's raised hour and the second read's kept one would
        # count it twice.
        ([D1, MOVED, N1, D2], BASE),
        # Moved, and the second answer has another amount for it.
        ([D1, MOVED, N1, D2], [D1, _bottle("b1", _at(MON, 11, 20), 60.0), N1, D2]),
    ],
)
async def test_nothing_is_written_when_the_two_reads_disagree(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    writes: list,
    first: list[CareLog],
    second: list[CareLog],
) -> None:
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    before = await _rows(hass, S.BOTTLE_VOLUME)
    writes.clear()
    asked = len(nanit.requests)

    def answers(number: int) -> None:
        nanit.logs = list(first if number == asked + 1 else second)

    nanit.before_answer = answers

    assert await _run(hass, sign, full=True) == "deferred"

    assert writes == []
    assert await _rows(hass, S.BOTTLE_VOLUME) == before


async def test_a_moved_entry_is_written_once_both_reads_agree(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    nanit.logs[1] = MOVED

    assert await _run(hass, sign, full=True) == "ok"

    assert await _rows(hass, S.BOTTLE_FEEDS) == _dense({_h(MON, 11): 1.0}, _h(MON, 9))


@pytest.mark.parametrize("problem", ["unreadable_row", "counted_entry_outside"])
async def test_a_read_that_cannot_be_trusted_holds_back_the_kind_it_would_lower(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign], writes: list, problem: str
) -> None:
    """Monday's diaper is deleted, and a bottle is logged late for Tuesday 4:00.

    The read cannot confirm the deletion, so the diapers stay as stored. The
    bottle is written, as no stored hour of the bottles would go down.
    """
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    diapers = {series: await _rows(hass, series) for series in S if SERIES_KINDS[series] == DIAPER}
    writes.clear()
    nanit.logs.remove(D1)
    nanit.logs.append(_bottle("late", _at(TUE, 4, 10), 30.0))
    if problem == "unreadable_row":
        nanit.dropped = 1
    else:
        nanit.extra = [_diaper("old", datetime(2026, 1, 1, tzinfo=UTC), "pee")]
    asked = len(nanit.requests)

    assert await _run(hass, sign, full=True) == "partial"

    # No second read, as it could not confirm anything.
    assert len(nanit.requests) == asked + 1
    assert {sid for sid, _rows_sent in writes} == {
        statistic_id(CODE, S.BOTTLE_FEEDS),
        statistic_id(CODE, S.BOTTLE_VOLUME),
    }
    assert (_h(TUE, 4), 1.0, 2.0) in await _rows(hass, S.BOTTLE_FEEDS)
    assert {series: await _rows(hass, series) for series in diapers} == diapers
    assert sign.importer.diagnostics()["babies"][0]["full_run_kinds_held"] == 1


async def test_an_unreadable_row_in_the_second_read_holds_back_the_kind_it_would_lower(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    nanit.logs.remove(D1)
    nanit.logs.append(_bottle("late", _at(TUE, 4, 10), 30.0))
    asked = len(nanit.requests)

    def second_holds_an_unreadable_row(number: int) -> None:
        nanit.dropped = int(number == asked + 2)

    nanit.before_answer = second_holds_an_unreadable_row

    assert await _run(hass, sign, full=True) == "partial"

    assert len(nanit.requests) == asked + 2
    assert (await _rows(hass, S.DIAPER_CHANGES))[0] == (_h(MON, 7), 1.0, 1.0)
    assert (_h(TUE, 4), 1.0, 2.0) in await _rows(hass, S.BOTTLE_FEEDS)


async def test_an_old_amount_turned_unusable_beside_an_unreadable_row_holds_back_only_the_bottles(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    """Monday's 90 mL turns unusable, and Nanit keeps sending a row the library can't read.

    A diaper logged late for Tuesday 3:00, older than 25 hours, can arrive
    only with a full run. It does, and the bottles wait as they are stored.
    """
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    volume = await _rows(hass, S.BOTTLE_VOLUME)
    nanit.logs[1] = _log(
        "b1", "bottle_feed", _at(MON, 9, 20), invalid_fields=frozenset({"feed_amount_ml"})
    )
    nanit.dropped = 1
    nanit.logs.append(_diaper("late", _at(TUE, 3, 10), "pee"))
    nanit.logs.append(_bottle("late_bottle", _at(TUE, 5, 10), 30.0))

    with patch.object(care_log_import, "FULL_RETRY", timedelta(0)):
        results = [await _run(hass, sign, full=True) for _ in range(3)]

    assert results == ["partial"] * 3
    assert (_h(TUE, 3), 1.0, 2.0) in await _rows(hass, S.DIAPER_CHANGES)
    # The whole kind waits, its count included.
    assert await _rows(hass, S.BOTTLE_VOLUME) == volume
    assert await _rows(hass, S.BOTTLE_FEEDS) == _dense({_h(MON, 9): 1.0}, _h(MON, 9))
    # An hourly run that ends well meanwhile leaves the count as the full run set it.
    asked = len(nanit.requests)
    assert await _run(hass, sign) == "ok"
    assert nanit.requests[asked:] == [(END - 25 * H, END)]
    assert sign.importer.diagnostics()["babies"][0]["full_run_kinds_held"] == 1

    # The row reads again, so the amount is taken out and the late bottle arrives.
    nanit.dropped = 0
    with patch.object(care_log_import, "FULL_RETRY", timedelta(0)):
        assert await _run(hass, sign, full=True) == "ok"
    assert await _rows(hass, S.BOTTLE_VOLUME) == _dense({_h(TUE, 5): 30.0}, _h(MON, 9))
    assert sign.importer.diagnostics()["babies"][0]["full_run_kinds_held"] == 0


async def test_a_diaper_changed_from_pee_to_poo_beside_an_unreadable_row_waits_in_every_series(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    """Held back series by series, the diaper would count as pee and as poo."""
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    nanit.logs[0] = _diaper("d1", _at(MON, 7, 10), "poo")
    nanit.dropped = 1
    nanit.logs.append(_diaper("late", _at(TUE, 3, 10), "pee"))
    nanit.logs.append(_bottle("late_bottle", _at(TUE, 4, 10), 30.0))

    assert await _run(hass, sign, full=True) == "partial"

    assert (await _rows(hass, S.DIAPER_PEE))[0] == (_h(MON, 7), 1.0, 1.0)
    assert await _rows(hass, S.DIAPER_POO) == []
    assert (_h(TUE, 3), 0.0, 1.0) in await _rows(hass, S.DIAPER_CHANGES)
    assert (_h(TUE, 4), 1.0, 2.0) in await _rows(hass, S.BOTTLE_FEEDS)

    nanit.dropped = 0
    with patch.object(care_log_import, "FULL_RETRY", timedelta(0)):
        assert await _run(hass, sign, full=True) == "ok"
    assert (await _rows(hass, S.DIAPER_PEE))[0] == (_h(MON, 7), 0.0, 0.0)
    assert (await _rows(hass, S.DIAPER_POO))[0] == (_h(MON, 7), 1.0, 1.0)
    assert (_h(TUE, 3), 1.0, 2.0) in await _rows(hass, S.DIAPER_CHANGES)


async def test_a_moved_bottle_beside_an_unreadable_row_never_counts_twice(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    """The hour it left can't be lowered, so the hour it moved to is not raised either."""
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    stored = {series: await _rows(hass, series) for series in (S.BOTTLE_FEEDS, S.BOTTLE_VOLUME)}
    nanit.logs[1] = MOVED
    nanit.dropped = 1
    nanit.logs.append(_diaper("late", _at(TUE, 3, 10), "pee"))

    assert await _run(hass, sign, full=True) == "partial"

    assert {series: await _rows(hass, series) for series in stored} == stored
    assert (_h(TUE, 3), 1.0, 2.0) in await _rows(hass, S.DIAPER_CHANGES)


async def test_every_kind_a_read_would_lower_is_held_back_and_the_others_are_written(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    """Monday's diaper and bottle are both deleted beside a row the library can't read.

    A nursing session logged late for Tuesday 5:00 still arrives.
    """
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    held = {
        series: await _rows(hass, series)
        for series in S
        if SERIES_KINDS[series] in (DIAPER, "bottle_feed")
    }
    assert held[S.DIAPER_CHANGES] != []
    assert held[S.BOTTLE_VOLUME] != []
    nanit.logs.remove(D1)
    nanit.logs.remove(B1)
    nanit.dropped = 1
    nanit.logs.append(_log("late", "nursing", _at(TUE, 5, 10), left_duration_s=600.0))

    assert await _run(hass, sign, full=True) == "partial"

    assert {series: await _rows(hass, series) for series in held} == held
    assert (await _rows(hass, S.NURSING_SESSIONS))[0] == (_h(TUE, 5), 1.0, 1.0)
    assert (_h(WED, 8), 15.0, 25.0) in await _rows(hass, S.NURSING_TIME)
    assert sign.importer.diagnostics()["babies"][0]["full_run_kinds_held"] == 2


async def test_a_full_run_that_holds_a_kind_back_is_not_the_days_full_run(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    freezer.tick(timedelta(hours=2))
    nanit.logs.remove(D1)
    nanit.dropped = 1
    assert sign.importer.diagnostics()["babies"][0]["hours_since_full_run"] == 2.0
    asked = len(nanit.requests)

    assert await sign.importer.async_run_baby(BABY, full=True) == "partial"

    assert nanit.requests[asked:] == [(HISTORY, END + 2 * H)]
    assert sign.importer.diagnostics()["babies"][0]["hours_since_full_run"] == 2.0


async def test_hourly_runs_that_keep_holding_a_kind_back_give_way_to_a_full_run_after_25_hours(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    """No hourly run writes every kind for more than a day, so the hours covered run out.

    A diaper of the last hour is deleted beside a row the library can't
    read, so the diapers wait for 24 hours. The bottles logged meanwhile are
    written, then deleted too, so the bottles wait after that.
    """
    last_hour = _diaper("d9", _at(THU, 9, 30), "pee")
    nanit = FakeNanit([*BASE, last_hour])
    sign = await _start(hass, signs, nanit)
    nanit.logs.remove(last_hour)
    nanit.dropped = 1

    runs = []
    with patch.object(care_log_import, "FULL_RUN_EVERY", timedelta(days=30)):
        for hour in range(1, 27):
            if hour < 20:
                nanit.logs.append(_bottle(f"new{hour}", _at(THU, 9 + hour, 30), 30.0))
            elif hour == 20:
                nanit.logs = [log for log in nanit.logs if not log.uid.startswith("new")]
            runs.append(await _hours_later(hass, freezer, sign))

    assert runs[:25] == [
        ("partial", [(END + (hour - 25) * H, END + hour * H)]) for hour in range(1, 26)
    ]
    assert runs[25] == ("partial", [(HISTORY, END + 26 * H)])


async def test_diagnostics_count_the_kinds_a_full_run_held_back_not_those_of_a_short_run(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    """A short run ends ``partial`` while the last full run held nothing back."""
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    nanit.logs.remove(D2)
    nanit.dropped = 1

    assert await _hours_later(hass, freezer, sign) == ("partial", [(END - 24 * H, END + H)])

    assert sign.importer.diagnostics()["babies"] == [
        {
            "writer": True,
            "last_result": "partial",
            "full_run_kinds_held": 0,
            "hours_since_full_run": 1.0,
        }
    ]


async def test_a_short_run_that_cannot_confirm_still_writes_the_other_kinds_newest_hour(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Wednesday's diaper is deleted, and a row of the last 25 hours can't be read."""
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    nanit.logs.remove(D2)
    nanit.dropped = 1
    nanit.logs.append(_bottle("new", _at(THU, 10, 30), 30.0))

    assert await _hours_later(hass, freezer, sign) == ("partial", [(END - 24 * H, END + H)])

    assert (await _rows(hass, S.BOTTLE_FEEDS))[-1] == (END, 1.0, 2.0)
    # The diapers got no row for the hour, and Wednesday's is still counted.
    diapers = await _rows(hass, S.DIAPER_CHANGES)
    assert diapers[-1] == (END - H, 0.0, 2.0)
    assert (_h(WED, 12), 1.0, 2.0) in diapers

    nanit.dropped = 0
    assert await _hours_later(hass, freezer, sign) == ("ok", [(END - 23 * H, END + 2 * H)] * 2)
    assert (await _rows(hass, S.DIAPER_CHANGES))[-1] == (END + H, 0.0, 1.0)


async def test_a_deletion_is_confirmed_although_every_answer_holds_an_earlier_sleep_session(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    """Nanit returns a sleep that began before the range whole, in ordinary answers."""
    nanit = FakeNanit(BASE)
    nanit.extra = [_log("s1", "sleep", datetime(2026, 9, 19, 22, tzinfo=UTC), duration_s=36000.0)]
    sign = await _start(hass, signs, nanit)
    nanit.logs.remove(B1)

    assert await _run(hass, sign, full=True) == "ok"

    assert await _rows(hass, S.BOTTLE_FEEDS) == _dense({}, _h(MON, 9))


UNUSABLE = frozenset({"feed_amount_ml"})
STAYS = Baby(uid="baby_stays", name="Stays", camera_uid="cam_stays", birth_date=BIRTH)
MOVES = Baby(uid="baby_moves", name="Moves", camera_uid="cam_moves", birth_date=BIRTH)


async def test_an_amount_that_can_no_longer_be_used_adds_nothing_whether_or_not_it_moved(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    """90 mL on Monday at 9:20, then its amount can't be used; for one baby it also moved.

    Both end the same, as on the sensors: no volume in either hour once a
    second read agrees, and the feed in the hour it is in now. A usable
    amount sent later is added once.
    """
    stays = await _start(hass, signs, FakeNanit(BASE), STAYS)
    moves = await _start(hass, signs, FakeNanit(BASE), MOVES)
    stays.nanit.logs[1] = _log("b1", "bottle_feed", _at(MON, 9, 20), invalid_fields=UNUSABLE)
    moves.nanit.logs[1] = _log("b1", "bottle_feed", _at(THU, 8, 20), invalid_fields=UNUSABLE)
    asked = len(stays.nanit.requests)

    assert await _run(hass, stays, full=True, baby=STAYS) == "ok"
    assert await _run(hass, moves, full=True, baby=MOVES) == "ok"

    assert len(stays.nanit.requests) == asked + 2
    stays_code, moves_code = baby_code(STAYS.uid), baby_code(MOVES.uid)
    for code in (stays_code, moves_code):
        assert await _rows(hass, S.BOTTLE_VOLUME, code) == _dense({}, _h(MON, 9))
    assert await _rows(hass, S.BOTTLE_FEEDS, stays_code) == _dense({_h(MON, 9): 1.0}, _h(MON, 9))
    assert await _rows(hass, S.BOTTLE_FEEDS, moves_code) == _dense({_h(THU, 8): 1.0}, _h(MON, 9))

    stays.nanit.logs[1] = _bottle("b1", _at(MON, 9, 20), 90.0)
    moves.nanit.logs[1] = _bottle("b1", _at(THU, 8, 20), 90.0)
    assert await _run(hass, stays, full=True, baby=STAYS) == "ok"
    assert await _run(hass, moves, full=True, baby=MOVES) == "ok"
    assert await _run(hass, moves, baby=MOVES) == "ok"

    assert await _rows(hass, S.BOTTLE_VOLUME, stays_code) == _dense({_h(MON, 9): 90.0}, _h(MON, 9))
    assert await _rows(hass, S.BOTTLE_VOLUME, moves_code) == _dense({_h(THU, 8): 90.0}, _h(MON, 9))


async def test_a_moved_bottle_beside_an_unusable_amount_does_not_count_twice(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    """60 and 30 mL on Monday at 9:00; the 60 moves to Thursday 8:00 and the 30's amount can't be used.

    Keeping 9:00 at 90 mL and adding the 60 at 8:00 would make 150. Monday
    goes to 0 once the second read agrees, Thursday gets the 60, and a short
    run after it, which sees Thursday but not Monday, changes nothing.
    """
    nanit = FakeNanit(
        [D1, _bottle("b1", _at(MON, 9, 20), 60.0), _bottle("b2", _at(MON, 9, 40), 30.0), N1, D2]
    )
    sign = await _start(hass, signs, nanit)
    nanit.logs = [
        D1,
        _bottle("b1", _at(THU, 8, 20), 60.0),
        _log("b2", "bottle_feed", _at(MON, 9, 40), invalid_fields=UNUSABLE),
        N1,
        D2,
    ]

    assert await _run(hass, sign, full=True) == "ok"
    assert await _run(hass, sign) == "ok"

    assert await _rows(hass, S.BOTTLE_VOLUME) == _dense({_h(THU, 8): 60.0}, _h(MON, 9))
    assert await _rows(hass, S.BOTTLE_FEEDS) == _dense(
        {_h(MON, 9): 1.0, _h(THU, 8): 1.0}, _h(MON, 9)
    )


async def test_a_deleted_bottle_beside_an_unusable_amount_is_taken_out_and_new_ones_arrive(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Monday 9:00 has a 60 mL bottle and one whose amount could never be used; the 60 is deleted.

    The hour's volume goes to 0 once the second read agrees, and a bottle
    logged later reaches the volume too: nothing keeps the series as it was.
    """
    sixty = _bottle("b1", _at(MON, 9, 20), 60.0)
    unusable = _log("b2", "bottle_feed", _at(MON, 9, 40), invalid_fields=UNUSABLE)
    nanit = FakeNanit([D1, sixty, unusable, N1, D2])
    sign = await _start(hass, signs, nanit)
    assert (await _rows(hass, S.BOTTLE_VOLUME))[0] == (_h(MON, 9), 60.0, 60.0)
    nanit.logs.remove(sixty)
    assert await _run(hass, sign, full=True) == "ok"

    freezer.tick(timedelta(hours=1))
    nanit.logs.append(_bottle("b3", _at(THU, 10, 30), 120.0))
    assert await _run(hass, sign) == "ok"

    assert await _rows(hass, S.BOTTLE_VOLUME) == _dense({_h(THU, 10): 120.0}, _h(MON, 9), END + H)
    assert (await _rows(hass, S.BOTTLE_FEEDS))[-1] == (END, 1.0, 2.0)


async def test_an_entry_in_the_last_second_of_the_last_hour_counts(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    late = CareLog(uid="late", log_type="diaper_change", timestamp=END - 0.5, baby_uid=BABY.uid)
    await _start(hass, signs, FakeNanit([*BASE, late]))

    assert (await _rows(hass, S.DIAPER_CHANGES))[-1] == (END - H, 1.0, 3.0)


async def test_with_the_clock_behind_the_stored_hours_nothing_is_read_or_written(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
    writes: list,
) -> None:
    """Home Assistant restarts with its clock an hour back: the last stored hour is the run's end.

    The first run after the restart and an immediate retry make no Nanit request and no write.
    """
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    stored = await _rows(hass, S.DIAPER_CHANGES)
    assert stored[-1][0] == END - H
    writes.clear()
    asked = len(nanit.requests)
    await sign.importer.async_stop()
    hass.data.pop(care_log_import._SHARED)
    freezer.move_to(NOW - timedelta(hours=1))
    sign.importer = CareLogImporter(hass, sign.entry, sign.hub)
    sign.importer.async_start()
    await _settle(hass)

    assert sign.importer.diagnostics()["babies"][0]["last_result"] == "clock_behind"
    assert await _run(hass, sign) == "clock_behind"

    assert len(nanit.requests) == asked
    assert writes == []
    assert await _rows(hass, S.DIAPER_CHANGES) == stored


async def test_a_full_run_reads_back_to_the_first_stored_row(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    """History starting at 06:37 would be read from 07:00; a row at 06:00 is there, so from it.

    So no stored hour is left unchecked: the 06:00 row is made to match
    Nanit (the entry at 06:15), with its sum.
    """
    added = _at(MON, 6, 37) + timedelta(days=30)
    baby = Baby(uid=BABY.uid, name="Nursery", camera_uid="cam", created_at=added.timestamp())
    async_add_external_statistics(
        hass,
        statistic_metadata(CODE, S.DIAPER_CHANGES, "Nursery Diaper changes"),
        [StatisticData(start=_at(MON, 6), state=2.0, sum=5.0)],
    )
    await async_wait_recording_done(hass)
    # An entry at 06:15 that the read never asks for, and one at 07:10.
    nanit = FakeNanit([_diaper("early", _at(MON, 6, 15), "pee"), D1])
    await _start(hass, signs, nanit, baby)

    # Read twice: 06:00 goes from 2 to 1, which a second read must confirm.
    assert nanit.requests == [(_h(MON, 6), END)] * 2
    assert await _rows(hass, S.DIAPER_CHANGES) == _dense(
        {_h(MON, 6): 1.0, _h(MON, 7): 1.0}, _h(MON, 6)
    )


async def test_the_first_stored_row_is_the_earliest_of_the_baby_s_series_only(
    recorder_mock: Recorder, hass: HomeAssistant
) -> None:
    """The earliest row since HISTORY_EARLIEST, in a series between others, one without rows."""
    other = baby_code("another_baby")
    for code, series, when in (
        (CODE, S.BOTTLE_VOLUME, _at(TUE, 3)),
        (CODE, S.DIAPER_CHANGES, _at(MON, 9)),
        (CODE, S.NURSING_TIME, _at(TUE, 5)),
        (CODE, S.PUMPING_TIME, datetime(2013, 12, 30, 23, tzinfo=UTC)),
        (other, S.BOTTLE_VOLUME, _at(MON, 2)),
    ):
        async_add_external_statistics(
            hass,
            statistic_metadata(code, series, "Nursery"),
            [
                StatisticData(start=when, state=1.0, sum=1.0),
                StatisticData(start=when + timedelta(days=1), state=1.0, sum=2.0),
            ],
        )
    # Metadata without rows.
    async_add_external_statistics(hass, statistic_metadata(CODE, S.PUMPED_VOLUME, "Nursery"), [])
    await async_wait_recording_done(hass)
    read = partial(care_log_import._read_first_stored, hass)
    sids = {statistic_id(CODE, series) for series in CareLogSeries}

    assert await get_instance(hass).async_add_executor_job(read, sids) == _h(MON, 9)
    assert await get_instance(hass).async_add_executor_job(read, {"nanit:none_x"}) is None


async def test_a_short_run_after_a_gap_of_more_than_a_day_reads_the_whole_history(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    freezer.tick(timedelta(hours=26))
    asked = len(nanit.requests)

    assert await _run(hass, sign) == "ok"

    assert nanit.requests[asked] == (HISTORY, END + 26 * H)


async def test_a_full_run_comes_once_a_day(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    with patch.object(care_log_import, "FULL_RUN_EVERY", timedelta(0)):
        assert await _run(hass, sign) == "ok"

    assert nanit.requests[-1] == (HISTORY, END)


async def test_an_old_batch_landing_late_is_repaired_by_the_next_full_run(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    """A batch the recorder applied after a newer one: wrong amounts and sums on Monday."""
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    good = await _rows(hass, S.BOTTLE_VOLUME)
    async_add_external_statistics(
        hass,
        statistic_metadata(CODE, S.BOTTLE_VOLUME, "Nursery Bottle volume"),
        [
            StatisticData(start=_at(MON, 9), state=30.0, sum=30.0),
            StatisticData(start=_at(MON, 10), state=0.0, sum=30.0),
        ],
    )
    await async_wait_recording_done(hass)

    # Older than a short run's 25 hours: it stays wrong until the full run.
    assert await _run(hass, sign) == "ok"
    assert (await _rows(hass, S.BOTTLE_VOLUME))[0] == (_h(MON, 9), 30.0, 30.0)
    assert await _run(hass, sign, full=True) == "ok"

    assert await _rows(hass, S.BOTTLE_VOLUME) == good


async def test_a_late_write_landing_during_a_run_is_never_lowered_without_a_second_read(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign], writes: list
) -> None:
    """The run decided from rows without it, so it stops before writing over it."""
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    tuesday = _h(TUE, 9)
    survey = CareLogImporter._async_survey

    async def survey_then_late_write(self: CareLogImporter, *args: Any) -> Any:
        found = await survey(self, *args)
        # An older run's batch: a diaper on Tuesday that Nanit no longer has.
        async_add_external_statistics(
            hass,
            statistic_metadata(CODE, S.DIAPER_CHANGES, "Nursery Diaper changes"),
            [StatisticData(start=_at(TUE, 9), state=1.0, sum=2.0)],
        )
        await async_wait_recording_done(hass)
        return found

    writes.clear()
    with patch.object(CareLogImporter, "_async_survey", survey_then_late_write):
        assert await _run(hass, sign, full=True) == "stored_rows_changed"
    assert writes == []
    assert (tuesday, 1.0, 2.0) in await _rows(hass, S.DIAPER_CHANGES)

    # The next run sees it, and lowers it only after its second read agrees.
    asked = len(nanit.requests)
    assert await _run(hass, sign, full=True) == "ok"
    assert len(nanit.requests) == asked + 2
    assert (tuesday, 0.0, 1.0) in await _rows(hass, S.DIAPER_CHANGES)


# ---------------------------------------------------------------------------
# Nanit and the recorder say no
# ---------------------------------------------------------------------------


async def test_a_slow_down_stops_the_run_for_that_baby_only(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    other = Baby(uid="baby_other", name="Bedroom", camera_uid="cam_other", birth_date=BIRTH)
    sign = Sign(hass, FakeNanit(BASE), BABY, other)
    signs.append(sign)
    sign.readers[BABY.uid].held = True

    sign.importer.async_start()
    await _settle(hass)

    assert await _rows(hass, S.DIAPER_CHANGES) == []
    assert await _rows(hass, S.DIAPER_CHANGES, baby_code(other.uid)) != []
    assert [baby["last_result"] for baby in sign.importer.diagnostics()["babies"]] == [
        "read_failed",
        "ok",
    ]


async def test_a_failed_first_read_is_tried_again_at_the_next_run(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    nanit = FakeNanit(BASE)
    nanit.error = NanitConnectionError("offline")
    sign = Sign(hass, nanit)
    sign.readers[BABY.uid].data = None
    signs.append(sign)
    sign.importer.async_start()
    await _settle(hass)
    assert await _rows(hass, S.DIAPER_CHANGES) == []

    nanit.error = None
    # Not at every tick: a full read is tried again some hours later, and
    # short runs read the last 25 hours meanwhile.
    assert await _run(hass, sign) == "ok"
    assert nanit.requests[1:] == [(END - 25 * H, END)]
    with patch.object(care_log_import, "FULL_RETRY", timedelta(0)):
        assert await _run(hass, sign) == "ok"

    assert nanit.requests[2:] == [(HISTORY, END)]
    assert await _rows(hass, S.DIAPER_CHANGES) == _dense(
        {_h(MON, 7): 1.0, _h(WED, 12): 1.0}, _h(MON, 7)
    )


async def test_nothing_is_read_while_the_recorder_is_paused(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    nanit = FakeNanit(BASE)
    sign = Sign(hass, nanit)
    signs.append(sign)
    await hass.services.async_call("recorder", "disable", blocking=True)
    await async_wait_recording_done(hass)

    sign.importer.async_start()
    await _settle(hass)

    assert nanit.requests == []
    assert sign.importer.diagnostics()["babies"][0]["last_result"] == "recorder_unavailable"
    await hass.services.async_call("recorder", "enable", blocking=True)
    await async_wait_recording_done(hass)
    assert await _run(hass, sign) == "ok"


async def test_polling_turned_off_during_a_run_stops_it_before_its_write(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign], writes: list
) -> None:
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    nanit.logs.append(_bottle("b2", _at(THU, 8), 60.0))
    writes.clear()
    nanit.before_answer = lambda _number: hass.config_entries.async_update_entry(
        sign.entry, pref_disable_polling=True
    )

    assert await _run(hass, sign, full=True) == "polling_off"
    assert writes == []


async def test_a_failed_later_page_of_the_history_writes_nothing(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign], writes: list
) -> None:
    """A history of more than 90 days is two requests; the second one fails."""
    older = dataclasses.replace(BABY, birth_date=date(2026, 6, 1))
    nanit = FakeNanit(BASE)

    def second_fails(number: int) -> None:
        nanit.error = NanitConnectionError("offline") if number == 2 else None

    nanit.before_answer = second_fails
    sign = Sign(hass, nanit, older)
    signs.append(sign)
    _shared(hass).importers[sign.entry.entry_id] = sign.importer

    with pytest.raises(NanitConnectionError):
        await sign.importer.async_run_baby(older, full=True)

    assert len(nanit.requests) == 2
    assert writes == []


async def test_a_disputed_full_run_is_tried_again_hours_later_not_at_every_tick(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    """A three-year history read twice an hour would be hundreds of requests a day."""
    nanit = FakeNanit(BASE)
    nanit.dropped = 1
    sign = await _start(hass, signs, nanit)
    nanit.logs.remove(D1)
    with patch.object(care_log_import, "FULL_RUN_EVERY", timedelta(0)):
        assert await _run(hass, sign) == "partial"
        asked = len(nanit.requests)
        # Short runs still go on, from the hours already covered.
        assert await _run(hass, sign) == "ok"
        assert nanit.requests[asked:] == [(END - 25 * H, END)]
        with patch.object(care_log_import, "FULL_RETRY", timedelta(0)):
            assert await _run(hass, sign) == "partial"
        assert nanit.requests[-1] == (HISTORY, END)


async def _restart(hass: HomeAssistant, sign: Sign) -> None:
    """Home Assistant restarts: what the importers kept in memory is gone."""
    await sign.importer.async_stop()
    hass.data.pop(care_log_import._SHARED)
    sign.importer = CareLogImporter(hass, sign.entry, sign.hub)
    sign.importer.async_start()
    await _settle(hass)


async def _hours_later(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, sign: Sign, hours: int = 1
) -> tuple[str | None, list[tuple[int, int]]]:
    """Time moves on and the import's hourly tick runs: how it ended, and what it asked."""
    asked = len(sign.nanit.requests)
    freezer.tick(timedelta(hours=hours))
    async_fire_time_changed(hass)
    await _settle(hass)
    result: str | None = sign.importer.diagnostics()["babies"][0]["last_result"]
    return result, sign.nanit.requests[asked:]


def _short(hour: int) -> tuple[str, list[tuple[int, int]]]:
    """A short run that ended well, ``hour`` hours after END."""
    return "ok", [(END + (hour - 25) * H, END + hour * H)]


async def test_after_a_restart_short_runs_go_on_while_a_deferred_full_run_waits(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Nanit sends a row the library can't read, and Monday's diaper is deleted.

    No full run can confirm the deletion while that row comes back, and after
    a restart no hours are known to be covered. The hourly runs still go on,
    a full run is tried every three hours, and the deletion waits for one
    that can confirm it.
    """
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    nanit.logs.remove(D1)
    nanit.dropped = 1
    await _restart(hass, sign)
    assert sign.importer.diagnostics()["babies"][0]["last_result"] == "partial"

    runs = []
    for hour in range(1, 8):
        nanit.logs.append(_bottle(f"new{hour}", _at(THU, 9 + hour, 30), 30.0))
        runs.append(await _hours_later(hass, freezer, sign))

    def full(hour: int) -> tuple[str, list[tuple[int, int]]]:
        return "partial", [(HISTORY, END + hour * H)]

    assert runs == [_short(1), _short(2), full(3), _short(4), _short(5), full(6), _short(7)]
    # Every new bottle once, in its hour; Monday's diaper is still counted.
    new = {_h(THU, 9 + hour): 1.0 for hour in range(1, 8)}
    assert await _rows(hass, S.BOTTLE_FEEDS) == _dense(
        {_h(MON, 9): 1.0, **new}, _h(MON, 9), END + 7 * H
    )
    assert (await _rows(hass, S.DIAPER_CHANGES))[0] == (_h(MON, 7), 1.0, 1.0)

    # The row reads again: the next full run confirms the deletion.
    nanit.dropped = 0
    assert await _hours_later(hass, freezer, sign) == _short(8)
    assert await _hours_later(hass, freezer, sign) == ("ok", [(HISTORY, END + 9 * H)] * 2)
    assert (await _rows(hass, S.DIAPER_CHANGES))[0] == (_h(MON, 7), 0.0, 0.0)


async def test_entries_from_a_day_off_arrive_with_a_full_run_that_holds_another_kind_back(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Home Assistant was off 26 hours, and the full run can't confirm a diaper's deletion yet.

    A bottle logged before the last 25 hours arrives with that full run all
    the same, once. The diapers wait for the full run that ends well.
    """
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    await sign.importer.async_stop()
    nanit.logs.remove(D1)
    nanit.dropped = 1
    gap = _bottle("gap", _at(THU, 10, 30), 30.0)
    recent = _bottle("recent", _at(THU, 36, 30), 30.0)
    nanit.logs += [gap, recent]

    # Back 26 hours later: the full run first, then a short run an hour on.
    freezer.tick(timedelta(hours=26))
    await _restart(hass, sign)
    assert sign.importer.diagnostics()["babies"][0]["last_result"] == "partial"
    assert await _rows(hass, S.BOTTLE_FEEDS) == _dense(
        {_h(MON, 9): 1.0, END: 1.0}, _h(MON, 9), END + 26 * H
    )
    assert (await _rows(hass, S.DIAPER_CHANGES))[-1][0] == END - H
    assert await _hours_later(hass, freezer, sign) == _short(27)
    assert (await _rows(hass, S.BOTTLE_FEEDS))[-1] == (END + 26 * H, 1.0, 3.0)
    assert (await _rows(hass, S.DIAPER_CHANGES))[0] == (_h(MON, 7), 1.0, 1.0)

    nanit.dropped = 0
    assert await _hours_later(hass, freezer, sign) == _short(28)
    assert await _hours_later(hass, freezer, sign) == ("ok", [(HISTORY, END + 29 * H)] * 2)

    assert await _rows(hass, S.BOTTLE_FEEDS) == _dense(
        {_h(MON, 9): 1.0, END: 1.0, END + 26 * H: 1.0}, _h(MON, 9), END + 29 * H
    )


async def test_a_failed_full_run_stays_due_after_short_runs_that_end_well(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    """The clock jumps 26 hours while the daily full run is not due.

    As after the host slept: the loop's clock stood still. The full run that
    fills the gap can't confirm a deletion, the short runs after it end well,
    and the full run is tried again three hours later, not only a day later.
    """
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    nanit.logs.remove(D1)
    nanit.dropped = 1
    nanit.logs.append(_bottle("gap", _at(THU, 10, 30), 30.0))

    with patch.object(care_log_import, "FULL_RUN_EVERY", timedelta(days=30)):
        assert await _hours_later(hass, freezer, sign, hours=26) == (
            "partial",
            [(HISTORY, END + 26 * H)],
        )
        assert await _hours_later(hass, freezer, sign) == _short(27)
        nanit.dropped = 0
        assert await _hours_later(hass, freezer, sign) == _short(28)
        assert await _hours_later(hass, freezer, sign) == ("ok", [(HISTORY, END + 29 * H)] * 2)

    assert await _rows(hass, S.BOTTLE_FEEDS) == _dense(
        {_h(MON, 9): 1.0, END: 1.0}, _h(MON, 9), END + 29 * H
    )
    assert (await _rows(hass, S.DIAPER_CHANGES))[0] == (_h(MON, 7), 0.0, 0.0)


async def test_a_baby_whose_history_has_not_begun_is_not_asked_about_at_any_tick(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    """The birth date is more than 30 days ahead, and Nanit gives no date the baby was added.

    The history starts after the current hour: the start reads nothing, and
    neither do the hourly runs after it, the full run three hours later included.
    """
    unborn = dataclasses.replace(BABY, birth_date=(NOW + timedelta(days=31)).date())
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit, unborn)
    assert nanit.requests == []
    for _hour in range(4):
        assert (await _hours_later(hass, freezer, sign))[1] == []


async def test_a_run_stopped_for_a_local_reason_keeps_an_earlier_retry_wait(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    nanit = FakeNanit(BASE)
    nanit.dropped = 1
    sign = await _start(hass, signs, nanit)
    nanit.logs.remove(D1)
    with patch.object(care_log_import, "FULL_RUN_EVERY", timedelta(0)):
        assert await _run(hass, sign) == "partial"
        # A short run, stopped by polling turned off while Nanit answers.
        nanit.before_answer = lambda _number: hass.config_entries.async_update_entry(
            sign.entry, pref_disable_polling=True
        )
        assert await _run(hass, sign) == "polling_off"
        nanit.before_answer = None
        hass.config_entries.async_update_entry(sign.entry, pref_disable_polling=False)
        asked = len(nanit.requests)

        # Still within the wait: a short run again, not the whole history.
        assert await _run(hass, sign) == "ok"
        assert nanit.requests[asked:] == [(END - 25 * H, END)]


OTHER = dataclasses.replace(BABY, uid="baby_other", name="Other", camera_uid="cam_other")


def _slow_stored_rows_read(
    freezer: FrozenDateTimeFactory, took: Callable[[int], timedelta]
) -> Callable[..., bool]:
    """Return a first database read of a run that takes time, as a real one does.

    ``took`` gets the number of the read and returns how long it takes.
    """
    original = care_log_import._read_stored_from
    reads = 0

    def slow(*args: Any) -> bool:
        nonlocal reads
        reads += 1
        freezer.tick(took(reads))
        return original(*args)

    return slow


async def _full_runs_at_ticks(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    nanit: FakeNanit,
    start: datetime,
    hours: int,
) -> list[int]:
    """Return how many reads of the whole history each hourly tick after ``start`` began.

    Each tick comes on the hour by the wall clock, however long the runs before it took.
    """
    began = []
    for hour in range(1, hours + 1):
        asked = len(nanit.requests)
        freezer.move_to(start + timedelta(hours=hour))
        async_fire_time_changed(hass)
        await _settle(hass)
        began.append(sum(low == HISTORY for low, _high in nanit.requests[asked:]))
    return began


async def test_a_failed_full_run_is_tried_again_at_the_tick_three_hours_later(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    """The run's first database read takes 50 ms, so it starts that much short of three hours."""
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    nanit.error = NanitConnectionError("offline")
    slow = _slow_stored_rows_read(freezer, lambda _number: timedelta(milliseconds=50))
    with patch.object(care_log_import, "_read_stored_from", slow):
        start = dt_util.utcnow()
        await _restart(hass, sign)
        assert nanit.requests[-1] == (HISTORY, END)

        assert await _full_runs_at_ticks(hass, freezer, nanit, start, 7) == [0, 0, 1, 0, 0, 1, 0]


async def test_a_second_babys_full_run_is_tried_again_three_hours_later_whatever_the_first_took(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    """The first baby's run takes two minutes at the start and a moment at every tick after.

    So the second baby's run starts later in its hour at the start than at
    the tick three hours on, when its wait is a little short of three hours.
    """
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit, BABY, OTHER)
    nanit.error = NanitConnectionError("offline")
    slow = _slow_stored_rows_read(
        freezer, lambda number: timedelta(minutes=2) if number <= 2 else timedelta(milliseconds=50)
    )
    with patch.object(care_log_import, "_read_stored_from", slow):
        start = dt_util.utcnow()
        await _restart(hass, sign)
        assert nanit.requests[-2:] == [(HISTORY, END)] * 2

        assert await _full_runs_at_ticks(hass, freezer, nanit, start, 4) == [0, 0, 2, 0]


async def test_the_daily_full_run_comes_at_the_tick_a_day_later(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    """A full run ends a moment after its tick, so a day later its day is not quite over."""
    nanit = FakeNanit(BASE)
    slow = _slow_stored_rows_read(freezer, lambda _number: timedelta(milliseconds=50))
    with patch.object(care_log_import, "_read_stored_from", slow):
        start = dt_util.utcnow()
        await _start(hass, signs, nanit)

        began = await _full_runs_at_ticks(hass, freezer, nanit, start, 49)

    assert [hour for hour, full in enumerate(began, 1) if full] == [24, 48]


async def test_a_read_waits_a_second_after_the_last_and_the_second_read_five_minutes(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    """The waits the run asks for, with the real values (the loop's clock is frozen here)."""
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    nanit.logs.remove(D1)
    waits: list[float] = []

    class Clock:
        def __getattr__(self, name: str) -> Any:
            return getattr(asyncio, name)

        async def sleep(self, seconds: float) -> None:
            if seconds:
                waits.append(seconds)
            await asyncio.sleep(0)

    with (
        patch.object(care_log_import, "asyncio", Clock()),
        patch.object(care_log_import, "REQUEST_GAP", 1.0),
        patch.object(care_log_import, "CONFIRM_DELAY", 300.0),
    ):
        assert await _run(hass, sign, full=True) == "ok"

    # The first request a second after the start-up run's, the second read
    # five minutes after the first, and its request a second after the one
    # before (the clock does not move here, so each wait is whole).
    assert waits == pytest.approx([1.0, 300.0, 1.0], abs=0.5)


@pytest.mark.parametrize("lowering", [False, True])
async def test_an_importer_that_stops_during_a_run_writes_nothing_more(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign], writes: list, lowering: bool
) -> None:
    """Stopped while Nanit answers: the run ends before its write, or before its second read."""
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    if lowering:
        nanit.logs.remove(D1)
    else:
        nanit.logs.append(_bottle("b2", _at(THU, 8), 60.0))
    writes.clear()
    asked = len(nanit.requests)
    nanit.before_answer = lambda _number: hass.async_create_task(sign.importer.async_stop())

    assert await _run(hass, sign, full=True) == "stopped"

    await _settle(hass)
    assert len(nanit.requests) == asked + 1
    assert writes == []


async def test_stopping_waits_for_a_database_read_under_way(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    """So the recorder never closes its database under a read of the import."""
    sign = Sign(hass, FakeNanit(BASE))
    signs.append(sign)
    started, release = threading.Event(), threading.Event()
    finished: list[bool] = []
    original = care_log_import._read_sums_before

    def slow(*args: Any) -> Any:
        started.set()
        release.wait(5)
        result = original(*args)
        finished.append(True)
        return result

    with patch.object(care_log_import, "_read_sums_before", slow):
        sign.importer.async_start()
        assert await hass.async_add_executor_job(started.wait, 5)
        # The second stop comes once the run is already waiting for the read.
        stops = [hass.async_create_task(sign.importer.async_stop())]
        for _ in range(5):
            await asyncio.sleep(0)
        stops.append(hass.async_create_task(sign.importer.async_stop()))
        for _ in range(5):
            await asyncio.sleep(0)
        assert not any(stop.done() for stop in stops)
        release.set()
        await asyncio.gather(*stops)

    assert finished == [True]


# ---------------------------------------------------------------------------
# Two sign-ins that see one baby
# ---------------------------------------------------------------------------


async def test_two_sign_ins_share_one_set_of_series_written_by_the_first_added(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign], writes: list
) -> None:
    first = await _start(hass, signs, FakeNanit(BASE))
    second = await _start(hass, signs, FakeNanit(BASE))

    assert second.nanit.requests == []
    assert second.importer.diagnostics()["babies"][0]["writer"] is False
    assert await _run(hass, second, full=True) == "not_writer"
    stored = await _rows(hass, S.DIAPER_CHANGES)

    # The first sign-in goes: the second carries on the same series, with
    # nothing counted twice.
    await first.importer.async_stop()
    writes.clear()
    assert await _run(hass, second, full=True) == "ok"

    assert second.nanit.requests != []
    assert writes == []
    assert await _rows(hass, S.DIAPER_CHANGES) == stored


async def test_after_a_handover_the_series_follow_the_new_writers_answers(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    """Two accounts that saw the baby differently; the first one comes back from a failed start."""
    first = await _start(hass, signs, FakeNanit(BASE))
    second = await _start(hass, signs, FakeNanit([D1, N1, D2]))
    await first.importer.async_stop()

    assert await _run(hass, second, full=True) == "ok"
    assert await _rows(hass, S.BOTTLE_FEEDS) == _dense({}, _h(MON, 9))

    # The first sign-in's entry is set up again (a new importer, as after a
    # reload), and it was added first: it writes again, from its own view.
    back = CareLogImporter(hass, first.entry, first.hub)
    first.importer = back
    back.async_start()
    await _settle(hass)

    assert await _rows(hass, S.BOTTLE_FEEDS) == _dense({_h(MON, 9): 1.0}, _h(MON, 9))
    assert second.importer.is_writer(BABY.uid) is False


async def test_a_sign_in_that_starts_while_another_waits_for_the_lock_takes_over(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    """Who writes is decided once the lock is held, not before."""
    second = Sign(hass, FakeNanit(BASE))
    signs.append(second)
    first = Sign(hass, FakeNanit(BASE))
    signs.append(first)
    # The second sign-in was added later: make the first one the older.
    object.__setattr__(first.entry, "created_at", second.entry.created_at - timedelta(days=1))
    _shared(hass).importers[second.entry.entry_id] = second.importer
    lock = _shared(hass).locks.setdefault(CODE, asyncio.Lock())

    await lock.acquire()
    waiting = hass.async_create_task(second.importer.async_run_baby(BABY, full=True))
    await asyncio.sleep(0)
    first.importer.async_start()
    lock.release()

    assert await waiting == "not_writer"
    await _settle(hass)
    assert second.nanit.requests == []
    assert first.nanit.requests != []


async def test_a_slow_down_for_the_writer_is_no_handover(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    first = await _start(hass, signs, FakeNanit(BASE))
    second = await _start(hass, signs, FakeNanit(BASE))
    first.reader.held = True

    assert await _run(hass, second, full=True) == "not_writer"
    assert second.nanit.requests == []


async def _real_reader(
    hass: HomeAssistant, sign: Sign, *, reads: bool = True
) -> NanitCareLogCoordinator:
    """Give a sign-in the integration's own care log reader, with a first poll done."""
    reader = NanitCareLogCoordinator(hass, sign.entry, sign.hub, BABY)
    await reader.async_refresh()
    assert (reader.data is not None) is reads
    sign.hub.care_log_coordinators = {BABY.uid: reader}
    return reader


async def test_a_writer_that_nanit_keeps_refusing_hands_over_after_three_hours(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    """The first-added sign-in loses access to the baby (a co-parent's account): Nanit answers 403.

    Its reader keeps its last data after each failed poll, as every Home
    Assistant coordinator does, so it still counts as having read. Its
    hourly recheck is refused at one, two and three hours: from then on the
    other sign-in, which reads fine, writes, and a bottle logged meanwhile
    reaches the statistics.
    """
    first = Sign(hass, FakeNanit(BASE))
    second = Sign(hass, FakeNanit(BASE))
    readers = []
    for sign in (first, second):
        signs.append(sign)
        readers.append(await _real_reader(hass, sign))
        _shared(hass).importers[sign.entry.entry_id] = sign.importer
    assert await _run(hass, first, full=True) == "ok"
    first.nanit.error = NanitRequestRefused("Calendar fetch", 403)
    new = _bottle("b9", _at(THU, 10, 30), 60.0)
    first.nanit.logs.append(new)
    second.nanit.logs.append(new)

    results = []
    for _hour in range(6):
        freezer.tick(timedelta(hours=1))
        for reader in readers:
            await reader.async_refresh()
        results.append(await _run(hass, second))

    assert readers[0].data is not None
    assert readers[0].last_update_success is False
    assert results == ["not_writer"] * 3 + ["ok"] * 3
    assert (END, 60.0, 150.0) in await _rows(hass, S.BOTTLE_VOLUME)


async def test_a_writer_refused_for_long_hands_over_and_takes_its_turn_back(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    """Two accounts that see the baby differently; Nanit keeps refusing the first, then lets it in.

    The second writes from a full run, so the series follow its answers. The
    first is let in again while the second's run holds the lock: it waits
    for that run to end, then writes again, first with a short run (it
    remembers what it covered), and its next full run puts the older hours
    back to its own answers.
    """
    first = await _start(hass, signs, FakeNanit(BASE))
    second = await _start(hass, signs, FakeNanit([D1, N1, D2]))
    first.reader.refused_for_long = True
    assert await _run(hass, first) == "not_writer"

    lock = _shared(hass).locks[CODE]
    running = hass.async_create_task(second.importer.async_run_baby(BABY, full=False))
    while not lock.locked():
        assert not running.done(), running.result()
        await asyncio.sleep(0)
    first.reader.refused_for_long = False
    asked = len(first.nanit.requests)
    back = hass.async_create_task(first.importer.async_run_baby(BABY, full=False))

    assert await running == "ok"
    assert second.nanit.requests == [(HISTORY, END)] * 2
    assert await back == "ok"
    assert first.nanit.requests[asked:] == [(END - 25 * H, END)]
    await async_wait_recording_done(hass)
    assert await _rows(hass, S.BOTTLE_FEEDS) == _dense({}, _h(MON, 9))
    assert await _run(hass, first, full=True) == "ok"
    assert await _rows(hass, S.BOTTLE_FEEDS) == _dense({_h(MON, 9): 1.0}, _h(MON, 9))


async def test_a_writer_refused_for_long_takes_turns_with_one_that_has_never_read(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    """The other one is asked once the writer's own read fails, and keeps the turn only once it reads."""
    first = await _start(hass, signs, FakeNanit(BASE))
    second = Sign(hass, FakeNanit(BASE))
    second.reader.data = None
    second.nanit.error = NanitConnectionError("offline")
    signs.append(second)
    _shared(hass).importers[second.entry.entry_id] = second.importer
    assert first.importer.is_writer(BABY.uid) is True
    first.reader.refused_for_long = True
    first.nanit.error = NanitRequestRefused("Calendar fetch", 403)
    assert await _try(hass, first) == "read_failed"

    assert second.importer.is_writer(BABY.uid) is True
    freezer.tick(1)
    assert await _try(hass, second) == "read_failed"
    assert first.importer.is_writer(BABY.uid) is True
    second.reader.data = object()
    assert second.importer.is_writer(BABY.uid) is True


async def test_a_sign_in_that_has_read_comes_before_an_older_one_that_has_not(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    older = Sign(hass, FakeNanit(BASE))
    older.reader.data = None
    older.nanit.error = NanitConnectionError("offline")
    signs.append(older)
    newer = Sign(hass, FakeNanit(BASE))
    signs.append(newer)
    _shared(hass).importers[older.entry.entry_id] = older.importer
    _shared(hass).importers[newer.entry.entry_id] = newer.importer

    assert newer.importer.is_writer(BABY.uid) is True
    newer.reader.data = None
    # Neither has read: the older one reads, and a failure that isn't a long
    # refusal doesn't hand over.
    assert older.importer.is_writer(BABY.uid) is True
    with pytest.raises(NanitConnectionError):
        await older.importer.async_run_baby(BABY, full=True)
    assert older.importer.is_writer(BABY.uid) is True
    # Once Nanit has refused it for long, the newer one is asked as well.
    older.reader.refused_for_long = True
    assert newer.importer.is_writer(BABY.uid) is True


async def test_a_writer_whose_read_fails_keeps_its_turn_unless_refused_for_long(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    first = await _start(hass, signs, FakeNanit(BASE))
    second = await _start(hass, signs, FakeNanit(BASE))
    first.nanit.error = NanitConnectionError("offline")

    with pytest.raises(NanitConnectionError):
        await first.importer.async_run_baby(BABY, full=False)

    assert first.importer.is_writer(BABY.uid) is True
    assert await _run(hass, second) == "not_writer"


async def test_a_failed_read_is_no_handover_while_a_third_sign_in_is_refused(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    """Turns are only for when no sign-in can write, and the first two can."""
    for _ in range(3):
        sign = Sign(hass, FakeNanit(BASE))
        signs.append(sign)
        _shared(hass).importers[sign.entry.entry_id] = sign.importer
    signs[2].reader.refused_for_long = True
    signs[0].nanit.error = NanitConnectionError("offline")

    assert await _try(hass, signs[0]) == "read_failed"
    assert signs[0].importer.is_writer(BABY.uid) is True


async def test_a_sign_in_only_the_import_has_read_for_keeps_its_turn_through_a_failed_read(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    """Its reader has no data, as when its first poll failed and its care log entities are disabled."""
    for _ in range(2):
        sign = Sign(hass, FakeNanit(BASE))
        sign.reader.data = None
        signs.append(sign)
        _shared(hass).importers[sign.entry.entry_id] = sign.importer
    first, second = signs
    first.reader.refused_for_long = True
    first.nanit.error = NanitRequestRefused("Calendar fetch", 403)
    assert await _try(hass, first) == "read_failed"
    assert await _try(hass, second) == "ok"
    second.nanit.error = NanitConnectionError("offline")

    assert await _try(hass, second) == "read_failed"
    assert second.importer.is_writer(BABY.uid) is True


async def _try(hass: HomeAssistant, sign: Sign) -> str:
    """Run once for the baby and return a failed read as a result, as the importer's loop does."""
    try:
        return await _run(hass, sign)
    except NanitError:
        return "read_failed"


async def _both_refused_for_long(
    hass: HomeAssistant, signs: list[Sign], freezer: FrozenDateTimeFactory, *, second_polls: bool
) -> tuple[Sign, Sign, list[NanitCareLogCoordinator]]:
    """Return two sign-ins that Nanit has kept refusing, the first added for longer.

    The first loses access, the second takes over, then Nanit refuses the
    second too. With ``second_polls`` False the second's care log entities
    are disabled, as one would for a second sign-in on the same baby. Its
    reader then has no listeners, so Home Assistant never polls it, and only
    its importer asks Nanit.
    """
    first = Sign(hass, FakeNanit(BASE))
    second = Sign(hass, FakeNanit(BASE))
    readers = []
    for sign in (first, second):
        signs.append(sign)
        readers.append(await _real_reader(hass, sign))
        _shared(hass).importers[sign.entry.entry_id] = sign.importer
    assert await _run(hass, first, full=True) == "ok"
    refused = NanitRequestRefused("Calendar fetch", 403)

    async def hour() -> None:
        freezer.tick(timedelta(hours=1))
        await readers[0].async_refresh()
        if second_polls:
            await readers[1].async_refresh()
        await _try(hass, first)
        await _try(hass, second)

    first.nanit.error = refused
    for _ in range(4):
        await hour()
    assert readers[0].refused_for_long
    assert await _try(hass, second) == "ok"
    second.nanit.error = refused
    for _ in range(5):
        await hour()
    assert readers[1].refused_for_long
    return first, second, readers


async def test_a_refused_sign_in_with_no_failed_read_goes_before_one_whose_read_failed(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Nanit refuses both from the same moment, and both readers poll.

    The first, added first, writes until both are refused for long, so only
    its importer ran reads that failed. The second's importer never asked.
    """
    first = Sign(hass, FakeNanit(BASE))
    second = Sign(hass, FakeNanit(BASE))
    readers = []
    for sign in (first, second):
        signs.append(sign)
        readers.append(await _real_reader(hass, sign))
        _shared(hass).importers[sign.entry.entry_id] = sign.importer
    assert await _run(hass, first, full=True) == "ok"
    refused = NanitRequestRefused("Calendar fetch", 403)
    first.nanit.error = second.nanit.error = refused

    for hour in range(4):
        freezer.tick(timedelta(hours=1))
        for reader in readers:
            await reader.async_refresh()
        if hour < 3:
            assert first.importer.is_writer(BABY.uid) is True
            assert await _try(hass, first) == "read_failed"

    assert readers[0].refused_for_long
    assert readers[1].refused_for_long
    assert second.importer.is_writer(BABY.uid) is True
    assert first.importer.is_writer(BABY.uid) is False


@pytest.mark.parametrize("second_polls", [False, True], ids=["no_listeners", "listeners"])
async def test_a_sign_in_let_in_again_takes_over_when_both_were_refused_for_long(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
    second_polls: bool,
) -> None:
    """Nanit lets the second in again and never the first, which was added first."""
    first, second, readers = await _both_refused_for_long(
        hass, signs, freezer, second_polls=second_polls
    )
    second.nanit.error = None

    results = []
    for _ in range(4):
        freezer.tick(timedelta(hours=1))
        await readers[0].async_refresh()
        if second_polls:
            await readers[1].async_refresh()
        await _try(hass, first)
        results.append(await _try(hass, second))

    assert "ok" in results, results
    assert results[-1] == "ok"


@pytest.mark.parametrize(
    "failure",
    [NanitConnectionError("offline"), NanitAuthError("expired"), NanitRateLimited("slow", 60)],
    ids=["offline", "sign_in_expired", "slow_down"],
)
async def test_a_refused_sign_in_whose_reads_now_fail_another_way_does_not_keep_the_turn(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
    failure: NanitError,
) -> None:
    """Both were refused for long. The first now fails without a refusal, and the second is let in.

    Nothing polls either reader, so only the importers ask Nanit.
    """
    first, second, _readers = await _both_refused_for_long(hass, signs, freezer, second_polls=False)
    first.nanit.error = failure
    second.nanit.error = None

    results = []
    for _ in range(4):
        freezer.tick(timedelta(hours=1))
        await _try(hass, first)
        results.append(await _try(hass, second))

    assert results[-1] == "ok", results


@pytest.mark.parametrize("first_polls", [False, True], ids=["first_idle", "first_polls"])
@pytest.mark.parametrize("first_has_read", [False, True], ids=["none_has_read", "first_has_read"])
async def test_a_sign_in_refused_since_startup_takes_over_once_nanit_lets_it_in(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
    first_has_read: bool,
    first_polls: bool,
) -> None:
    """Nanit refused the second at startup, and its care log entities are disabled.

    So nothing polls its reader, it has never read the baby's care logs, and
    only its importer can find out that Nanit lets it in again. Nanit never
    lets the first in, whether it read before that or was refused at startup
    too.
    """
    refused = NanitRequestRefused("Calendar fetch", 403)
    first = Sign(hass, FakeNanit(BASE))
    second = Sign(hass, FakeNanit(BASE))
    second.nanit.error = refused
    first.nanit.error = None if first_has_read else refused
    signs += [first, second]
    readers = [
        await _real_reader(hass, first, reads=first_has_read),
        await _real_reader(hass, second, reads=False),
    ]
    for sign in (first, second):
        _shared(hass).importers[sign.entry.entry_id] = sign.importer
    if first_has_read:
        assert await _run(hass, first, full=True) == "ok"
        first.nanit.error = refused

    async def hour() -> tuple[str, str]:
        freezer.tick(timedelta(hours=1))
        if first_polls:
            await readers[0].async_refresh()
        return await _try(hass, first), await _try(hass, second)

    asked = len(second.nanit.requests)
    results = [await hour() for _ in range(8)]
    assert all("ok" not in result for result in results), results
    assert readers[0].refused_for_long
    # The second was asked in its turn, and is still refused.
    assert len(second.nanit.requests) > asked
    second.nanit.error = None

    results = [await hour() for _ in range(4)]
    assert results[-1][1] == "ok", results
    assert first.importer.is_writer(BABY.uid) is False


async def test_a_sign_in_that_never_read_and_fails_does_not_keep_the_turn(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Both were refused at startup. The second then fails without a refusal, and the first is let in.

    Nothing polls either reader, so only the importers ask Nanit. The second
    was refused only once, so it doesn't count as refused for long.
    """
    first = Sign(hass, FakeNanit(BASE))
    second = Sign(hass, FakeNanit(BASE))
    signs += [first, second]
    first.nanit.error = second.nanit.error = NanitRequestRefused("Calendar fetch", 403)
    readers = [await _real_reader(hass, sign, reads=False) for sign in signs]
    second.nanit.error = NanitConnectionError("offline")
    for sign in signs:
        _shared(hass).importers[sign.entry.entry_id] = sign.importer

    for _ in range(8):
        freezer.tick(timedelta(hours=1))
        for sign in signs:
            await _try(hass, sign)
    assert readers[0].refused_for_long
    assert not readers[1].refused_for_long
    first.nanit.error = None

    results = []
    for _ in range(4):
        freezer.tick(timedelta(hours=1))
        results.append(await _try(hass, first))
        await _try(hass, second)
    assert results[-1] == "ok", results


async def test_sign_ins_refused_for_long_each_ask_again_but_never_within_an_hour_of_a_refusal(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Nothing polls either reader, so every request is an importer's."""
    first, second, _readers = await _both_refused_for_long(hass, signs, freezer, second_polls=False)
    asked: dict[int, list[datetime]] = {0: [], 1: []}

    for _ in range(8):
        freezer.tick(timedelta(hours=1))
        for number, sign in enumerate((first, second)):
            before = len(sign.nanit.requests)
            assert await _try(hass, sign) in ("read_failed", "not_writer")
            asked[number] += [dt_util.utcnow()] * (len(sign.nanit.requests) - before)

    for times in asked.values():
        assert 4 <= len(times) <= 8, asked
        assert all(
            later - earlier >= CARE_LOG_REFUSED_RECHECK for earlier, later in pairwise(times)
        ), asked


# ---------------------------------------------------------------------------
# With the integration's own setup
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "polling_off", "imports"),
    [
        ({}, False, False),
        # What earlier test builds stored: nothing reads it.
        ({"import_care_log_statistics": True}, False, False),
        ({CONF_CARE_LOG_STATISTICS: True}, True, False),
        ({CONF_CARE_LOG_STATISTICS: True}, False, True),
    ],
)
async def test_setup_imports_only_with_the_setting_on_and_polling_on_and_unload_stops_it(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    mock_nanit_client: MagicMock,
    options: dict[str, Any],
    polling_off: bool,
    imports: bool,
) -> None:
    baby = dataclasses.replace(MOCK_BABY_1, birth_date=BIRTH)
    mock_nanit_client.async_get_babies = AsyncMock(return_value=[baby])
    nanit = FakeNanit(BASE)
    mock_nanit_client.async_get_calendar_result = AsyncMock(
        side_effect=nanit.async_get_calendar_result
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=mock_entry_data_v2(),
        version=2,
        unique_id=MOCK_EMAIL,
        options=options,
        pref_disable_polling=polling_off,
    )
    entry.add_to_hass(hass)

    with patch("custom_components.nanit.PLATFORMS", [Platform.SENSOR]):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await _settle(hass)
        importer = entry.runtime_data.care_log_importer
        hub = entry.runtime_data.hub
        close = hub.async_close
        stopped_first: list[bool] = []

        async def close_after_the_importer() -> None:
            stopped_first.append(importer is None or importer._stopping)
            await close()

        hub.async_close = close_after_the_importer
        assert await hass.config_entries.async_unload(entry.entry_id)

    assert stopped_first == [True]
    assert entry.entry_id not in _shared(hass).importers
    if importer is not None:
        assert importer._unsubscribe == []
    assert (importer is not None) is imports
    assert (nanit.requests != []) is imports
    assert (await _rows(hass, S.DIAPER_CHANGES, baby_code(baby.uid)) != []) is imports
    # Unloaded: the next hourly tick reads nothing.
    asked = len(nanit.requests)
    async_fire_time_changed(hass, NOW + timedelta(hours=1))
    await _settle(hass)
    assert len(nanit.requests) == asked


@pytest.mark.parametrize("on", [False, True])
async def test_diagnostics_say_whether_the_import_is_on_and_how_it_went(on: bool) -> None:
    importer = MagicMock()
    importer.diagnostics.return_value = {"enabled": True, "babies": []}
    entry = MagicMock(
        data={},
        options={},
        runtime_data=MagicMock(
            cameras={}, speakers={}, local_stream=None, care_log_importer=importer if on else None
        ),
    )

    result = await async_get_config_entry_diagnostics(MagicMock(), entry)

    assert result["care_log_statistics"] == (
        {"enabled": True, "babies": []} if on else {"enabled": False}
    )
