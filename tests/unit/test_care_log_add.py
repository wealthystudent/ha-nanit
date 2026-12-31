"""Adding to Care Logs from Home Assistant: the actions, the sensors and the calendar.

Everything runs through Home Assistant's own action calls, against a client
that keeps what it is sent. Nothing here reaches Nanit.
"""

from __future__ import annotations

import asyncio
import dataclasses
import gc
import json
import logging
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import voluptuous as vol
import yaml
from freezegun.api import FrozenDateTimeFactory
from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.auth.permissions.const import POLICY_CONTROL, POLICY_READ
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, Platform
from homeassistant.core import Context, CoreState, HomeAssistant, State
from homeassistant.exceptions import (
    HomeAssistantError,
    ServiceValidationError,
    Unauthorized,
    UnknownUser,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    MockUser,
    async_fire_time_changed,
)

from aionanit.auth import TokenManager
from aionanit.exceptions import (
    NanitAuthError,
    NanitConnectionError,
    NanitRateLimited,
    NanitRequestRefused,
)
from aionanit.models import (
    Baby,
    CareLog,
    CareLogFetch,
    NewBottleFeed,
    NewCareLog,
    NewDiaperChange,
    NewNursing,
    NewPumping,
)
from custom_components.nanit.baby_code import care_log_calendar_id
from custom_components.nanit.calendar import NanitCareLogCalendar
from custom_components.nanit.care_log_sleep import SleepSummary
from custom_components.nanit.const import (
    CARE_LOG_POLL_INTERVAL,
    CONF_CARE_LOG_SOURCE_NOTE,
    CONF_READ_ONLY,
    CONF_REFRESH_TOKEN,
    DOMAIN,
)
from custom_components.nanit.coordinator import (
    CareLogData,
    NanitCareLogCoordinator,
    add_to_care_log_data,
    build_care_log_data,
)
from custom_components.nanit.diagnostics import async_get_config_entry_diagnostics
from custom_components.nanit.services import ACTIONS, SOURCE_NOTE

from .conftest import MOCK_EMAIL, mock_entry_data_v2
from .test_via_device_e2e import camera_fails, nanit_env  # noqa: F401  (shared fixtures)

pytestmark = [
    pytest.mark.filterwarnings("ignore::pytest.PytestRemovedIn9Warning"),
]

FOLDER = Path(__file__).parents[2] / "custom_components" / "nanit"

# Planted markers: none of them may reach a log line, an error or diagnostics.
NOTE_MARKER = "zqnotemarker4410"
BABY_MARKER = "zqbabymarker6127"
TOKEN = "zqtokenmarker8835"

# 10:00 on 20 November in Home Assistant's time zone (US/Pacific in tests).
NOW = datetime.fromisoformat("2026-11-20T18:00:00+00:00")
NOW_S = int(NOW.timestamp())

BABY = Baby(uid=BABY_MARKER, name="Nursery", camera_uid="cam_1")
OTHER_BABY = Baby(uid="baby_2", name="Playroom", camera_uid="cam_2")

_KIND_FIELDS: dict[type, tuple[str, dict[str, str]]] = {
    NewDiaperChange: ("diaper_change", {"change_type": "change_type"}),
    NewBottleFeed: ("bottle_feed", {"amount_ml": "feed_amount_ml"}),
    NewNursing: (
        "nursing",
        {"left_duration_s": "left_duration_s", "right_duration_s": "right_duration_s"},
    ),
    NewPumping: (
        "pumping",
        {
            "left_amount_ml": "left_amount_ml",
            "right_amount_ml": "right_amount_ml",
            "duration_s": "duration_s",
        },
    ),
}


@dataclass
class FakeNanit:
    """Keeps the entries it is sent, and answers /calendar with what it has.

    ``send_error`` is raised for the next sends instead of an answer. The
    entry is kept all the same, unless the error says that Nanit refused it.
    """

    logs: list[CareLog] = field(default_factory=list)
    sent: list[tuple[str, str, NewCareLog]] = field(default_factory=list)
    reads: int = 0
    read_error: Exception | None = None
    send_error: BaseException | None = None
    # False: an accepted entry whose answer can't be used.
    usable_answer: bool = True
    # Awaited before a sent entry is kept, and before a read is answered.
    on_send: Callable[[], Awaitable[object]] | None = None
    on_read: Callable[[], Awaitable[object]] | None = None

    async def add(self, token: str, baby_uid: str, entry: NewCareLog) -> CareLog | None:
        self.sent.append((token, baby_uid, entry))
        log_type, names = _KIND_FIELDS[type(entry)]
        saved = CareLog(
            uid=f"new{len(self.sent)}",
            log_type=log_type,
            timestamp=float(entry.time),
            baby_uid=baby_uid,
            **{theirs: getattr(entry, ours) for ours, theirs in names.items()},
        )
        if self.on_send is not None:
            await self.on_send()
        if not isinstance(self.send_error, (NanitAuthError, NanitRequestRefused)):
            self.logs.append(saved)
        if self.send_error is not None:
            raise self.send_error
        return saved if self.usable_answer else None

    async def read(self, baby_uid: str, start: int, end: int) -> CareLogFetch:
        self.reads += 1
        # What Nanit has when it is asked, whenever its answer arrives.
        logs = tuple(
            log for log in self.logs if log.baby_uid == baby_uid and start <= log.timestamp <= end
        )
        if self.on_read is not None:
            await self.on_read()
        if self.read_error is not None:
            raise self.read_error
        return CareLogFetch(logs=logs, start=start, end=end, dropped=0)

    @property
    def entry(self) -> NewCareLog:
        """The one entry sent."""
        ((_token, _baby_uid, entry),) = self.sent
        return entry


@pytest.fixture
def client(nanit_env: Any) -> Any:  # noqa: F811
    """The faked Nanit client, with cameras and side coordinators that work."""
    return nanit_env


@pytest.fixture
def nanit() -> FakeNanit:
    return FakeNanit()


@pytest.fixture(autouse=True)
def _at_ten(freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to(NOW)


@pytest.fixture(autouse=True)
def _no_retry_wait() -> Iterator[None]:
    with patch("custom_components.nanit.coordinator._POLL_RETRY_DELAYS", (0.0, 0.0)):
        yield


@contextmanager
def _real_readers() -> Iterator[None]:
    """Set sign-ins up with the real readers, sensors and calendars, and nothing else."""
    platforms = [Platform.SENSOR, Platform.CALENDAR]
    with (
        patch("custom_components.nanit.hub.NanitCareLogCoordinator", NanitCareLogCoordinator),
        patch("custom_components.nanit.PLATFORMS", platforms),
        patch("custom_components.nanit.READ_ONLY_PLATFORMS", platforms),
    ):
        yield


async def _set_up(
    hass: HomeAssistant,
    client: Any,
    nanit: FakeNanit,
    *,
    babies: tuple[Baby, ...] = (BABY,),
    email: str = MOCK_EMAIL,
    **options: Any,
) -> MockConfigEntry:
    client.async_get_babies.return_value = list(babies)
    client.async_get_calendar_result = AsyncMock(side_effect=nanit.read)
    client.async_get_calendar_details = AsyncMock(
        side_effect=AssertionError("notes are only read when shown")
    )
    client.async_get_access_token = AsyncMock(return_value=TOKEN)
    client.async_add_care_log = AsyncMock(side_effect=nanit.add)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**mock_entry_data_v2(), "email": email},
        options=options,
        version=2,
        minor_version=3,
        unique_id=email,
    )
    entry.add_to_hass(hass)
    with _real_readers():
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


def _calendar_of(hass: HomeAssistant, entry: MockConfigEntry, baby: Baby = BABY) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(
        "calendar", DOMAIN, care_log_calendar_id(entry.entry_id, baby.uid)
    )
    assert entity_id is not None
    return entity_id


def _reader(entry: MockConfigEntry, baby: Baby = BABY) -> NanitCareLogCoordinator:
    reader: NanitCareLogCoordinator = entry.runtime_data.hub.care_log_coordinators[baby.uid]
    return reader


async def _call(
    hass: HomeAssistant, action: str, calendar: str, context: Context | None = None, **data: Any
) -> None:
    await hass.services.async_call(
        DOMAIN, action, {"calendar": calendar, **data}, blocking=True, context=context
    )


async def _wet_diaper(hass: HomeAssistant, calendar: str, **data: Any) -> None:
    await _call(hass, "add_diaper_change", calendar, kind="pee", **data)


def _state(hass: HomeAssistant, entry: MockConfigEntry, key: str, baby: Baby = BABY) -> State:
    """A care sensor's state."""
    unique_id = care_log_calendar_id(entry.entry_id, baby.uid).removesuffix("care_log_calendar")
    entity_id = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, unique_id + key)
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None
    return state


def _had(kind: str, ago: timedelta, uid: str = "old1", **fields: Any) -> CareLog:
    """An entry logged in the app, so many hours ago."""
    return CareLog(
        uid=uid,
        log_type=kind,
        timestamp=(NOW - ago).timestamp(),
        baby_uid=BABY_MARKER,
        **fields,
    )


# Each kind once, so that every sensor is registered enabled.
def _ordinary_day() -> list[CareLog]:
    return [
        _had("diaper_change", timedelta(hours=3), "old1", change_type="poo"),
        _had("bottle_feed", timedelta(hours=2), "old2", feed_amount_ml=100.0),
        _had("pumping", timedelta(days=3), "old3", left_amount_ml=30.0, duration_s=600.0),
    ]


# ---------------------------------------------------------------------------
# What is sent
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("action", "data", "expected"),
    [
        ("add_diaper_change", {"kind": "pee"}, NewDiaperChange(time=NOW_S, change_type="pee")),
        (
            "add_diaper_change",
            {"kind": "dry", "time": "2026-11-20 09:30:00", "note": "  all good "},
            NewDiaperChange(time=NOW_S - 1800, change_type="dry", comment="all good"),
        ),
        (
            "add_bottle_feed",
            {"amount": 120, "unit": "ml"},
            NewBottleFeed(time=NOW_S, amount_ml=120.0),
        ),
        (
            "add_bottle_feed",
            {
                "amount": "4",
                "unit": "fl_oz",
                "time": "2026-11-20 09:30:00",
                "note": "took it slowly",
            },
            NewBottleFeed(time=NOW_S - 1800, amount_ml=118.29, comment="took it slowly"),
        ),
        (
            "add_nursing",
            {"left_minutes": 8, "right_minutes": 6, "note": "sleepy"},
            NewNursing(
                time=NOW_S - 14 * 60, left_duration_s=480, right_duration_s=360, comment="sleepy"
            ),
        ),
        (
            "add_nursing",
            {"right_minutes": 6.51, "start": "2026-11-20T09:00:00"},
            NewNursing(time=NOW_S - 3600, left_duration_s=0, right_duration_s=391),
        ),
        (
            "add_pumping",
            {"left_amount": 2, "right_amount": 1.5, "unit": "fl_oz", "minutes": 15},
            NewPumping(
                time=NOW_S - 900, left_amount_ml=59.15, right_amount_ml=44.36, duration_s=900
            ),
        ),
        (
            "add_pumping",
            {
                "left_amount": 60,
                "unit": "ml",
                "minutes": 0,
                "start": "2026-11-20T09:20:00",
                "note": "new flange",
            },
            NewPumping(
                time=NOW_S - 2400,
                left_amount_ml=60.0,
                right_amount_ml=0.0,
                duration_s=0,
                comment="new flange",
            ),
        ),
    ],
)
async def test_an_action_sends_one_entry(
    hass: HomeAssistant,
    client: Any,
    nanit: FakeNanit,
    action: str,
    data: dict[str, Any],
    expected: NewCareLog,
) -> None:
    entry = await _set_up(hass, client, nanit)

    await _call(hass, action, _calendar_of(hass, entry), **data)

    assert nanit.sent == [(TOKEN, BABY_MARKER, expected)]


async def test_now_is_cut_to_whole_seconds(
    hass: HomeAssistant, client: Any, nanit: FakeNanit, freezer: FrozenDateTimeFactory
) -> None:
    """Rounded up, it would lie in the future."""
    entry = await _set_up(hass, client, nanit)
    freezer.move_to(NOW + timedelta(seconds=0.9))

    await _wet_diaper(hass, _calendar_of(hass, entry))

    assert nanit.entry.time == NOW_S


@pytest.mark.parametrize(
    ("now", "given", "expected"),
    [
        # With an offset: taken as given.
        ("2026-11-20T18:00:00+00:00", "2026-11-20T17:00:00+01:00", "2026-11-20T16:00:00+00:00"),
        ("2026-11-20T18:00:00+00:00", "2026-11-20T09:00:00.900", "2026-11-20T17:00:00+00:00"),
        # Up to this very moment.
        ("2026-11-20T18:00:00+00:00", "2026-11-20T10:00:00", "2026-11-20T18:00:00+00:00"),
        ("2026-11-20T18:00:00+00:00", "2014-01-01T00:00:00+00:00", "2014-01-01T00:00:00+00:00"),
        # 01:30 happens twice when the clocks go back: the first one, unless
        # the offset says otherwise.
        ("2026-11-01T18:00:00+00:00", "2026-11-01T01:30:00", "2026-11-01T08:30:00+00:00"),
        ("2026-11-01T18:00:00+00:00", "2026-11-01T01:30:00-08:00", "2026-11-01T09:30:00+00:00"),
        # The hour after the clocks went forward.
        ("2026-03-08T18:00:00+00:00", "2026-03-08T03:30:00", "2026-03-08T10:30:00+00:00"),
    ],
)
async def test_a_time_given(
    hass: HomeAssistant,
    client: Any,
    nanit: FakeNanit,
    freezer: FrozenDateTimeFactory,
    now: str,
    given: str,
    expected: str,
) -> None:
    freezer.move_to(now)
    entry = await _set_up(hass, client, nanit)

    await _wet_diaper(hass, _calendar_of(hass, entry), time=given)

    assert nanit.entry.time == int(datetime.fromisoformat(expected).timestamp())


@pytest.mark.parametrize(
    ("action", "data", "key"),
    [
        ("add_diaper_change", {"time": "2026-11-20T10:00:01"}, "care_log_add_time"),
        ("add_diaper_change", {"time": "2013-12-31T23:59:59+00:00"}, "care_log_add_time"),
        ("add_diaper_change", {"time": "0001-01-01T00:00:00+14:00"}, "care_log_add_time"),
        ("add_diaper_change", {"time": "9999-12-31T23:59:59-12:00"}, "care_log_add_time"),
        ("add_diaper_change", {"time": "2026-03-08T02:30:00"}, "care_log_add_time_skipped"),
        ("add_bottle_feed", {"amount": 0, "unit": "ml"}, "care_log_add_amount"),
        ("add_bottle_feed", {"amount": 0.004, "unit": "ml"}, "care_log_add_amount"),
        ("add_bottle_feed", {"amount": -1, "unit": "ml"}, "care_log_add_amount"),
        ("add_bottle_feed", {"amount": 1000.01, "unit": "ml"}, "care_log_add_amount"),
        ("add_bottle_feed", {"amount": 120, "unit": "fl_oz"}, "care_log_add_amount"),
        ("add_bottle_feed", {"amount": "nan", "unit": "ml"}, "care_log_add_amount"),
        ("add_bottle_feed", {"amount": "inf", "unit": "ml"}, "care_log_add_amount"),
        ("add_nursing", {}, "care_log_add_no_minutes"),
        ("add_nursing", {"left_minutes": 0.008}, "care_log_add_no_minutes"),
        (
            "add_nursing",
            {"left_minutes": 8, "right_minutes": 6, "start": "2026-11-20T09:46:01"},
            "care_log_add_not_ended",
        ),
        (
            "add_nursing",
            {"left_minutes": 1, "start": "2026-11-20T09:59:00.500"},
            "care_log_add_not_ended",
        ),
        ("add_pumping", {"unit": "ml", "minutes": 10}, "care_log_add_amount"),
        (
            "add_pumping",
            {"left_amount": 60, "right_amount": 1001, "unit": "ml", "minutes": 10},
            "care_log_add_amount",
        ),
        (
            "add_pumping",
            {"left_amount": 60, "unit": "ml", "minutes": 10, "start": "2026-11-20T09:50:01"},
            "care_log_add_not_ended",
        ),
        ("add_diaper_change", {"note": "x" * 501}, "care_log_add_note"),
    ],
)
async def test_a_value_that_can_not_be_right_sends_nothing(
    hass: HomeAssistant,
    client: Any,
    nanit: FakeNanit,
    action: str,
    data: dict[str, Any],
    key: str,
) -> None:
    entry = await _set_up(hass, client, nanit)
    if action == "add_diaper_change":
        data = {"kind": "pee", **data}

    with pytest.raises(ServiceValidationError) as err:
        await _call(hass, action, _calendar_of(hass, entry), **data)

    assert err.value.translation_key == key
    assert nanit.sent == []
    client.async_get_access_token.assert_not_awaited()


@pytest.mark.parametrize(
    ("action", "data"),
    [
        ("add_diaper_change", {}),
        ("add_diaper_change", {"kind": "wet"}),
        ("add_diaper_change", {"kind": "pee", "time": "yesterday"}),
        ("add_diaper_change", {"kind": "pee", "colour": "green"}),
        ("add_diaper_change", {"kind": "pee", "note": ["a", "b"]}),
        ("add_bottle_feed", {"amount": 4}),
        ("add_bottle_feed", {"amount": 4, "unit": "oz"}),
        ("add_bottle_feed", {"amount": "some", "unit": "ml"}),
        ("add_bottle_feed", {"amount": True, "unit": "ml"}),
        ("add_bottle_feed", {"amount": 10**400, "unit": "ml"}),
        ("add_bottle_feed", {"amount": None, "unit": "ml"}),
        ("add_nursing", {"left_minutes": True}),
        ("add_nursing", {"left_minutes": 181}),
        ("add_nursing", {"left_minutes": -1}),
        ("add_nursing", {"left_minutes": "nan"}),
        ("add_pumping", {"left_amount": 60, "unit": "ml"}),
        ("add_pumping", {"left_amount": 60, "unit": "ml", "minutes": 181}),
    ],
)
async def test_a_field_missing_unknown_or_of_the_wrong_kind_sends_nothing(
    hass: HomeAssistant,
    client: Any,
    nanit: FakeNanit,
    action: str,
    data: dict[str, Any],
) -> None:
    entry = await _set_up(hass, client, nanit)

    with pytest.raises(vol.Invalid):
        await _call(hass, action, _calendar_of(hass, entry), **data)

    assert nanit.sent == []


@pytest.mark.parametrize(
    ("note", "sent"),
    [
        ("", SOURCE_NOTE),
        ("  ", SOURCE_NOTE),
        ("spit up a bit", f"spit up a bit · {SOURCE_NOTE}"),
        ("x" * (497 - len(SOURCE_NOTE)), "x" * (497 - len(SOURCE_NOTE)) + f" · {SOURCE_NOTE}"),
    ],
)
async def test_the_option_says_in_the_note_where_the_entry_came_from(
    hass: HomeAssistant, client: Any, nanit: FakeNanit, note: str, sent: str
) -> None:
    entry = await _set_up(hass, client, nanit, **{CONF_CARE_LOG_SOURCE_NOTE: True})

    await _wet_diaper(hass, _calendar_of(hass, entry), note=note)

    assert nanit.entry.comment == sent
    assert len(sent) <= 500


async def test_a_note_the_option_makes_too_long_is_refused_not_cut(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    entry = await _set_up(hass, client, nanit, **{CONF_CARE_LOG_SOURCE_NOTE: True})

    with pytest.raises(ServiceValidationError) as err:
        await _wet_diaper(hass, _calendar_of(hass, entry), note="x" * (498 - len(SOURCE_NOTE)))

    assert err.value.translation_key == "care_log_add_note"
    assert nanit.sent == []


# ---------------------------------------------------------------------------
# Whose Care Logs, and who may add to them
# ---------------------------------------------------------------------------


async def test_the_entry_goes_to_the_named_calendars_baby_and_sign_in(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    """Two sign-ins that see the same babies: only the named one sends and shows it.

    It sends with its own client and its own token. Neither the first sign-in
    nor the first baby on its list is the one meant.
    """
    nanit.logs = _ordinary_day()
    first = await _set_up(hass, client, nanit, babies=(BABY, OTHER_BABY))
    second = await _set_up(
        hass, client, nanit, babies=(OTHER_BABY, BABY), email="other@example.com"
    )

    others = MagicMock(
        async_get_access_token=AsyncMock(return_value="second_token"),
        async_add_care_log=AsyncMock(side_effect=nanit.add),
        async_get_calendar_result=AsyncMock(side_effect=nanit.read),
    )
    with patch.object(second.runtime_data.hub, "_client", others):
        await _wet_diaper(hass, _calendar_of(hass, second))
        await hass.async_block_till_done(wait_background_tasks=True)

    assert [sent[:2] for sent in nanit.sent] == [("second_token", BABY_MARKER)]
    client.async_get_access_token.assert_not_awaited()
    client.async_add_care_log.assert_not_awaited()
    assert _reader(second).writes == 1
    assert _state(hass, second, "last_diaper_change").state == NOW.isoformat()
    for other in (_reader(second, OTHER_BABY), _reader(first), _reader(first, OTHER_BABY)):
        assert other.writes == 0
    assert _state(hass, first, "last_diaper_change").state != NOW.isoformat()


async def test_a_calendar_that_is_not_nanits_is_refused(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    await _set_up(hass, client, nanit)
    other = er.async_get(hass).async_get_or_create("calendar", "local_calendar", "family")

    for calendar in (other.entity_id, "calendar.no_such"):
        with pytest.raises(ServiceValidationError) as err:
            await _wet_diaper(hass, calendar)
        assert err.value.translation_key == "care_log_add_not_a_calendar"
    for wrong in ("sensor.nursery_last_diaper_change", "all", ["calendar.a", "calendar.b"]):
        with pytest.raises(vol.Invalid):
            await hass.services.async_call(
                DOMAIN, "add_diaper_change", {"calendar": wrong, "kind": "pee"}, blocking=True
            )

    assert nanit.sent == []


async def test_a_disabled_calendar_is_refused_not_skipped(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    entry = await _set_up(hass, client, nanit)
    calendar = _calendar_of(hass, entry)
    er.async_get(hass).async_update_entity(calendar, disabled_by=er.RegistryEntryDisabler.USER)

    with pytest.raises(ServiceValidationError) as err:
        await _wet_diaper(hass, calendar)

    assert err.value.translation_key == "care_log_add_calendar_disabled"
    assert nanit.sent == []


async def test_a_sign_in_that_is_not_loaded_is_refused(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    """The action itself stays, so that an automation gets this error, not a missing action."""
    entry = await _set_up(hass, client, nanit)
    calendar = _calendar_of(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)

    with pytest.raises(HomeAssistantError) as err:
        await _wet_diaper(hass, calendar)

    assert err.value.translation_key == "care_log_add_not_loaded"
    assert nanit.sent == []


async def test_a_baby_no_longer_on_the_account_is_refused(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    entry = await _set_up(hass, client, nanit)
    gone = er.async_get(hass).async_get_or_create(
        "calendar",
        DOMAIN,
        care_log_calendar_id(entry.entry_id, OTHER_BABY.uid),
        config_entry=entry,
    )

    with pytest.raises(HomeAssistantError) as err:
        await _wet_diaper(hass, gone.entity_id)

    assert err.value.translation_key == "care_log_add_not_loaded"
    assert nanit.sent == []


async def test_read_only_mode_refuses_and_sends_nothing(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    entry = await _set_up(hass, client, nanit, **{CONF_READ_ONLY: True})

    with pytest.raises(ServiceValidationError) as err:
        await _wet_diaper(hass, _calendar_of(hass, entry))

    assert err.value.translation_key == "care_log_add_read_only"
    assert nanit.sent == []
    client.async_get_access_token.assert_not_awaited()


async def test_only_someone_who_may_control_the_calendar_can_add(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    entry = await _set_up(hass, client, nanit)
    calendar = _calendar_of(hass, entry)
    user = MockUser(groups=[]).add_to_hass(hass)
    user.mock_policy({"entities": {"entity_ids": {calendar: {POLICY_READ: True}}}})

    with pytest.raises(Unauthorized):
        await _wet_diaper(hass, calendar, context=Context(user_id=user.id))
    with pytest.raises(UnknownUser):
        await _wet_diaper(hass, calendar, context=Context(user_id="nobody"))
    assert nanit.sent == []

    user.mock_policy({"entities": {"entity_ids": {calendar: True}}})
    await _wet_diaper(hass, calendar, context=Context(user_id=user.id))
    assert len(nanit.sent) == 1


async def test_a_deactivated_user_cannot_add(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    """Deactivating an account leaves its groups, and so its permissions, in place."""
    entry = await _set_up(hass, client, nanit)
    calendar = _calendar_of(hass, entry)
    admins = await hass.auth.async_get_group(GROUP_ID_ADMIN)
    user = MockUser(groups=[admins]).add_to_hass(hass)
    await hass.auth.async_deactivate_user(user)
    assert user.permissions.check_entity(calendar, POLICY_CONTROL)

    with pytest.raises(Unauthorized):
        await _wet_diaper(hass, calendar, context=Context(user_id=user.id))
    assert nanit.sent == []
    client.async_get_access_token.assert_not_awaited()

    await hass.auth.async_activate_user(user)
    await _wet_diaper(hass, calendar, context=Context(user_id=user.id))
    assert len(nanit.sent) == 1


# ---------------------------------------------------------------------------
# What Nanit answers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "key", "may_be_saved"),
    [
        (NanitAuthError("Access token invalid"), "care_log_add_sign_in", False),
        (NanitRequestRefused("Care log entry", 403), "care_log_add_refused", False),
        (NanitRequestRefused("Care log entry", 422), "care_log_add_refused", False),
        (NanitRateLimited("Care log entry", 600), "care_log_add_throttled", False),
        (NanitConnectionError("Care log entry failed: x"), "care_log_add_unclear", True),
    ],
)
async def test_an_entry_not_accepted_ends_in_an_error_after_one_request(
    hass: HomeAssistant,
    client: Any,
    nanit: FakeNanit,
    error: Exception,
    key: str,
    may_be_saved: bool,
) -> None:
    nanit.logs = _ordinary_day()
    entry = await _set_up(hass, client, nanit)
    before = _state(hass, entry, "last_diaper_change").state
    reads = nanit.reads
    nanit.send_error = error

    with pytest.raises(HomeAssistantError) as err:
        await _wet_diaper(hass, _calendar_of(hass, entry))
    await hass.async_block_till_done(wait_background_tasks=True)

    assert err.value.translation_key == key
    # Nothing of the library's error is chained: it could name more.
    assert err.value.__cause__ is None
    assert err.value.__context__ is None
    assert len(nanit.sent) == 1
    client.async_get_access_token.assert_awaited_once()
    # The sensors change only on Nanit's yes, and stay available.
    assert _state(hass, entry, "last_diaper_change").state == before
    assert nanit.reads == reads
    assert _reader(entry).writes == int(may_be_saved)
    assert entry.state is ConfigEntryState.LOADED


async def test_a_refused_entry_changes_nothing_for_reads(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    """An account that may read but not write goes on reading."""
    nanit.logs = _ordinary_day()
    entry = await _set_up(hass, client, nanit)
    nanit.send_error = NanitRequestRefused("Care log entry", 403)

    with pytest.raises(HomeAssistantError):
        await _wet_diaper(hass, _calendar_of(hass, entry))

    reader = _reader(entry)
    assert not reader.requests_held
    assert reader.refusals == 0
    await reader.async_refresh()
    assert reader.last_update_success
    assert _state(hass, entry, "diaper_changes_today").state == "1"


async def test_a_throttled_entry_holds_reads_and_the_next_entry(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    entry = await _set_up(hass, client, nanit)
    nanit.send_error = NanitRateLimited("Care log entry", 600)
    with pytest.raises(HomeAssistantError):
        await _wet_diaper(hass, _calendar_of(hass, entry))
    reads = nanit.reads

    assert _reader(entry).requests_held
    assert _reader(entry).throttled
    await _reader(entry).async_refresh()
    with pytest.raises(HomeAssistantError) as err:
        await _wet_diaper(hass, _calendar_of(hass, entry))

    assert err.value.translation_key == "care_log_add_held"
    assert nanit.reads == reads
    assert len(nanit.sent) == 1


async def test_a_refused_read_lets_entries_through(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    """One press is one request. The reads stay held, and the sensors unavailable."""
    nanit.logs = _ordinary_day()
    entry = await _set_up(hass, client, nanit)
    nanit.read_error = NanitRequestRefused("Calendar fetch", 403)
    await _reader(entry).async_refresh()
    reads = nanit.reads

    await _wet_diaper(hass, _calendar_of(hass, entry))
    await hass.async_block_till_done(wait_background_tasks=True)

    assert len(nanit.sent) == 1
    assert _reader(entry).requests_held
    assert nanit.reads == reads
    assert _state(hass, entry, "last_diaper_change").state == STATE_UNAVAILABLE


@pytest.mark.parametrize("refused_too", [False, True])
async def test_a_throttled_read_holds_entries_for_as_long_as_nanit_asks(
    hass: HomeAssistant,
    client: Any,
    nanit: FakeNanit,
    freezer: FrozenDateTimeFactory,
    refused_too: bool,
) -> None:
    """Also when a refusal arrives during the wait, of a read already on its way."""
    entry = await _set_up(hass, client, nanit)
    reader, calendar = _reader(entry), _calendar_of(hass, entry)
    answers = [asyncio.Event(), asyncio.Event()]

    async def answer(number: int, error: Exception) -> None:
        await answers[number].wait()
        raise error

    reads = [
        asyncio.create_task(reader.async_request(lambda: answer(0, NanitRateLimited("x", 7200)))),
        asyncio.create_task(reader.async_request(lambda: answer(1, NanitRequestRefused("x", 403)))),
    ]
    await asyncio.sleep(0)
    answers[0].set()
    await asyncio.wait(reads[:1])
    freezer.tick(timedelta(seconds=7000))
    if refused_too:
        answers[1].set()
        await asyncio.wait(reads[1:])

    with pytest.raises(HomeAssistantError) as err:
        await _wet_diaper(hass, calendar)
    assert err.value.translation_key == "care_log_add_held"
    assert nanit.sent == []

    # The refusal still holds the reads then, but not an entry.
    freezer.tick(timedelta(seconds=201))
    assert reader.requests_held is refused_too
    await _wet_diaper(hass, calendar)
    assert len(nanit.sent) == 1
    answers[1].set()
    await asyncio.gather(*reads, return_exceptions=True)


async def test_a_throttled_entry_after_a_refused_read_waits_only_as_long_as_nanit_asks(
    hass: HomeAssistant, client: Any, nanit: FakeNanit, freezer: FrozenDateTimeFactory
) -> None:
    """The next entry doesn't wait for the rest of the refused read's hour."""
    entry = await _set_up(hass, client, nanit)
    reader, calendar = _reader(entry), _calendar_of(hass, entry)
    nanit.read_error = NanitRequestRefused("Calendar fetch", 403)
    await reader.async_refresh()
    nanit.send_error = NanitRateLimited("Care log entry", 600)
    with pytest.raises(HomeAssistantError):
        await _wet_diaper(hass, calendar)
    nanit.send_error = None

    freezer.tick(timedelta(seconds=599))
    with pytest.raises(HomeAssistantError) as err:
        await _wet_diaper(hass, calendar)
    assert err.value.translation_key == "care_log_add_held"
    assert len(nanit.sent) == 1

    freezer.tick(timedelta(seconds=2))
    assert reader.requests_held
    await _wet_diaper(hass, calendar)
    assert len(nanit.sent) == 2


@pytest.mark.parametrize("error", [NanitAuthError("expired"), NanitConnectionError("dns")])
async def test_a_failed_renewal_sends_nothing(
    hass: HomeAssistant, client: Any, nanit: FakeNanit, error: Exception
) -> None:
    """Not the same as no answer to the entry: nothing can have been saved."""
    entry = await _set_up(hass, client, nanit)
    client.async_get_access_token.side_effect = error

    with pytest.raises(HomeAssistantError) as err:
        await _wet_diaper(hass, _calendar_of(hass, entry))

    assert err.value.translation_key == "care_log_add_sign_in"
    assert err.value.__context__ is None
    assert nanit.sent == []


# ---------------------------------------------------------------------------
# What changes while the sign-in is renewed, or the entry is on its way
# ---------------------------------------------------------------------------


def _during_renewal(client: Any, change: Callable[[], Awaitable[object]]) -> None:
    """Run ``change`` while the access token is being renewed."""

    async def token() -> str:
        await change()
        return TOKEN

    client.async_get_access_token.side_effect = token


async def test_a_hold_that_begins_during_the_renewal_stops_the_entry(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    entry = await _set_up(hass, client, nanit)

    async def throttled() -> None:
        nanit.read_error = NanitRateLimited("Calendar fetch", 600)
        await _reader(entry).async_refresh()

    _during_renewal(client, throttled)

    with pytest.raises(HomeAssistantError) as err:
        await _wet_diaper(hass, _calendar_of(hass, entry))

    assert err.value.translation_key == "care_log_add_held"
    assert nanit.sent == []


@pytest.mark.parametrize("what", ["unload", "reload", "stopping", "stop"])
async def test_a_reader_gone_by_the_end_of_the_renewal_stops_the_entry(
    hass: HomeAssistant, client: Any, nanit: FakeNanit, what: str
) -> None:
    entry = await _set_up(hass, client, nanit)
    calendar = _calendar_of(hass, entry)

    async def gone() -> None:
        if what == "stopping":
            # The cameras are told to stop first: the reader is still there.
            hass.set_state(CoreState.stopping)
            assert _reader(entry)
        elif what == "stop":
            # As when Home Assistant stops: the hub closes, the entry stays loaded.
            await entry.runtime_data.hub.async_close()
            assert entry.state is ConfigEntryState.LOADED
        elif what == "unload":
            await hass.config_entries.async_unload(entry.entry_id)
        else:
            with _real_readers():
                await hass.config_entries.async_reload(entry.entry_id)
            assert entry.state is ConfigEntryState.LOADED

    _during_renewal(client, gone)

    with pytest.raises(HomeAssistantError) as err:
        await _wet_diaper(hass, calendar)

    assert err.value.translation_key == "care_log_add_not_loaded"
    assert nanit.sent == []


@pytest.mark.parametrize("how", ["taken away", "deactivated", "removed"])
async def test_a_permission_gone_by_the_end_of_the_renewal_stops_the_entry(
    hass: HomeAssistant, client: Any, nanit: FakeNanit, how: str
) -> None:
    entry = await _set_up(hass, client, nanit)
    calendar = _calendar_of(hass, entry)
    admins = await hass.auth.async_get_group(GROUP_ID_ADMIN)
    user = MockUser(groups=[admins]).add_to_hass(hass)

    async def gone() -> None:
        if how == "removed":
            await hass.auth.async_remove_user(user)
        elif how == "deactivated":
            await hass.auth.async_deactivate_user(user)
        else:
            user.mock_policy({"entities": {"entity_ids": {calendar: {POLICY_READ: True}}}})

    _during_renewal(client, gone)

    with pytest.raises(UnknownUser if how == "removed" else Unauthorized):
        await _wet_diaper(hass, calendar, context=Context(user_id=user.id))

    assert nanit.sent == []


@pytest.mark.parametrize("renewed", [True, False])
async def test_giving_up_does_not_stop_a_renewal_halfway(
    hass: HomeAssistant,
    client: Any,
    nanit: FakeNanit,
    caplog: pytest.LogCaptureFixture,
    renewed: bool,
) -> None:
    """Nanit may have replaced the old sign-in already: the new one must be saved.

    A renewal that fails with nobody waiting any more is not logged as an
    error nobody handled, with what Nanit said.
    """
    answered = asyncio.Event()

    async def refresh(_access: str, _refresh: str) -> dict[str, str]:
        await answered.wait()
        if not renewed:
            raise NanitAuthError(TOKEN)
        return {"access_token": "new_access", "refresh_token": "new_refresh"}

    client.token_manager = TokenManager(
        MagicMock(async_refresh_token=refresh), "old_access", "old_refresh"
    )
    entry = await _set_up(hass, client, nanit)
    client.token_manager.reject("old_access")
    client.async_get_access_token.side_effect = client.token_manager.async_get_access_token
    action = hass.async_create_task(_wet_diaper(hass, _calendar_of(hass, entry)))
    await asyncio.sleep(0)
    action.cancel()
    with pytest.raises(asyncio.CancelledError):
        await action

    answered.set()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert (entry.data[CONF_REFRESH_TOKEN] == "new_refresh") is renewed
    assert nanit.sent == []
    gc.collect()
    await asyncio.sleep(0)
    assert "never retrieved" not in caplog.text
    assert TOKEN not in caplog.text


async def test_read_only_mode_turned_on_during_the_renewal_stops_the_entry(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    entry = await _set_up(hass, client, nanit)

    async def read_only() -> None:
        with patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)):
            hass.config_entries.async_update_entry(entry, options={CONF_READ_ONLY: True})
            await asyncio.sleep(0)

    _during_renewal(client, read_only)

    with pytest.raises(ServiceValidationError) as err:
        await _wet_diaper(hass, _calendar_of(hass, entry))

    assert err.value.translation_key == "care_log_add_read_only"
    assert nanit.sent == []


async def _on_its_way(
    hass: HomeAssistant, entry: MockConfigEntry, nanit: FakeNanit
) -> tuple[asyncio.Task[None], asyncio.Event]:
    """Add an entry, and return once it is sent, with what lets Nanit take and answer it."""
    sent, answer = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        sent.set()
        await answer.wait()

    nanit.on_send = hold
    action = asyncio.create_task(_wet_diaper(hass, _calendar_of(hass, entry)))
    await sent.wait()
    return action, answer


async def _until_it_waits(
    reader: NanitCareLogCoordinator, change: Coroutine[Any, Any, bool], *, give_up: bool = False
) -> asyncio.Task[bool]:
    """Start an unload or a reload, and return once it waits for the entry on its way.

    With ``give_up`` it is cancelled then, and has to go on waiting.
    """
    stopping, stopped = asyncio.Event(), asyncio.Event()
    shutdown = reader.async_shutdown

    async def watched() -> None:
        stopping.set()
        await shutdown()
        stopped.set()

    with patch.object(reader, "async_shutdown", watched):
        task = asyncio.create_task(change)
        task.add_done_callback(lambda _task: stopping.set())
        await stopping.wait()
    if give_up:
        task.cancel()
        await asyncio.sleep(0)
    assert not task.done(), task
    assert not stopped.is_set()
    return task


@pytest.mark.parametrize("accepted", [True, False])
async def test_an_unload_while_the_entry_is_on_its_way(
    hass: HomeAssistant, client: Any, nanit: FakeNanit, accepted: bool
) -> None:
    """The answer is still reported, and the reader that is gone asks nothing more."""
    entry = await _set_up(hass, client, nanit)
    reads = nanit.reads
    action, answer = await _on_its_way(hass, entry, nanit)
    if not accepted:
        nanit.send_error = NanitConnectionError("cut")

    unload = await _until_it_waits(_reader(entry), hass.config_entries.async_unload(entry.entry_id))
    answer.set()

    if accepted:
        await action
    else:
        with pytest.raises(HomeAssistantError) as err:
            await action
        assert err.value.translation_key == "care_log_add_unclear"
    assert await unload
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(nanit.sent) == 1
    assert nanit.reads == reads


@pytest.mark.parametrize("given_up", [False, True])
async def test_a_reload_waits_for_an_entry_on_its_way(
    hass: HomeAssistant, client: Any, nanit: FakeNanit, given_up: bool
) -> None:
    """The new reader's first read, and the new calendar's, must not come before it.

    Not even when whoever asked for the reload gives up on it: Home Assistant
    can't finish an unload cut short, nor start another.
    """
    nanit.logs = _ordinary_day()
    entry = await _set_up(hass, client, nanit)
    action, answer = await _on_its_way(hass, entry, nanit)

    with _real_readers():
        reload = await _until_it_waits(
            _reader(entry), hass.config_entries.async_reload(entry.entry_id), give_up=given_up
        )
        assert nanit.reads == 1
        answer.set()
        await action
        assert await reload
        await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.state is ConfigEntryState.LOADED
    assert nanit.reads == 2
    assert _state(hass, entry, "diaper_changes_today").state == "2"


async def test_a_reload_given_up_still_closes_the_sign_in(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    """The client may be waiting for a token renewal an action began."""
    entry = await _set_up(hass, client, nanit)
    closing, renewed = asyncio.Event(), asyncio.Event()

    async def close() -> None:
        closing.set()
        await renewed.wait()

    client.async_close.side_effect = close
    reload = asyncio.create_task(hass.config_entries.async_reload(entry.entry_id))
    await closing.wait()

    reload.cancel()
    await asyncio.sleep(0)
    assert not reload.done()
    renewed.set()

    assert await reload
    assert entry.state is ConfigEntryState.LOADED


async def test_a_reload_that_waits_ends_when_home_assistant_stops(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    """Without setting the sign-in up again, and without holding up the stop."""
    entry = await _set_up(hass, client, nanit)
    action, answer = await _on_its_way(hass, entry, nanit)
    with _real_readers():
        reload = await _until_it_waits(
            _reader(entry), hass.config_entries.async_reload(entry.entry_id)
        )

        hass.set_state(CoreState.stopping)
        reload.cancel()
        with pytest.raises(asyncio.CancelledError):
            await reload
        async with asyncio.timeout(1):
            await hass.async_block_till_done()
        answer.set()
        await action
        await hass.async_block_till_done(wait_background_tasks=True)

    assert nanit.reads == 1


@pytest.mark.parametrize("closed", [False, True])
async def test_an_entry_on_its_way_while_home_assistant_stops(
    hass: HomeAssistant, client: Any, nanit: FakeNanit, closed: bool
) -> None:
    """No read follows it, and closing the sign-in doesn't wait for it."""
    entry = await _set_up(hass, client, nanit)
    action, answer = await _on_its_way(hass, entry, nanit)

    hass.set_state(CoreState.stopping)
    if closed:
        await entry.runtime_data.hub.async_close()
    answer.set()
    await action
    await hass.async_block_till_done(wait_background_tasks=True)

    assert nanit.reads == 1


async def test_a_cancelled_action_counts_as_an_entry_that_may_be_saved(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    """An automation restarted meanwhile stops waiting, but Nanit may have the entry."""
    entry = await _set_up(hass, client, nanit)
    action, _answer = await _on_its_way(hass, entry, nanit)
    action.cancel()
    with pytest.raises(asyncio.CancelledError):
        await action

    assert _reader(entry).writes == 1
    # Nor does an unload wait for it any more.
    assert await hass.config_entries.async_unload(entry.entry_id)


# ---------------------------------------------------------------------------
# The sensors change at once
# ---------------------------------------------------------------------------


async def _settled_reads(hass: HomeAssistant, nanit: FakeNanit) -> int:
    await hass.async_block_till_done(wait_background_tasks=True)
    return nanit.reads


async def test_the_sensors_show_the_entry_before_any_read(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    nanit.logs = _ordinary_day()
    entry = await _set_up(hass, client, nanit)
    assert _state(hass, entry, "diaper_changes_today").state == "1"
    gate = asyncio.Event()
    nanit.on_read = gate.wait

    await _wet_diaper(hass, _calendar_of(hass, entry))

    # The action ended while the early read is still waiting for its answer.
    last = _state(hass, entry, "last_diaper_change")
    assert last.state == NOW.isoformat()
    assert last.attributes["change_type"] == "pee"
    assert _state(hass, entry, "diaper_changes_today").state == "2"
    # What the reader held from before its range is still there.
    old = _state(hass, entry, "last_pumping").state
    assert old == (NOW - timedelta(days=3)).isoformat()

    gate.set()
    assert await _settled_reads(hass, nanit) == 2
    assert _state(hass, entry, "last_diaper_change").state == NOW.isoformat()
    assert _state(hass, entry, "diaper_changes_today").state == "2"
    assert _state(hass, entry, "last_pumping").state == old


async def test_every_kind_reaches_its_sensors(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    nanit.logs = _ordinary_day()
    entry = await _set_up(hass, client, nanit)
    calendar = _calendar_of(hass, entry)
    # Only the updates made at once: no read brings anything.
    nanit.on_read = asyncio.Event().wait

    await _call(hass, "add_bottle_feed", calendar, amount=4, unit="fl_oz")
    assert _state(hass, entry, "last_feeding").attributes["amount_ml"] == 118.3
    assert _state(hass, entry, "feedings_today").state == "2"

    await _call(hass, "add_nursing", calendar, left_minutes=8, start="2026-11-20T09:50:00")
    assert _state(hass, entry, "nursing_time_today").state == "8.0"
    # The bottle is newer.
    assert _state(hass, entry, "last_feeding").attributes["feeding_type"] == "bottle"

    await _call(hass, "add_pumping", calendar, left_amount=60, unit="ml", minutes=15)
    assert _state(hass, entry, "last_pumping").state == (NOW - timedelta(minutes=15)).isoformat()


@pytest.mark.parametrize(
    ("time", "kept", "today"),
    [
        # Older than the newest one, but today's.
        ("2026-11-20T06:00:00", True, "2"),
        # Yesterday, inside the last 24 hours.
        ("2026-11-19T10:00:00", True, "1"),
        # Older than what a read asks for: later reads could not see it deleted.
        ("2026-11-19T09:59:59", False, "1"),
    ],
)
async def test_an_entry_from_earlier(
    hass: HomeAssistant,
    client: Any,
    nanit: FakeNanit,
    time: str,
    kept: bool,
    today: str,
) -> None:
    nanit.logs = _ordinary_day()
    entry = await _set_up(hass, client, nanit)
    held = {log.uid for log in _reader(entry).data.entries}
    before = _state(hass, entry, "last_diaper_change").state
    nanit.on_read = asyncio.Event().wait

    await _wet_diaper(hass, _calendar_of(hass, entry), time=time)

    assert _state(hass, entry, "last_diaper_change").state == before
    assert _state(hass, entry, "diaper_changes_today").state == today
    added = {log.uid for log in _reader(entry).data.entries} - held
    assert added == ({"new1"} if kept else set())


async def test_an_answer_without_a_usable_entry_waits_for_the_early_read(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    nanit.logs = _ordinary_day()
    entry = await _set_up(hass, client, nanit)
    nanit.usable_answer = False
    gate = asyncio.Event()
    nanit.on_read = gate.wait

    await _wet_diaper(hass, _calendar_of(hass, entry))
    assert _state(hass, entry, "diaper_changes_today").state == "1"

    gate.set()
    await _settled_reads(hass, nanit)
    assert _state(hass, entry, "diaper_changes_today").state == "2"


async def test_sensors_that_are_unavailable_stay_so_until_a_read(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    nanit.logs = _ordinary_day()
    entry = await _set_up(hass, client, nanit)
    nanit.read_error = NanitConnectionError("down")
    await _reader(entry).async_refresh()
    assert _state(hass, entry, "last_diaper_change").state == STATE_UNAVAILABLE
    gate = asyncio.Event()
    nanit.on_read = gate.wait

    await _wet_diaper(hass, _calendar_of(hass, entry))
    assert _state(hass, entry, "last_diaper_change").state == STATE_UNAVAILABLE

    nanit.read_error = None
    gate.set()
    await _settled_reads(hass, nanit)
    assert _state(hass, entry, "last_diaper_change").state == NOW.isoformat()


async def test_a_reader_whose_first_read_failed_is_left_to_its_next_one(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    nanit.read_error = NanitConnectionError("down")
    entry = await _set_up(hass, client, nanit)
    assert _reader(entry).data is None

    await _wet_diaper(hass, _calendar_of(hass, entry))
    await _settled_reads(hass, nanit)

    assert len(nanit.sent) == 1
    assert _reader(entry).data is None


async def test_an_entry_just_after_midnight_starts_the_new_day(
    hass: HomeAssistant, client: Any, nanit: FakeNanit, freezer: FrozenDateTimeFactory
) -> None:
    """The last read was before midnight, so its day is over."""
    freezer.move_to("2026-11-21T07:59:00+00:00")  # 23:59 local
    nanit.logs = [
        dataclasses.replace(log, timestamp=log.timestamp + 13 * 3600) for log in _ordinary_day()
    ]
    entry = await _set_up(hass, client, nanit)
    assert _state(hass, entry, "diaper_changes_today").state == "1"
    freezer.move_to("2026-11-21T08:01:00+00:00")  # 00:01 local
    nanit.on_read = asyncio.Event().wait

    await _wet_diaper(hass, _calendar_of(hass, entry))

    assert _state(hass, entry, "diaper_changes_today").state == "1"
    assert _state(hass, entry, "bottle_volume_today").state == "0"
    assert _reader(entry).data.day_start == dt_util.start_of_local_day()


async def test_a_read_already_under_way_does_not_undo_the_update(
    hass: HomeAssistant, client: Any, nanit: FakeNanit, freezer: FrozenDateTimeFactory
) -> None:
    """Its answer lacks the entry. The read asked for by the entry runs after it."""
    nanit.logs = _ordinary_day()
    entry = await _set_up(hass, client, nanit)
    reader = _reader(entry)
    first_answer, second_answer = asyncio.Event(), asyncio.Event()
    waiting = [first_answer, second_answer]
    nanit.on_read = lambda: waiting.pop(0).wait()
    under_way = hass.async_create_task(reader.async_refresh())
    await asyncio.sleep(0)
    assert nanit.reads == 2

    await _wet_diaper(hass, _calendar_of(hass, entry))
    shown = reader.data
    first_answer.set()
    await under_way

    assert reader.data is shown
    assert reader.last_update_success
    assert _state(hass, entry, "diaper_changes_today").state == "2"

    # Home Assistant runs a refresh asked for during another one 10 seconds on.
    second_answer.set()
    freezer.tick(timedelta(seconds=11))
    async_fire_time_changed(hass)
    assert await _settled_reads(hass, nanit) == 3
    assert reader.data is not shown
    assert _state(hass, entry, "diaper_changes_today").state == "2"


async def test_a_read_whose_answer_is_dropped_leaves_no_gap(
    hass: HomeAssistant, client: Any, nanit: FakeNanit, freezer: FrozenDateTimeFactory
) -> None:
    """An entry it showed as deleted, too old for the next read, doesn't stay."""
    edge = _had("pumping", timedelta(hours=24) - timedelta(seconds=5), "old4", duration_s=60.0)
    nanit.logs = [*_ordinary_day(), edge]
    entry = await _set_up(hass, client, nanit)
    assert _state(hass, entry, "last_pumping").state != (NOW - timedelta(days=3)).isoformat()
    nanit.logs.remove(edge)
    gate = asyncio.Event()
    nanit.on_read = gate.wait
    under_way = hass.async_create_task(_reader(entry).async_refresh())
    await asyncio.sleep(0)

    await _wet_diaper(hass, _calendar_of(hass, entry))
    gate.set()
    await under_way
    freezer.tick(timedelta(seconds=11))
    async_fire_time_changed(hass)
    assert await _settled_reads(hass, nanit) == 3

    assert _state(hass, entry, "last_pumping").state == (NOW - timedelta(days=3)).isoformat()


async def test_a_sensor_that_fails_does_not_fail_the_action(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    """Nanit has the entry: an error would ask for a second one.

    Home Assistant 2025.12 passes a listener's error on, newer ones log it.
    """
    nanit.logs = _ordinary_day()
    entry = await _set_up(hass, client, nanit)
    gate = asyncio.Event()
    nanit.on_read = gate.wait

    with patch.object(_reader(entry), "async_update_listeners", side_effect=RuntimeError):
        await _wet_diaper(hass, _calendar_of(hass, entry))

    gate.set()
    assert await _settled_reads(hass, nanit) == 2
    assert _state(hass, entry, "diaper_changes_today").state == "2"


async def test_an_entry_deleted_in_the_app_goes_with_the_next_read(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    nanit.logs = _ordinary_day()
    entry = await _set_up(hass, client, nanit)
    await _wet_diaper(hass, _calendar_of(hass, entry))
    await _settled_reads(hass, nanit)

    nanit.logs = _ordinary_day()
    await _reader(entry).async_refresh()

    assert _state(hass, entry, "diaper_changes_today").state == "1"
    assert _state(hass, entry, "last_diaper_change").attributes["change_type"] == "poo"


async def test_the_reads_go_on_after_an_entry(
    hass: HomeAssistant, client: Any, nanit: FakeNanit, freezer: FrozenDateTimeFactory
) -> None:
    """One early read, then one every five minutes as before."""
    entry = await _set_up(hass, client, nanit)
    await _wet_diaper(hass, _calendar_of(hass, entry))
    assert await _settled_reads(hass, nanit) == 2

    for reads in (2, 3):
        freezer.tick(timedelta(seconds=CARE_LOG_POLL_INTERVAL - 5))
        async_fire_time_changed(hass)
        assert await _settled_reads(hass, nanit) == reads
        freezer.tick(timedelta(seconds=6))
        async_fire_time_changed(hass)
        assert await _settled_reads(hass, nanit) == reads + 1


def test_adding_to_a_summary_keeps_what_the_read_left() -> None:
    """Everything but the entries, the newest ones and today: sleep above all."""
    midnight = NOW - timedelta(hours=10)
    first = build_care_log_data(
        _ordinary_day(),
        window_start=(NOW - timedelta(days=7)).timestamp(),
        day_start=midnight,
        previous=None,
    )
    data = build_care_log_data(
        _ordinary_day()[:2],
        window_start=(NOW - timedelta(days=1)).timestamp(),
        day_start=midnight,
        previous=first,
    )
    data = dataclasses.replace(data, needs_seed=True, sleep=SleepSummary(sleep_sessions_today=3))
    added = _had("diaper_change", timedelta(0), "new1", change_type="pee")

    result = add_to_care_log_data(data, added, day_start=midnight)

    changed = {"latest", "today", "entries"}
    for name in (f.name for f in dataclasses.fields(CareLogData)):
        assert (getattr(result, name) == getattr(data, name)) is (name not in changed), name
    assert result.latest == {**data.latest, "diaper_change": added}
    assert result.today == (*data.today, added)
    # The same entry again counts once.
    assert add_to_care_log_data(result, added, day_start=midnight) == result


# ---------------------------------------------------------------------------
# The calendar asks Nanit again
# ---------------------------------------------------------------------------


def _calendar_entity(hass: HomeAssistant, entity_id: str) -> NanitCareLogCalendar:
    entity = hass.data["entity_components"]["calendar"].get_entity(entity_id)
    assert isinstance(entity, NanitCareLogCalendar)
    return entity


async def _shown(hass: HomeAssistant, calendar: str) -> list[str]:
    """The titles of the last 12 hours' events."""
    entity = _calendar_entity(hass, calendar)
    events = await entity.async_get_events(
        hass, NOW - timedelta(hours=12), NOW + timedelta(hours=1)
    )
    return [event.summary for event in events]


@pytest.mark.parametrize("clear_answer", [True, False])
async def test_the_calendar_shows_the_entry_on_its_next_look(
    hass: HomeAssistant, client: Any, nanit: FakeNanit, clear_answer: bool
) -> None:
    """Also when Nanit gave no clear answer: it may have the entry."""
    nanit.logs = _ordinary_day()
    entry = await _set_up(hass, client, nanit)
    calendar = _calendar_of(hass, entry)
    assert await _shown(hass, calendar) == ["Diaper, poo", "Bottle, 100 mL"]
    reads = nanit.reads
    assert await _shown(hass, calendar) == ["Diaper, poo", "Bottle, 100 mL"]
    assert nanit.reads == reads

    if clear_answer:
        await _wet_diaper(hass, calendar)
    else:
        nanit.send_error = NanitConnectionError("cut")
        with pytest.raises(HomeAssistantError):
            await _wet_diaper(hass, calendar)

    assert await _shown(hass, calendar) == ["Diaper, poo", "Bottle, 100 mL", "Diaper, pee"]


async def test_a_refused_entry_leaves_what_the_calendar_kept(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    entry = await _set_up(hass, client, nanit)
    calendar = _calendar_of(hass, entry)
    await _shown(hass, calendar)
    reads = nanit.reads
    nanit.send_error = NanitRateLimited("Care log entry", None)
    with pytest.raises(HomeAssistantError):
        await _wet_diaper(hass, calendar)

    await _shown(hass, calendar)

    assert nanit.reads == reads


async def test_a_calendar_answer_on_its_way_is_shown_but_not_kept_or_shared(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    nanit.logs = _ordinary_day()
    entry = await _set_up(hass, client, nanit)
    calendar = _calendar_of(hass, entry)
    older, sensors, newer = asyncio.Event(), asyncio.Event(), asyncio.Event()
    answers = [older, sensors, newer]
    nanit.on_read = lambda: answers.pop(0).wait()
    before = hass.async_create_task(_shown(hass, calendar))
    await asyncio.sleep(0)
    await _wet_diaper(hass, calendar)
    after = hass.async_create_task(_shown(hass, calendar))
    await asyncio.sleep(0)
    assert answers == []
    sensors.set()

    newer.set()
    assert await after == ["Diaper, poo", "Bottle, 100 mL", "Diaper, pee"]
    # A view that was loading at the tap finishes last, with what Nanit had then.
    older.set()
    assert await before == ["Diaper, poo", "Bottle, 100 mL"]
    # Its older answer is not what is kept: this look asks Nanit nothing.
    assert await _shown(hass, calendar) == ["Diaper, poo", "Bottle, 100 mL", "Diaper, pee"]


async def test_a_calendar_fetch_from_before_the_entry_stops_when_nobody_waits(
    hass: HomeAssistant, client: Any, nanit: FakeNanit
) -> None:
    entry = await _set_up(hass, client, nanit)
    calendar = _calendar_of(hass, entry)
    nanit.on_read = asyncio.Event().wait
    view = hass.async_create_task(_shown(hass, calendar))
    await asyncio.sleep(0)
    (fetch,) = _calendar_entity(hass, calendar)._in_flight.values()
    await _wet_diaper(hass, calendar)
    after = hass.async_create_task(_shown(hass, calendar))
    await asyncio.sleep(0)

    view.cancel()
    for _ in range(5):
        await asyncio.sleep(0)

    assert fetch.cancelled()
    # The fetch for the view that came after it goes on.
    (newer,) = _calendar_entity(hass, calendar)._in_flight.values()
    assert not newer.done()
    after.cancel()
    with pytest.raises(asyncio.CancelledError):
        await after


# ---------------------------------------------------------------------------
# Nothing personal is written down, and the texts are all there
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        None,
        # The library's own texts are fixed; nothing of an error's may get out all the same.
        NanitAuthError(f"{NOTE_MARKER} {BABY_MARKER} {TOKEN}"),
        NanitRequestRefused(f"{NOTE_MARKER} {BABY_MARKER} {TOKEN}", 422),
        NanitConnectionError(f"{NOTE_MARKER} {BABY_MARKER} {TOKEN}"),
    ],
)
async def test_no_note_uid_or_token_is_written_anywhere(
    hass: HomeAssistant,
    client: Any,
    nanit: FakeNanit,
    caplog: pytest.LogCaptureFixture,
    error: Exception | None,
) -> None:
    entry = await _set_up(hass, client, nanit)
    calendar = _calendar_of(hass, entry)
    caplog.clear()
    nanit.send_error = error
    shown = ""
    # Home Assistant's own debug line shows an action's data: that is its
    # choice, and the README says so. Everything else is checked.
    with caplog.at_level(logging.DEBUG):
        logging.getLogger("homeassistant.core").setLevel(logging.INFO)
        try:
            await _wet_diaper(hass, calendar, note=NOTE_MARKER)
        except HomeAssistantError as err:
            shown = str(err)
        await hass.async_block_till_done(wait_background_tasks=True)
    logging.getLogger("homeassistant.core").setLevel(logging.NOTSET)

    diagnostics = json.dumps(await async_get_config_entry_diagnostics(hass, entry), default=str)
    states = " ".join(f"{state.state} {state.attributes}" for state in hass.states.async_all())
    assert nanit.entry.comment == NOTE_MARKER
    if type(error) is NanitConnectionError:  # a refusal is one too
        assert "Care log entry sent, no clear answer" in caplog.text
    for text in (caplog.text, shown, diagnostics, states):
        for marker in (NOTE_MARKER, BABY_MARKER, TOKEN):
            assert marker not in text


def test_every_action_and_field_is_described() -> None:
    texts = json.loads((FOLDER / "strings.json").read_text(encoding="utf-8"))
    icons = json.loads((FOLDER / "icons.json").read_text(encoding="utf-8"))["services"]
    forms = yaml.safe_load((FOLDER / "services.yaml").read_text(encoding="utf-8"))
    assert set(icons) == set(texts["services"]) == set(ACTIONS) == set(forms) - {"reset_stream"}
    for action, (_build, schema) in ACTIONS.items():
        fields = {str(key): key for key in schema.schema}
        form = forms[action]["fields"]
        assert set(fields) == set(form) == set(texts["services"][action]["fields"])
        for name, key in fields.items():
            # The form asks for exactly what the schema does.
            assert form[name].get("required", False) is isinstance(key, vol.Required), name
            chosen = form[name]["selector"].get("select")
            if chosen is not None:
                labels = texts["selector"][chosen["translation_key"]]["options"]
                assert set(labels) == set(chosen["options"]) == set(schema.schema[key].container)


def test_every_error_has_its_text() -> None:
    texts = json.loads((FOLDER / "strings.json").read_text(encoding="utf-8"))["exceptions"]
    source = (FOLDER / "services.py").read_text(encoding="utf-8")
    keys = {key for key in texts if key.startswith("care_log_add_")}
    used = {part.split('"')[0] for part in source.split('"care_log_add_')[1:]}
    assert {f"care_log_add_{key}" for key in used} == keys
    # An error says whether anything was saved, or what to do to find out.
    for key in keys:
        message = texts[key]["message"]
        assert any(
            said in message
            for said in ("Nothing was sent", "not saved", "may have saved", "can't add")
        ), key
