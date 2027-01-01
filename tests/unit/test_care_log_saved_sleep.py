"""Camera sleep saved in Home Assistant: the saving rules, the file and the calendar."""

from __future__ import annotations

import dataclasses
import json
import logging
import operator
import random
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EVENT_HOMEASSISTANT_FINAL_WRITE
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util.file import WriteError
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from aionanit.exceptions import NanitConnectionError, NanitRequestRefused
from aionanit.models import Baby, CareLog
from custom_components.nanit import calendar as calendar_module
from custom_components.nanit.baby_code import baby_code
from custom_components.nanit.care_log_saved_sleep import (
    SAVED_SLEEP_MAX_LENGTH,
    SAVED_SLEEP_WRITE_DELAY,
    SavedSleepFile,
    SavedSleeps,
    async_remove_saved_sleep,
    saved_after_poll,
)
from custom_components.nanit.care_log_sleep import SleepRecord, SleepSource, read_sleep
from custom_components.nanit.const import (
    CONF_CARE_LOG_STATISTICS,
    CONF_SAVE_CAMERA_SLEEP,
    CONF_SHOW_CARE_LOG_NOTES,
    DOMAIN,
)
from custom_components.nanit.coordinator import NanitCareLogCoordinator
from custom_components.nanit.diagnostics import async_get_config_entry_diagnostics

from .conftest import MOCK_EMAIL, mock_entry_data_v2
from .test_care_log_calendar import (  # noqa: F401  (shared fixtures)
    BABY,
    BABY_MARKER,
    NAME_MARKER,
    NOTE_MARKER,
    FakeNanit,
    _calendar,
    _no_retry_wait,
    _session,
    _set_up,
    client,
)
from .test_via_device_e2e import camera_fails, nanit_env  # noqa: F401  (shared fixtures)

pytestmark = [
    pytest.mark.filterwarnings("ignore::pytest.PytestRemovedIn9Warning"),
]

HOUR = 3600.0
DAY = 24 * HOUR
# Midnight UTC. Times in the rules' tests are hours from it.
ZERO = datetime(2026, 11, 20, tzinfo=UTC).timestamp()

AUTO, SEMI, NAP = "auto_sleep", "semi_auto_sleep", "sleep"


# ---------------------------------------------------------------------------
# The rules
# ---------------------------------------------------------------------------


def _row(start: float, end: float | None, kind: str = AUTO, status: str | None = "eligible") -> Any:
    """A row as Nanit has it, its times in hours."""
    return CareLog(
        uid=f"zqrow{start}{kind}",
        log_type=kind,
        timestamp=ZERO + start * HOUR,
        baby_uid="baby_1",
        end_timestamp=None if end is None else ZERO + end * HOUR,
        status=status,
    )


class Polls:
    """The reader's polls of one baby, and what is saved after each.

    ``rows`` is what Nanit has. A camera session is answered by any part of
    it inside the range asked for, cut at the range's start (Nanit cuts at a
    point of its own, there or earlier). Sessions that began more than
    ``plan_days`` ago come back "not_eligible".
    """

    def __init__(self, *rows: CareLog, plan_days: float = 30) -> None:
        self.rows = list(rows)
        self.plan_days = plan_days
        self.kept: tuple[SleepRecord, ...] = ()
        self.saved = SavedSleeps()
        self.cut_back = 0.0

    def _answer(self, low: float, high: float, now: float) -> list[CareLog]:
        found = []
        for row in self.rows:
            if row.log_type == NAP:
                if low <= row.timestamp <= high:
                    found.append(row)
                continue
            if row.timestamp > high or (row.end_timestamp or high) < low:
                continue
            if row.timestamp < now - self.plan_days * DAY:
                row = dataclasses.replace(row, status="not_eligible")
            if row.timestamp < low:
                start = max(row.timestamp, low - self.cut_back)
                row = dataclasses.replace(row, uid=f"{row.uid}~{low}", timestamp=start)
            found.append(row)
        return found

    def poll(self, at: float, *, days: float = 1, dropped: int = 0, empty: bool = False) -> None:
        """Poll at an hour, looking back a number of days."""
        now = ZERO + at * HOUR
        start, end = float(int(now - days * DAY)), float(int(now + HOUR))
        logs = [] if empty else self._answer(start, end, now)
        read = read_sleep(
            logs,
            request_start=start,
            request_end=end,
            now=now,
            kept=self.kept,
            day_start=now - now % DAY,
            day_end=now - now % DAY + DAY,
        )
        self.kept = read.records
        self.saved = saved_after_poll(
            self.saved,
            logs=logs,
            records=read.records,
            request_start=start,
            now=now,
            dropped=dropped,
        )

    def restart(self, at: float) -> None:
        """Start again at an hour, with only what the file holds, and poll 7 days."""
        self.kept = ()
        self.saved = SavedSleeps(self.saved.sleeps)
        self.poll(at, days=7)

    @property
    def spans(self) -> list[tuple[float, float]]:
        """What is saved, in hours."""
        return [
            (round((s.start - ZERO) / HOUR, 6), round((s.end - ZERO) / HOUR, 6))
            for s in self.saved.sleeps
        ]


NIGHT = _row(20, 30)  # From 20:00 to 06:00 the next day.


def test_a_finished_camera_sleep_is_saved_with_its_kind_start_and_end() -> None:
    polls = Polls(NIGHT, _row(32, 33, SEMI))

    polls.poll(34)

    assert polls.saved.sleeps == (
        SleepRecord(SleepSource.CAMERA, ZERO + 20 * HOUR, ZERO + 30 * HOUR, True, True),
        SleepRecord(SleepSource.CAMERA_STARTED, ZERO + 32 * HOUR, ZERO + 33 * HOUR, True, True),
    )


@pytest.mark.parametrize(
    "row",
    [
        _row(20, 30, status="not_eligible"),
        _row(20, 30, status=None),
        _row(20, 30, NAP),
        _row(20, 30, "bottle_feed"),
        _row(20, None),
        _row(20, 34.5),
        _row(5, 29.5),
    ],
    ids=["not eligible", "no mark", "logged nap", "feed", "going on", "ends later", "over 24 h"],
)
def test_nothing_else_is_saved(row: CareLog) -> None:
    polls = Polls(row)

    polls.poll(34, days=7)

    assert polls.spans == []


def test_a_sleep_no_poll_saw_whole_is_not_saved() -> None:
    """Off from the evening until late the next day: the poll gets only a cut copy."""
    polls = Polls(NIGHT)

    polls.poll(44.4)  # 20:24 the next day, so the range begins in the sleep.

    assert polls.spans == []


def test_the_longest_sleep_saved_is_the_longest_the_calendar_shows() -> None:
    assert calendar_module._MAX_LENGTH == SAVED_SLEEP_MAX_LENGTH
    polls = Polls(_row(0, 24))
    polls.poll(30, days=7)
    assert polls.spans == [(0, 24)]


def test_a_saved_sleep_stays_once_nanit_stops_marking_it() -> None:
    polls = Polls(NIGHT, plan_days=0.5)
    polls.poll(30.1)
    assert polls.spans == [(20, 30)]

    for step in range(12 * 24):
        polls.poll(32.1 + step / 12)
    polls.restart(80)
    polls.restart(24 * 30)

    assert polls.spans == [(20, 30)]


def test_a_saved_sleep_stays_when_the_plan_ends() -> None:
    polls = Polls(NIGHT, _row(33, 34))
    polls.poll(35)
    polls.plan_days = 0

    for step in range(12 * 24):
        polls.poll(35 + step / 12)
    polls.restart(60)

    assert polls.spans == [(20, 30), (33, 34)]


def test_one_answer_without_a_sleep_removes_nothing() -> None:
    polls = Polls(NIGHT)
    polls.poll(31)

    for step in range(5):
        polls.poll(32 + step, empty=True)
        polls.poll(32.5 + step)

    assert polls.spans == [(20, 30)]


def test_two_answers_in_a_row_without_a_sleep_remove_it() -> None:
    polls = Polls(NIGHT, _row(32, 33))
    polls.poll(34)
    polls.rows = [_row(32, 33)]

    polls.poll(34.1)
    assert polls.spans == [(20, 30), (32, 33)]
    polls.poll(34.2)
    assert polls.spans == [(32, 33)]


def test_a_restart_begins_the_count_again() -> None:
    polls = Polls(NIGHT)
    polls.poll(34)
    polls.rows = []
    polls.poll(34.1)

    polls.restart(34.2)
    assert polls.spans == [(20, 30)]
    polls.poll(34.3)
    assert polls.spans == []


def test_polls_that_cannot_see_a_sleep_whole_never_remove_it() -> None:
    """From half an hour before the range reaches the sleep's start."""
    polls = Polls(NIGHT)
    polls.poll(34)
    polls.rows = []

    for step in range(12 * 24):
        polls.poll(43.6 + step / 12)

    assert polls.spans == [(20, 30)]


@pytest.mark.parametrize("kind", [AUTO, SEMI])
@pytest.mark.parametrize(
    ("status", "end"),
    [("not_eligible", 25), (None, 25), ("eligible", None), ("not_eligible", None), (None, None)],
)
def test_any_camera_session_over_a_saved_sleep_keeps_it_from_being_removed(
    kind: str, status: str | None, end: float | None
) -> None:
    """Whatever its mark, and one still going on too: Nanit may be working on it."""
    polls = Polls(NIGHT)
    polls.poll(34)
    polls.rows = [_row(22, end, kind, status)]

    for step in range(12):
        polls.poll(34.1 + step / 12)

    assert polls.spans == [(20, 30)]


def test_a_logged_nap_does_not_keep_a_removed_sleep() -> None:
    polls = Polls(NIGHT)
    polls.poll(34)
    polls.rows = [_row(22, 25, NAP)]

    polls.poll(34.1)
    polls.poll(34.2)

    assert polls.spans == []


def test_answers_with_a_row_that_cannot_be_read_remove_nothing() -> None:
    polls = Polls(NIGHT)
    polls.poll(34)
    polls.rows = []

    polls.poll(34.05)
    for step in range(48):
        polls.poll(34.1 + step / 12, dropped=1)
    assert polls.spans == [(20, 30)]

    # The count begins with the first answer that could be read in full.
    polls.poll(38.2)
    assert polls.spans == [(20, 30)]
    polls.poll(38.3)
    assert polls.spans == []


@pytest.mark.parametrize("end", [29, 31], ids=["earlier end", "later end"])
@pytest.mark.parametrize("start", [19, 21], ids=["earlier start", "later start"])
@pytest.mark.parametrize("kind", [AUTO, SEMI])
def test_a_corrected_sleep_replaces_the_saved_one(start: float, end: float, kind: str) -> None:
    polls = Polls(NIGHT)
    polls.poll(31)
    polls.rows = [_row(start, end, kind)]

    polls.poll(32)

    assert polls.spans == [(start, end)]


def test_a_sleep_that_only_changes_its_kind_is_saved_once() -> None:
    polls = Polls(NIGHT)
    polls.poll(31)
    polls.rows = [_row(20, 30, SEMI)]

    polls.poll(32)

    assert [sleep.source for sleep in polls.saved.sleeps] == [SleepSource.CAMERA_STARTED]


def test_two_sleeps_nanit_joins_become_one() -> None:
    polls = Polls(_row(20, 25), _row(26, 30))
    polls.poll(31)
    assert polls.spans == [(20, 25), (26, 30)]
    polls.rows = [NIGHT]

    polls.poll(32)

    assert polls.spans == [(20, 30)]


def test_a_sleep_nanit_splits_becomes_two() -> None:
    polls = Polls(NIGHT)
    polls.poll(31)
    polls.rows = [_row(20, 25), _row(26, 30)]

    polls.poll(32)

    assert polls.spans == [(20, 25), (26, 30)]


def test_a_sleep_split_late_in_the_day_stays_whole() -> None:
    """The poll sees the second part whole and the first one cut: only half would be left."""
    polls = Polls(NIGHT)
    polls.poll(31)
    polls.rows = [_row(20, 25), _row(26, 30)]

    for step in range(12 * 24):
        polls.poll(45 + step / 12)

    assert polls.spans == [(20, 30)]


def test_an_end_corrected_once_the_start_is_cut_changes_nothing() -> None:
    polls = Polls(NIGHT)
    polls.poll(31)
    polls.rows = [_row(20, 31)]

    for step in range(12 * 24):
        polls.poll(45 + step / 12)

    assert polls.spans == [(20, 30)]


def test_a_join_while_home_assistant_was_off_is_taken_after_the_restart() -> None:
    """The first poll after a start looks back a week, far enough for both."""
    polls = Polls(_row(20, 25))
    polls.poll(25.1)
    polls.rows = [NIGHT]

    polls.restart(24 * 3)

    assert polls.spans == [(20, 30)]


def test_a_new_sleep_that_covers_a_saved_one_replaces_it_at_the_range_edge() -> None:
    """A week later, the joined sleep is whole but the saved one began too near the edge."""
    polls = Polls(_row(20.2, 25))
    polls.poll(25.1)
    # Read by hand at the edge: the saved start is within half an hour of the range's.
    start = ZERO + 20 * HOUR
    joined = SleepRecord(SleepSource.CAMERA, start, ZERO + 30 * HOUR, True, True)

    after = saved_after_poll(
        polls.saved,
        logs=[_row(20, 30)],
        records=[joined],
        request_start=start,
        now=ZERO + 31 * HOUR,
        dropped=0,
    )

    assert after.sleeps == (joined,)


def test_touching_sleeps_are_both_saved() -> None:
    polls = Polls(_row(20, 25), _row(25, 30))

    polls.poll(31)
    polls.poll(32)

    assert polls.spans == [(20, 25), (25, 30)]


def test_the_seven_days_after_a_restart_fill_what_was_missed_and_keep_the_rest() -> None:
    """Off for three days on a two-day plan: the older sleeps come back without the mark."""
    nights = [_row(20 + 24 * day, 30 + 24 * day) for day in range(5)]
    polls = Polls(nights[0], plan_days=2)
    polls.poll(31)
    polls.rows = nights

    polls.restart(24 * 5 + 7)

    assert polls.spans == [(20, 30), (92, 102), (116, 126)]


def test_a_sleep_nanit_still_lists_is_not_replaced_by_another_one_over_it() -> None:
    """Nanit can keep one kind eligible longer than the other: the saved one is not wrong."""
    polls = Polls(NIGHT, _row(29, 31, SEMI))
    polls.poll(32)
    assert polls.spans == [(20, 30), (29, 31)]
    polls.rows = [_row(20, 30, status="not_eligible"), _row(29, 31, SEMI)]

    polls.poll(33)
    polls.restart(34)

    assert polls.spans == [(20, 30), (29, 31)]


def test_one_session_under_two_ids_is_saved_once() -> None:
    polls = Polls(NIGHT, dataclasses.replace(NIGHT, uid="another"))

    polls.poll(31)

    assert polls.spans == [(20, 30)]


@pytest.mark.parametrize("years", [-8, -1, 3], ids=["8 years back", "1 year back", "3 ahead"])
def test_a_wrong_clock_removes_nothing(years: int) -> None:
    polls = Polls(NIGHT, _row(32, 33))
    polls.poll(34)

    for step in range(3):
        polls.restart(34 + years * 365 * 24 + step)
        polls.poll(34.5 + years * 365 * 24 + step)

    assert polls.spans == [(20, 30), (32, 33)]


def test_polls_without_news_leave_what_is_saved_untouched() -> None:
    """The very same tuple, so years of saved sleep aren't gone through every 5 minutes."""
    polls = Polls(NIGHT, _row(32, 33))
    polls.poll(34)
    saved = polls.saved.sleeps

    for step in range(5 * 24):
        polls.poll(34 + step)
        assert polls.saved.sleeps is saved
    assert polls.kept  # The sensors' code still remembers them.


def test_what_is_saved_is_in_order() -> None:
    polls = Polls(_row(32, 33), NIGHT, _row(10, 11))

    polls.poll(34, days=7)

    assert polls.spans == [(10, 11), (20, 30), (32, 33)]


@pytest.mark.parametrize("seed", range(40))
def test_every_finished_sleep_is_saved_once_with_its_own_times(seed: int) -> None:
    """Three weeks of made-up sleep, polls with gaps and restarts, a two-day plan."""
    rng = random.Random(seed)
    polls = Polls(plan_days=2)
    truth: list[tuple[float, float]] = []
    at, sessions = 0.5, []
    while at < 21 * 24:
        length = rng.choice([rng.uniform(0.2, 3), rng.uniform(5, 11)])
        # Whole seconds, as Nanit gives them.
        start, end = round(at * HOUR), round((at + length) * HOUR)
        sessions.append(_row(start / HOUR, end / HOUR, rng.choice([AUTO, AUTO, SEMI])))
        truth.append((round(start / HOUR, 6), round(end / HOUR, 6)))
        at += length + rng.choice([0, rng.uniform(0.02, 6)])

    now = 1.0
    while now < 22 * 24:
        # A session is listed once it has ended, a few minutes later.
        polls.rows = [row for row in sessions if row.end_timestamp <= ZERO + (now - 0.1) * HOUR]
        polls.cut_back = rng.uniform(0, HOUR)
        if rng.random() < 0.01:
            polls.restart(now)
        else:
            polls.poll(now)
        now += rng.choice([0.25, 0.25, 0.25, rng.uniform(0.25, 8)])

    ended = [span for span in truth if span[1] <= 21 * 24]
    assert polls.spans[: len(ended)] == ended
    assert set(polls.spans) <= set(truth)
    assert len(polls.spans) == len(set(polls.spans))


# ---------------------------------------------------------------------------
# The file, the reader and the calendar, in a whole setup
# ---------------------------------------------------------------------------

NOW = datetime(2026, 11, 20, 18, 0, tzinfo=UTC)
LAST_NIGHT = (datetime(2026, 11, 20, 4, 0, tzinfo=UTC), datetime(2026, 11, 20, 14, 0, tzinfo=UTC))
CODE = baby_code(BABY_MARKER)
STORED_NIGHT = {
    "kind": "camera",
    "start": LAST_NIGHT[0].timestamp(),
    "end": LAST_NIGHT[1].timestamp(),
}


def _sleep_entry(hass: HomeAssistant, *, on: bool = True, **options: Any) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=mock_entry_data_v2(),
        options={CONF_SAVE_CAMERA_SLEEP: on, **options},
        version=2,
        minor_version=3,
        unique_id=MOCK_EMAIL,
    )
    entry.add_to_hass(hass)
    return entry


def _key(entry: MockConfigEntry) -> str:
    return f"nanit.saved_sleep_{entry.entry_id}"


def _stored(*sleeps: dict[str, Any], code: str = CODE, version: int = 1) -> dict[str, Any]:
    return {"version": version, "minor_version": 1, "data": {"babies": {code: list(sleeps)}}}


def _add_night(fake: FakeNanit, uid: str = "night", kind: str = AUTO, **fields: Any) -> None:
    fake.add_session(_session(uid, kind, *LAST_NIGHT, **fields))


def _unmark(fake: FakeNanit) -> None:
    """Nanit stops marking every camera session eligible."""
    fake.sessions = [
        dataclasses.replace(entry, log=dataclasses.replace(entry.log, status="not_eligible"))
        for entry in fake.sessions
    ]


async def _poll(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    (reader,) = entry.runtime_data.hub.care_log_coordinators.values()
    await reader.async_refresh()
    await hass.async_block_till_done()


async def _shown(
    hass: HomeAssistant, entry: MockConfigEntry, days_back: int = 3
) -> list[tuple[str, datetime, datetime]]:
    """The calendar's sleep over the last days and the next one."""
    calendar = _calendar(hass, entry)
    calendar._cache.clear()
    events = await calendar.async_get_events(
        hass, NOW - timedelta(days=days_back), NOW + timedelta(days=1)
    )
    return [(event.summary, event.start, event.end) for event in events]


SHOWN_NIGHT = ("Sleep, 10 h", *LAST_NIGHT)


@pytest.fixture(autouse=True)
def _at_now(freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to(NOW)


async def test_with_the_switch_off_nothing_is_saved_or_shown(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
) -> None:
    fake = FakeNanit()
    _add_night(fake)
    entry = await _set_up(hass, client, fake, entry=_sleep_entry(hass, on=False))
    before = dict(hass_storage)
    assert await _shown(hass, entry) == [SHOWN_NIGHT]

    _unmark(fake)
    await _poll(hass, entry)

    assert await _shown(hass, entry) == []
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert _key(entry) not in hass_storage
    assert set(hass_storage) == set(before)


async def test_a_sleep_is_written_soon_and_shown_after_nanit_stops_marking_it(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    fake = FakeNanit()
    _add_night(fake)
    entry = await _set_up(hass, client, fake, entry=_sleep_entry(hass))
    assert await _shown(hass, entry) == [SHOWN_NIGHT]
    assert _key(entry) not in hass_storage

    freezer.tick(SAVED_SLEEP_WRITE_DELAY + 1)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert hass_storage[_key(entry)]["data"] == {"babies": {CODE: [STORED_NIGHT]}}

    _unmark(fake)
    await _poll(hass, entry)
    assert await _shown(hass, entry) == [SHOWN_NIGHT]


async def test_the_description_of_a_saved_sleep_is_the_usual_one_without_a_note(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
) -> None:
    fake = FakeNanit()
    entry = _sleep_entry(hass, **{CONF_SHOW_CARE_LOG_NOTES: True})
    started = NOW - timedelta(days=2)
    hass_storage[_key(entry)] = _stored(
        STORED_NIGHT,
        {
            "kind": "camera_started",
            "start": started.timestamp(),
            "end": (started + timedelta(minutes=45)).timestamp(),
        },
    )
    await _set_up(hass, client, fake, entry=entry)

    events = await _calendar(hass, entry).async_get_events(hass, NOW - timedelta(days=3), NOW)

    assert [(event.summary, event.description) for event in events] == [
        ("Sleep, 45 min", "Started by the camera, ended by hand"),
        ("Sleep, 10 h", "Detected by the camera"),
    ]


async def test_a_poll_that_changes_nothing_writes_nothing(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
) -> None:
    fake = FakeNanit()
    _add_night(fake)
    entry = _sleep_entry(hass)
    hass_storage[_key(entry)] = _stored(STORED_NIGHT)

    with (
        patch.object(Store, "async_delay_save", autospec=True) as delayed,
        patch.object(Store, "async_save", autospec=True) as saved,
    ):
        await _set_up(hass, client, fake, entry=entry)
        await _poll(hass, entry)
        assert await hass.config_entries.async_unload(entry.entry_id)

    ours = [call for call in (*delayed.mock_calls, *saved.mock_calls) if _is_ours(call)]
    assert ours == []


def _is_ours(call: Any) -> bool:
    return bool(call.args[0].key.startswith("nanit.saved_sleep_"))


async def test_a_reload_before_the_write_loses_nothing(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
) -> None:
    fake = FakeNanit()
    _add_night(fake)
    entry = await _set_up(hass, client, fake, entry=_sleep_entry(hass))
    _unmark(fake)

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert hass_storage[_key(entry)]["data"] == {"babies": {CODE: [STORED_NIGHT]}}
    await _set_up(hass, client, fake, entry=entry)

    assert await _shown(hass, entry) == [SHOWN_NIGHT]


async def test_a_stop_before_the_write_loses_nothing(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
) -> None:
    fake = FakeNanit()
    _add_night(fake)
    entry = await _set_up(hass, client, fake, entry=_sleep_entry(hass))
    assert _key(entry) not in hass_storage

    hass.set_state(CoreState.stopping)
    hass.bus.async_fire_internal(EVENT_HOMEASSISTANT_FINAL_WRITE)
    await hass.async_block_till_done()

    assert hass_storage[_key(entry)]["data"] == {"babies": {CODE: [STORED_NIGHT]}}
    hass.set_state(CoreState.running)


async def test_a_poll_that_ends_after_the_unload_changes_nothing(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """A later write would put an older copy over the next setup's file."""
    file = SavedSleepFile(hass, "one")
    await file.async_load()
    await file.async_close()

    file.async_poll(
        BABY_MARKER,
        logs=[],
        records=[SleepRecord(SleepSource.CAMERA, 100_000.0, 110_000.0, True, True)],
        request_start=0,
        now=200_000,
        dropped=0,
    )

    assert file.sleeps(BABY_MARKER) == ()


async def test_switching_off_hides_and_keeps_what_was_saved(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
) -> None:
    fake = FakeNanit()
    entry = _sleep_entry(hass)
    hass_storage[_key(entry)] = _stored(STORED_NIGHT)
    await _set_up(hass, client, fake, entry=entry)
    assert await _shown(hass, entry) == [SHOWN_NIGHT]

    # The options listener reloads the entry.
    with patch("custom_components.nanit.hub.NanitCareLogCoordinator", NanitCareLogCoordinator):
        hass.config_entries.async_update_entry(entry, options={CONF_SAVE_CAMERA_SLEEP: False})
        await hass.async_block_till_done()
        assert await _shown(hass, entry) == []
        assert hass_storage[_key(entry)]["data"] == {"babies": {CODE: [STORED_NIGHT]}}

        hass.config_entries.async_update_entry(entry, options={CONF_SAVE_CAMERA_SLEEP: True})
        await hass.async_block_till_done()
        assert await _shown(hass, entry) == [SHOWN_NIGHT]


@pytest.mark.parametrize("on", [True, False])
async def test_removing_the_sign_in_deletes_its_file(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    on: bool,
) -> None:
    """Also one with a write still waiting."""
    fake = FakeNanit()
    _add_night(fake)
    entry = _sleep_entry(hass, on=on)
    hass_storage[_key(entry)] = _stored({**STORED_NIGHT, "end": STORED_NIGHT["end"] - HOUR})
    hass_storage["nanit.saved_sleep_another"] = _stored(STORED_NIGHT)
    await _set_up(hass, client, fake, entry=entry)

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    freezer.tick(SAVED_SLEEP_WRITE_DELAY + 1)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert _key(entry) not in hass_storage
    assert "nanit.saved_sleep_another" in hass_storage


async def test_removing_a_sign_in_that_could_not_be_unloaded_deletes_its_file_for_good(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    """A write is waiting, and its reader may go on polling until Home Assistant restarts."""
    fake = FakeNanit()
    night_before = [time - timedelta(days=1) for time in LAST_NIGHT]
    fake.add_session(_session("before", AUTO, *night_before))
    entry = await _set_up(hass, client, fake, entry=_sleep_entry(hass))
    hub = entry.runtime_data.hub
    (reader,) = hub.care_log_coordinators.values()
    with patch.object(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=False)):
        await hass.config_entries.async_remove(entry.entry_id)

    _add_night(fake)
    await reader.async_refresh()
    assert len(reader.data.sleep_records) == 2
    freezer.tick(SAVED_SLEEP_WRITE_DELAY + 1)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert _key(entry) not in hass_storage
    await reader.async_shutdown()
    await hub.async_close()


async def test_removing_a_sign_in_that_failed_to_set_up_deletes_its_file(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
) -> None:
    entry = _sleep_entry(hass)
    hass_storage[_key(entry)] = _stored(STORED_NIGHT)
    client.async_get_babies.side_effect = NanitConnectionError("offline")
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY

    await hass.config_entries.async_remove(entry.entry_id)

    assert _key(entry) not in hass_storage


async def test_a_setup_that_fails_after_the_first_poll_still_writes_what_it_saw(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    fake = FakeNanit()
    _add_night(fake)
    entry = _sleep_entry(hass)
    with (
        patch("custom_components.nanit.async_register_card", AsyncMock(side_effect=ValueError)),
        pytest.raises(AssertionError),
    ):
        await _set_up(hass, client, fake, entry=entry)
    # At once, or on an older Home Assistant after the usual delay.
    freezer.tick(SAVED_SLEEP_WRITE_DELAY + 1)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert hass_storage[_key(entry)]["data"] == {"babies": {CODE: [STORED_NIGHT]}}


_BAD_FILES: dict[str, dict[str, Any]] = {
    "no babies": {"version": 1, "minor_version": 1, "data": {}},
    "a list": {"version": 1, "minor_version": 1, "data": []},
    "babies a list": {"version": 1, "minor_version": 1, "data": {"babies": [1]}},
    "no version": {"data": {"babies": {}}},
    "unknown kind": _stored({**STORED_NIGHT, "kind": "dream"}),
    "logged nap": _stored({**STORED_NIGHT, "kind": "manual"}),
    "no end": _stored({"kind": "camera", "start": 1.0}),
    "text for a time": _stored({**STORED_NIGHT, "end": "soon"}),
    "ends first": _stored({**STORED_NIGHT, "end": 1.0}),
    "too long": _stored({**STORED_NIGHT, "end": STORED_NIGHT["end"] + 15 * HOUR}),
    "newer version": _stored(STORED_NIGHT, version=2),
}


@pytest.mark.parametrize("bad", list(_BAD_FILES))
async def test_a_file_this_code_did_not_write_is_left_alone(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
    bad: str,
) -> None:
    """The setup and the sensors go on; nothing is saved or shown from here in this run."""
    fake = FakeNanit()
    _add_night(fake)
    entry = _sleep_entry(hass)
    content = json.loads(json.dumps(_BAD_FILES[bad]))
    hass_storage[_key(entry)] = content

    await _set_up(hass, client, fake, entry=entry)
    assert entry.state is ConfigEntryState.LOADED
    (reader,) = entry.runtime_data.hub.care_log_coordinators.values()
    assert reader.last_update_success and reader.data.sleep.last_sleep_end is not None
    assert await _shown(hass, entry) == [SHOWN_NIGHT]
    _unmark(fake)
    await _poll(hass, entry)
    assert await _shown(hass, entry) == []
    assert await hass.config_entries.async_unload(entry.entry_id)

    assert hass_storage[_key(entry)] == _BAD_FILES[bad]
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.nanit") and record.levelno >= logging.WARNING
    ]
    assert len(warnings) == 1
    assert _key(entry) in warnings[0]
    assert "dream" not in warnings[0] and "soon" not in warnings[0]


async def test_a_disk_that_cannot_be_written_does_not_stop_the_unload(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
) -> None:
    fake = FakeNanit()
    _add_night(fake)
    entry = await _set_up(hass, client, fake, entry=_sleep_entry(hass))

    with patch.object(Store, "_async_write_data", side_effect=WriteError("disk full")) as write:
        assert await hass.config_entries.async_unload(entry.entry_id)

    write.assert_called_once()
    assert entry.state is ConfigEntryState.NOT_LOADED


# The same file on a real disk. The test plugin replaces what reads, writes and
# deletes a store's file, so these are put back.
_REAL_STORE = {
    name: getattr(Store, name) for name in ("_async_load", "_async_write_data", "async_remove")
}


@pytest.fixture
def folder(hass: HomeAssistant, tmp_path: Path) -> Iterator[Path]:
    """Home Assistant's storage folder, on disk."""
    hass.config.config_dir = str(tmp_path)
    folder = tmp_path / ".storage"
    folder.mkdir()
    with patch.multiple(Store, **_REAL_STORE):
        yield folder


def _poll_file(file: SavedSleepFile) -> None:
    """A poll that sees last night."""
    start, end = (moment.timestamp() for moment in LAST_NIGHT)
    file.async_poll(
        BABY_MARKER,
        logs=[_session("zquidmarker4411", AUTO, *LAST_NIGHT)],
        records=[SleepRecord(SleepSource.CAMERA, start, end, True, True)],
        request_start=start - DAY,
        now=NOW.timestamp(),
        dropped=0,
    )


async def test_the_file_on_disk_is_private_and_holds_only_kinds_and_times(
    hass: HomeAssistant, folder: Path
) -> None:
    file = SavedSleepFile(hass, "one")
    await file.async_load()
    _poll_file(file)
    await file.async_close()

    path = folder / file.key
    assert path.stat().st_mode & 0o077 == 0
    assert json.loads(path.read_text())["data"] == {"babies": {CODE: [STORED_NIGHT]}}
    again = SavedSleepFile(hass, "one")
    await again.async_load()
    assert again.sleeps(BABY_MARKER) == file.sleeps(BABY_MARKER) != ()

    await async_remove_saved_sleep(hass, "one")
    await async_remove_saved_sleep(hass, "never there")
    assert list(folder.iterdir()) == []


async def test_a_file_that_is_not_json_is_set_aside_and_saving_starts_again(
    hass: HomeAssistant, folder: Path
) -> None:
    file = SavedSleepFile(hass, "one")
    broken = '{"version": 1, "data": {"babi'
    (folder / file.key).write_text(broken)

    await file.async_load()
    _poll_file(file)
    await file.async_close()

    assert json.loads((folder / file.key).read_text())["data"] == {"babies": {CODE: [STORED_NIGHT]}}
    (aside,) = [path for path in folder.iterdir() if path.name != file.key]
    assert aside.name.startswith(f"{file.key}.corrupt")
    assert aside.read_text() == broken


async def test_each_baby_has_its_own_saved_sleep(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
) -> None:
    other = Baby(uid="baby_other", name="Den", camera_uid="cam_2")
    fake = FakeNanit()
    _add_night(fake)
    _add_night(fake, uid="other", kind=SEMI, baby_uid=other.uid)

    entry = await _set_up(hass, client, fake, babies=[BABY, other], entry=_sleep_entry(hass))
    assert await hass.config_entries.async_unload(entry.entry_id)

    assert hass_storage[_key(entry)]["data"]["babies"] == {
        CODE: [STORED_NIGHT],
        baby_code(other.uid): [{**STORED_NIGHT, "kind": "camera_started"}],
    }


# What the calendar shows when Nanit and the file both have something.


async def _with_saved(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
    fake: FakeNanit,
    *spans: tuple[datetime, datetime],
) -> MockConfigEntry:
    """Set up with these camera sleeps in the file, and no poll changing them."""
    entry = _sleep_entry(hass)
    hass_storage[_key(entry)] = _stored(
        *({"kind": "camera", "start": a.timestamp(), "end": b.timestamp()} for a, b in spans)
    )
    with patch("custom_components.nanit.care_log_saved_sleep.saved_after_poll", _unchanged):
        await _set_up(hass, client, fake, entry=entry)
    return entry


def _unchanged(saved: SavedSleeps, **_kwargs: Any) -> SavedSleeps:
    return saved


@pytest.mark.parametrize(
    ("before", "after", "shown"),
    [
        (0, 0, ["Sleep, 10 h"]),
        (30, 0, ["Sleep, 10 h"]),
        (-60, 30, ["Sleep, 10 h"]),
        (540, 0, ["Sleep, 10 h"]),
        (600, 60, ["Sleep, 10 h", "Sleep, 1 h"]),
        (-60, -600, ["Sleep, 1 h", "Sleep, 10 h"]),
    ],
    ids=["same", "starts later", "longer", "part of it", "touches its end", "touches its start"],
)
async def test_a_saved_sleep_is_shown_unless_one_from_nanit_overlaps_it(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
    before: int,
    after: int,
    shown: list[str],
) -> None:
    fake = FakeNanit()
    _add_night(fake)
    start, end = LAST_NIGHT
    saved = (start + timedelta(minutes=before), end + timedelta(minutes=after))
    entry = await _with_saved(hass, client, hass_storage, fake, saved)

    assert [summary for summary, *_ in await _shown(hass, entry)] == shown


async def test_a_sleep_nanit_does_not_mark_and_a_logged_nap_hide_no_saved_one(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
) -> None:
    fake = FakeNanit()
    _add_night(fake, status="not_eligible")
    nap = (LAST_NIGHT[0] + timedelta(hours=1), LAST_NIGHT[0] + timedelta(hours=2))
    fake.add(_session("nap", "sleep", *nap))
    entry = await _with_saved(hass, client, hass_storage, fake, LAST_NIGHT)

    assert [summary for summary, *_ in await _shown(hass, entry)] == ["Sleep, 10 h", "Nap, 1 h"]


async def test_a_range_shows_the_saved_sleeps_that_reach_into_it(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
) -> None:
    start, end = LAST_NIGHT
    entry = await _with_saved(
        hass,
        client,
        hass_storage,
        FakeNanit(),
        LAST_NIGHT,
        *((start - timedelta(days=days), end - timedelta(days=days)) for days in (1, 2, 400)),
    )
    calendar = _calendar(hass, entry)

    async def starts(low: datetime, high: datetime) -> list[datetime]:
        return [event.start for event in await calendar.async_get_events(hass, low, high)]

    hour = timedelta(hours=1)
    assert await starts(start + hour, end - hour) == [start]
    assert await starts(end, end + hour) == []
    assert await starts(start - hour, start) == []
    assert await starts(end - timedelta(days=1), start + hour) == [start]
    assert len(await starts(start - timedelta(days=500), end)) == 4
    # Years of saved sleep cost a short range nothing: the rest isn't looked at further.
    (reader,) = entry.runtime_data.hub.care_log_coordinators.values()
    assert len(calendar_module._saved_sessions(reader.saved_sleep, (), start, end)) == 1


async def test_nanits_own_sleep_outside_the_range_still_hides_the_saved_one(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
) -> None:
    """Its end was corrected: the older, longer copy must not show up after it."""
    fake = FakeNanit()
    _add_night(fake)
    start, end = LAST_NIGHT
    entry = await _with_saved(
        hass, client, hass_storage, fake, (start, end + timedelta(minutes=30))
    )

    events = await _calendar(hass, entry).async_get_events(hass, end, end + timedelta(hours=3))

    assert events == []


def test_a_year_of_saved_sleep_is_matched_quickly() -> None:
    """Each saved sleep is looked up, not compared with every one Nanit returned."""
    looks = 0

    class Counted(float):
        def _look(self, other: float, compare: Callable[[float, float], bool]) -> bool:
            nonlocal looks
            looks += 1
            return compare(float(self), float(other))

        def __lt__(self, other: float) -> bool:
            return self._look(other, operator.lt)

        def __le__(self, other: float) -> bool:
            return self._look(other, operator.le)

        def __gt__(self, other: float) -> bool:
            return self._look(other, operator.gt)

        def __ge__(self, other: float) -> bool:
            return self._look(other, operator.ge)

    saved = [
        SleepRecord(SleepSource.CAMERA, Counted(start), Counted(start + HOUR), True, True)
        for start in (ZERO + 2.4 * HOUR * index for index in range(3650))
    ]
    rows = [
        calendar_module._Row(_row(0, 1), None, dataclasses.replace(sleep, start=float(sleep.start)))
        for sleep in saved
    ]

    found = calendar_module._saved_sessions(
        saved,
        rows,
        datetime.fromtimestamp(ZERO, UTC),
        datetime.fromtimestamp(ZERO + 366 * DAY, UTC),
    )

    assert found == []
    assert 3650 <= looks < 3650 * 40


@pytest.mark.parametrize(
    "error", [NanitConnectionError("offline"), NanitRequestRefused("Calendar fetch", 403)]
)
async def test_an_error_shows_nothing_saved(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    hass_storage: dict[str, Any],
    error: Exception,
) -> None:
    fake = FakeNanit()
    entry = await _with_saved(hass, client, hass_storage, fake, LAST_NIGHT)
    fake.error = error

    with pytest.raises(HomeAssistantError):
        await _shown(hass, entry)
    # What a refusal left in the file is still there, and still not shown.
    with pytest.raises(HomeAssistantError):
        await _shown(hass, entry)


async def test_nothing_private_reaches_the_log_or_the_diagnostics(
    hass: HomeAssistant,
    client: Any,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    fake = FakeNanit()
    _add_night(fake, uid="zquidmarker4411")
    entry = await _set_up(
        hass, client, fake, entry=_sleep_entry(hass, **{CONF_CARE_LOG_STATISTICS: False})
    )
    await _poll(hass, entry)
    await _shown(hass, entry)
    diagnostics = json.dumps(await async_get_config_entry_diagnostics(hass, entry), default=str)
    (reader,) = entry.runtime_data.hub.care_log_coordinators.values()
    printed = repr(reader.saved_sleep) + repr(SavedSleeps(reader.saved_sleep))
    assert await hass.config_entries.async_unload(entry.entry_id)
    logged = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.nanit")
    )

    assert "care_logs" in logged and reader.saved_sleep
    times = [str(int(moment.timestamp())) for moment in LAST_NIGHT]
    for marker in (BABY_MARKER, NOTE_MARKER, NAME_MARKER, "zquidmarker4411", *times):
        assert marker not in logged
        assert marker not in diagnostics
        assert marker not in printed
