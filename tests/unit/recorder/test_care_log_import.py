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
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from aionanit.exceptions import NanitConnectionError, NanitRateLimited
from aionanit.models import Baby, CareLog, CareLogFetch
from custom_components.nanit import care_log_import
from custom_components.nanit.baby_code import baby_code
from custom_components.nanit.care_log_hours import CareLogSeries
from custom_components.nanit.care_log_import import CareLogImporter, _shared
from custom_components.nanit.care_log_statistics import statistic_id, statistic_metadata
from custom_components.nanit.const import CONF_CARE_LOG_STATISTICS, DOMAIN
from custom_components.nanit.diagnostics import async_get_config_entry_diagnostics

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
        self.hub = type("Hub", (), {"client": nanit, "care_log_coordinators": self.readers})()
        self.importer = CareLogImporter(hass, self.entry, self.hub)  # type: ignore[arg-type]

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
        "babies": [{"writer": True, "last_result": "ok", "hours_since_full_run": 0.0}],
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
async def test_a_read_that_cannot_be_trusted_cannot_confirm_a_lowering(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign], writes: list, problem: str
) -> None:
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    writes.clear()
    nanit.logs.remove(D1)
    if problem == "unreadable_row":
        nanit.dropped = 1
    else:
        nanit.extra = [_diaper("old", datetime(2026, 1, 1, tzinfo=UTC), "pee")]
    asked = len(nanit.requests)

    assert await _run(hass, sign, full=True) == "deferred"

    # No second read either: it could not confirm anything.
    assert len(nanit.requests) == asked + 1
    assert writes == []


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


async def test_an_unusable_amount_keeps_the_stored_hour(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    nanit = FakeNanit(BASE)
    sign = await _start(hass, signs, nanit)
    nanit.logs[1] = _log(
        "b1", "bottle_feed", _at(MON, 9, 20), invalid_fields=frozenset({"feed_amount_ml"})
    )

    assert await _run(hass, sign, full=True) == "ok"

    assert await _rows(hass, S.BOTTLE_VOLUME) == _dense({_h(MON, 9): 90.0}, _h(MON, 9))
    assert await _rows(hass, S.BOTTLE_FEEDS) == _dense({_h(MON, 9): 1.0}, _h(MON, 9))


@pytest.mark.parametrize("unreadable", [False, True])
async def test_a_moved_bottle_beside_an_unusable_amount_does_not_count_twice(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign], unreadable: bool
) -> None:
    """60 and 30 mL on Monday at 9:00; the 60 moves to Thursday 8:00 and the 30's amount can't be used.

    Keeping 9:00 at 90 mL and adding 60 at 8:00 would make 150: the volume
    is held as it is until Nanit sends a usable amount, also by the short
    runs after it, which see Thursday but not Monday. The feeds go on. With an
    unreadable row the full run writes nothing at all, and the hold holds still.
    """
    second = _bottle("b2", _at(MON, 9, 40), 30.0)
    nanit = FakeNanit([D1, _bottle("b1", _at(MON, 9, 20), 60.0), second, N1, D2])
    sign = await _start(hass, signs, nanit)
    volume = await _rows(hass, S.BOTTLE_VOLUME)
    assert volume[-1][2] == 90.0
    nanit.logs = [
        D1,
        _bottle("b1", _at(THU, 8, 20), 60.0),
        _log("b2", "bottle_feed", _at(MON, 9, 40), invalid_fields=frozenset({"feed_amount_ml"})),
        N1,
        D2,
    ]

    nanit.dropped = 1 if unreadable else 0

    assert await _run(hass, sign, full=True) == ("deferred" if unreadable else "ok")
    assert await _rows(hass, S.BOTTLE_VOLUME) == volume
    assert await _run(hass, sign) == "ok"

    assert await _rows(hass, S.BOTTLE_VOLUME) == volume
    if not unreadable:
        assert await _rows(hass, S.BOTTLE_FEEDS) == _dense(
            {_h(MON, 9): 1.0, _h(THU, 8): 1.0}, _h(MON, 9)
        )


async def test_a_hold_outlives_a_history_that_no_longer_reaches_its_hour(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    signs: list[Sign],
    freezer: FrozenDateTimeFactory,
) -> None:
    """No birth or added date: the fallback history moves on past Monday.

    A full run that did not read Monday 9:00 would let the hold go, carry
    Monday's stored 90 mL on and add Thursday's 60; after a restart there is
    no hold in memory at all. Reading back to the first stored row keeps both
    right.
    """
    baby = Baby(uid=BABY.uid, name="Nursery", camera_uid="cam")
    before = [
        D1,
        _bottle("b1", _at(MON, 9, 20), 60.0),
        _bottle("b2", _at(MON, 9, 40), 30.0),
        N1,
        D2,
    ]
    with patch.object(care_log_import, "HISTORY_FALLBACK", timedelta(days=4)):
        nanit = FakeNanit(before)
        sign = await _start(hass, signs, nanit, baby)
        volume = await _rows(hass, S.BOTTLE_VOLUME)
        nanit.logs = [
            D1,
            _bottle("b1", _at(THU, 8, 20), 60.0),
            _log(
                "b2", "bottle_feed", _at(MON, 9, 40), invalid_fields=frozenset({"feed_amount_ml"})
            ),
            N1,
            D2,
        ]
        assert await _run(hass, sign, full=True, baby=baby) == "ok"
        # A day later the history alone would start on Monday at 11:00; the
        # read still reaches the first stored row.
        freezer.tick(timedelta(days=1))
        asked = len(nanit.requests)
        assert await _run(hass, sign, full=True, baby=baby) == "ok"
        assert nanit.requests[asked][0] <= _h(MON, 7)
        assert await _rows(hass, S.BOTTLE_VOLUME) == volume
        # Home Assistant restarts: the holds in memory are gone, and the
        # first run finds them again.
        await sign.importer.async_stop()
        hass.data.pop(care_log_import._SHARED)
        sign.importer = CareLogImporter(hass, sign.entry, sign.hub)  # type: ignore[arg-type]
        sign.importer.async_start()
        await _settle(hass)

    assert sign.importer.diagnostics()["babies"][0]["last_result"] == "ok"
    assert await _rows(hass, S.BOTTLE_VOLUME) == volume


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
    sign.importer = CareLogImporter(hass, sign.entry, sign.hub)  # type: ignore[arg-type]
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
        (CODE, S.DIAPER_CHANGES, _at(TUE, 3)),
        (CODE, S.BOTTLE_VOLUME, _at(MON, 9)),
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
    # Not at every tick: a full read is tried again some hours later.
    assert await _run(hass, sign) == "waiting_to_retry"
    assert len(nanit.requests) == 1
    with patch.object(care_log_import, "FULL_RETRY", timedelta(0)):
        assert await _run(hass, sign) == "ok"

    assert await _rows(hass, S.DIAPER_CHANGES) != []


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
        assert await _run(hass, sign) == "deferred"
        asked = len(nanit.requests)
        # Short runs still go on, from the hours already covered.
        assert await _run(hass, sign) == "ok"
        assert nanit.requests[asked:] == [(END - 25 * H, END)]
        with patch.object(care_log_import, "FULL_RETRY", timedelta(0)):
            assert await _run(hass, sign) == "deferred"
        assert nanit.requests[-1] == (HISTORY, END)


async def test_a_run_stopped_for_a_local_reason_keeps_an_earlier_retry_wait(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    nanit = FakeNanit(BASE)
    nanit.dropped = 1
    sign = await _start(hass, signs, nanit)
    nanit.logs.remove(D1)
    with patch.object(care_log_import, "FULL_RUN_EVERY", timedelta(0)):
        assert await _run(hass, sign) == "deferred"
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
    back = CareLogImporter(hass, first.entry, first.hub)  # type: ignore[arg-type]
    first.importer = back
    back.async_start()
    await _settle(hass)

    assert await _rows(hass, S.BOTTLE_FEEDS) == _dense({_h(MON, 9): 1.0}, _h(MON, 9))
    assert second.importer.is_writer(BABY.uid) is False


async def test_a_hold_found_by_one_sign_in_holds_for_the_other(
    recorder_mock: Recorder, hass: HomeAssistant, signs: list[Sign]
) -> None:
    """The later-added sign-in wrote first and has recent coverage; the other found the hold."""
    moved = [
        D1,
        _bottle("b1", _at(THU, 8, 20), 60.0),
        _log("b2", "bottle_feed", _at(MON, 9, 40), invalid_fields=frozenset({"feed_amount_ml"})),
        N1,
        D2,
    ]
    before = [
        D1,
        _bottle("b1", _at(MON, 9, 20), 60.0),
        _bottle("b2", _at(MON, 9, 40), 30.0),
        N1,
        D2,
    ]
    first = Sign(hass, FakeNanit(moved))
    signs.append(first)
    second = await _start(hass, signs, FakeNanit(before))
    volume = await _rows(hass, S.BOTTLE_VOLUME)
    # The first-added sign-in starts, writes, and finds the hold.
    object.__setattr__(first.entry, "created_at", second.entry.created_at - timedelta(days=1))
    first.importer.async_start()
    await _settle(hass)
    assert await _rows(hass, S.BOTTLE_VOLUME) == volume
    await first.importer.async_stop()
    second.nanit.logs = list(moved)

    # The other carries on with a short run: it cannot see Monday, yet holds.
    assert await _run(hass, second) == "ok"
    assert second.nanit.requests[-1] == (END - 25 * H, END)
    assert await _rows(hass, S.BOTTLE_VOLUME) == volume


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
    # Neither has read: the older one reads, and its failure leaves the turn open.
    assert older.importer.is_writer(BABY.uid) is True
    with pytest.raises(NanitConnectionError):
        await older.importer.async_run_baby(BABY, full=True)
    assert older.importer.is_writer(BABY.uid) is True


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
