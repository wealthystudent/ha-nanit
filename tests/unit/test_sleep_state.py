"""Sleep state from the activity timeline: the coordinator, its summary and its sensors."""

from __future__ import annotations

import asyncio
import dataclasses
import importlib
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from aionanit.exceptions import (
    NanitAuthError,
    NanitConnectionError,
    NanitRateLimited,
    NanitRequestRefused,
)
from custom_components.nanit import coordinator as nanit_coordinator
from custom_components.nanit.baby_code import baby_code
from custom_components.nanit.const import (
    ACTIVITY_FEED_GAP,
    ACTIVITY_FEED_MAX_ROWS,
    ACTIVITY_FEED_WINDOW,
    ACTIVITY_LAPSE_FORGIVEN,
    ACTIVITY_PLAN_RECHECK,
    ACTIVITY_PLAN_RECHECK_LAPSED,
    ACTIVITY_POLL_INTERVAL,
    ACTIVITY_RESEED_INTERVAL,
    ACTIVITY_SEED_LIMIT,
    DOMAIN,
)
from custom_components.nanit.coordinator import NanitActivityCoordinator, NanitNetworkCoordinator
from custom_components.nanit.diagnostics import async_get_config_entry_diagnostics
from custom_components.nanit.hub import NanitHub
from custom_components.nanit.sensor import (
    SLEEP_DAY_SENSORS,
    NanitSleepDaySensor,
    NanitSleepStateSensor,
    NanitSleepStateSinceSensor,
)
from custom_components.nanit.sleep_state import (
    SLEEP_STATE_ASLEEP,
    SLEEP_STATE_AWAKE,
    SLEEP_STATE_OUT_OF_BED,
    SleepBlock,
    SleepDay,
    SleepStatus,
    build_sleep_day,
    sleep_state_of,
    sleep_status,
    update_sleep_log,
)

from .conftest import MOCK_BABY_1, MOCK_BABY_2, MOCK_EMAIL, mock_entry_data_v2

_models = importlib.import_module("aionanit.models")
ActivityEvent = _models.ActivityEvent
ActivityFeed = _models.ActivityFeed
Baby = _models.Baby
CareLog = _models.CareLog


def _feed(events: list[Any], rows: int | None = None) -> Any:
    """A /feed answer: these events, from ``rows`` rows (default: one each)."""
    return ActivityFeed(events=events, rows=len(events) if rows is None else rows)


def _event(uid: str, key: str, ts: float, detail: str | None = None) -> Any:
    return ActivityEvent(
        uid=uid, key=key, detail_key=detail or key, timestamp=ts, baby_uid="baby_1"
    )


@pytest.fixture(autouse=True)
def _no_retry_wait() -> Iterator[None]:
    with patch("custom_components.nanit.coordinator._POLL_RETRY_DELAYS", (0.0, 0.0)):
        yield


class _Mono:
    """The loop's monotonic clock here: the (patched) wall clock plus ``offset``.

    It moves at the wall clock's rate but sits far from Unix time, as the real
    one does, so a value from one clock compared with one from the other fails.
    A test moves ``offset`` to model a host clock step.
    """

    def __init__(self) -> None:
        # Far from Unix time, as the real loop clock (seconds since boot) is,
        # so a value from one clock compared with one from the other fails
        # loudly. A whole number, so wall times shift exactly.
        self.offset = -1_000_000_000.0

    def __call__(self, hass: HomeAssistant) -> float:
        return dt_util.utcnow().timestamp() + self.offset


@pytest.fixture(autouse=True)
def _mono() -> Iterator[_Mono]:
    mono = _Mono()
    with (
        patch("custom_components.nanit.coordinator.loop_time", mono),
        patch("custom_components.nanit.hub.loop_time", mono),
    ):
        yield mono


def _entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, data=mock_entry_data_v2(), version=2, unique_id=MOCK_EMAIL
    )
    entry.add_to_hass(hass)
    return entry


class _Plan:
    """The hub's view of the baby's plan: a sleep window the test sets, and the reads."""

    def __init__(self, days: int | None, hass: HomeAssistant) -> None:
        self.days = days
        self._hass = hass
        # The max_age of each read that may ask Nanit (the hub decides).
        self.reads: list[float] = []
        # As if every read were a fresh answer: when one last showed tracking.
        self.tracked_at: float | None = None

    def _answer(self) -> int | None:
        if self.days:
            # On the loop clock, as the real hub stamps it.
            self.tracked_at = nanit_coordinator.loop_time(self._hass)
        return self.days

    def sleep_window_days(self, baby_uid: str) -> int | None:
        assert baby_uid == "baby_1"
        return self._answer()

    async def async_sleep_window_days(self, baby_uid: str, max_age: float) -> int | None:
        assert baby_uid == "baby_1"
        self.reads.append(max_age)
        return self._answer()

    def tracking_seen_at(self, baby_uid: str) -> float | None:
        assert baby_uid == "baby_1"
        return self.tracked_at

    def subscription(self, baby_uid: str) -> tuple[str | None, str | None]:
        assert baby_uid == "baby_1"
        return (None, None) if self.days == 0 else ("active", "INSIGHTS_BASIC")


def _planned(
    hass: HomeAssistant,
    fetch: AsyncMock,
    feed: AsyncMock | None = None,
    days: int | None = None,
) -> tuple[NanitActivityCoordinator, _Plan]:
    plan = _Plan(days, hass)
    hub = MagicMock()
    hub.client.async_get_activity_events = fetch
    hub.client.async_get_activity_feed = feed or AsyncMock(return_value=_feed([]))
    hub.sleep_window_days = plan.sleep_window_days
    hub.async_sleep_window_days = plan.async_sleep_window_days
    hub.subscription = plan.subscription
    hub.tracking_seen_at = plan.tracking_seen_at
    hub.care_log_coordinators = {}
    baby = Baby(uid="baby_1", name="Nursery", camera_uid="cam_1")
    return NanitActivityCoordinator(hass, _entry(hass), hub, baby), plan


def _coordinator(
    hass: HomeAssistant, fetch: AsyncMock, feed: AsyncMock | None = None
) -> NanitActivityCoordinator:
    return _planned(hass, fetch, feed)[0]


# --- the state each event starts --------------------------------------------


@pytest.mark.parametrize(
    ("key", "detail", "expected"),
    [
        ("FELL_ASLEEP", None, SLEEP_STATE_ASLEEP),
        ("PUT_TO_SLEEP", None, SLEEP_STATE_ASLEEP),
        ("VISIT", "VISIT_FELL_ASLEEP", SLEEP_STATE_ASLEEP),
        ("WOKE_UP", None, SLEEP_STATE_AWAKE),
        ("PUT_IN_BED", None, SLEEP_STATE_AWAKE),
        ("VISIT", "VISIT_WOKE_UP", SLEEP_STATE_AWAKE),
        ("REMOVED", None, SLEEP_STATE_OUT_OF_BED),
        ("REMOVED_ASLEEP", None, SLEEP_STATE_OUT_OF_BED),
        ("VISIT", None, None),
        ("MOTION", None, None),
        ("SOUND", None, None),
        ("SOMETHING_NEW", None, None),
    ],
)
def test_sleep_state_of(key: str, detail: str | None, expected: str | None) -> None:
    assert sleep_state_of(_event("e", key, 1.0, detail)) == expected


# --- the log and the state it gives -------------------------------------------

NOW = 1000.0


def _after(*fetches: list[Any], now: float = NOW) -> SleepStatus:
    """Return the status after the fetches, in order, went through the log."""
    log: dict[str, Any] = {}
    for events in fetches:
        log = update_sleep_log(log, events, now)
    return sleep_status(log.values())


def test_newest_state_change_wins_whatever_the_order() -> None:
    events = [
        _event("b", "WOKE_UP", 200.0),
        _event("c", "MOTION", 300.0),
        _event("a", "FELL_ASLEEP", 100.0),
    ]
    status = _after(events)

    assert status.state == SLEEP_STATE_AWAKE
    assert status.since == datetime.fromtimestamp(200.0, UTC)


def test_no_state_change_yet_is_unknown() -> None:
    status = _after([_event("m", "MOTION", 1.0)])

    assert status.state is None
    assert status.since is None


def test_motion_filling_the_window_keeps_the_previous_state() -> None:
    noise = [_event(f"m{i}", "MOTION", 200.0 + i) for i in range(5)]

    status = _after([_event("a", "FELL_ASLEEP", 100.0)], noise)

    assert status.state == SLEEP_STATE_ASLEEP
    assert status.event is not None
    assert status.event.uid == "a"


def test_a_newer_event_replaces_the_previous_state() -> None:
    status = _after([_event("a", "FELL_ASLEEP", 100.0)], [_event("b", "REMOVED", 200.0)])

    assert status.state == SLEEP_STATE_OUT_OF_BED


def test_an_older_late_event_does_not_replace_a_newer_one() -> None:
    # Nanit recorded an older event late. The window is the newest entries
    # by their own time (checked against the live API), so the newer one is
    # still in it.
    status = _after(
        [_event("b", "WOKE_UP", 200.0)],
        [_event("a", "FELL_ASLEEP", 150.0), _event("b", "WOKE_UP", 200.0)],
    )

    assert status.state == SLEEP_STATE_AWAKE


def test_an_event_nanit_withdrew_is_dropped() -> None:
    status = _after(
        [_event("a", "FELL_ASLEEP", 100.0), _event("b", "WOKE_UP", 200.0)],
        # The window still reaches back past "b", which is gone.
        [_event("a", "FELL_ASLEEP", 100.0)],
    )

    assert status.state == SLEEP_STATE_ASLEEP


def test_a_withdrawn_newest_event_falls_back_to_the_log() -> None:
    """The window is all motion, so only the log still knows she fell asleep."""
    noise = [_event(f"m{i}", "MOTION", 400.0 + i) for i in range(25)]

    status = _after(
        [_event("a", "FELL_ASLEEP", 100.0), _event("b", "WOKE_UP", 500.0)],
        noise,
    )

    assert status.state == SLEEP_STATE_ASLEEP
    assert status.since == datetime.fromtimestamp(100.0, UTC)


def test_an_event_in_the_same_second_as_the_windows_oldest_is_kept() -> None:
    # Nanit's cut between rows of the same second needn't follow uid order.
    status = _after(
        [_event("z", "WOKE_UP", 300.0)],
        [_event("a", "MOTION", 300.0), _event("m", "MOTION", 301.0)],
    )

    assert status.state == SLEEP_STATE_AWAKE


def test_an_empty_fetch_keeps_the_previous_state() -> None:
    assert _after([_event("a", "FELL_ASLEEP", 100.0)], []).state == SLEEP_STATE_ASLEEP


def test_the_log_forgets_old_events_but_not_the_current_state() -> None:
    day = 24 * 3600
    log = update_sleep_log(
        {},
        [_event("a", "FELL_ASLEEP", 100.0), _event("b", "REMOVED", 200.0)],
        200.0 + 3 * day,
    )

    assert list(log) == ["b"]
    assert sleep_status(log.values()).state == SLEEP_STATE_OUT_OF_BED


# --- the coordinator ----------------------------------------------------------


def _ts(minutes_ago: float) -> float:
    return dt_util.utcnow().timestamp() - minutes_ago * 60


async def test_first_poll_seeds_the_log_then_polls_read_the_last_hour(
    hass: HomeAssistant,
) -> None:
    asleep = _event("a", "FELL_ASLEEP", _ts(120))
    fetch = AsyncMock(return_value=[asleep, _event("m", "MOTION", _ts(90))])
    feed = AsyncMock(return_value=_feed([_event("n", "MOTION", _ts(10))]))
    coordinator = _coordinator(hass, fetch, feed)

    await coordinator.async_refresh()
    await coordinator.async_refresh()

    assert [c.args for c in fetch.await_args_list] == [("baby_1", ACTIVITY_SEED_LIMIT)]
    uid, start, end = feed.await_args.args
    assert uid == "baby_1"
    assert end - start == pytest.approx(ACTIVITY_FEED_WINDOW + 60, abs=1)
    assert start == pytest.approx(_ts(ACTIVITY_FEED_WINDOW / 60), abs=2)
    # Asleep since before the hour: motion in it changes nothing.
    assert coordinator.data.state == SLEEP_STATE_ASLEEP


async def test_an_event_recorded_late_is_still_in_range(hass: HomeAssistant) -> None:
    """A burst of motion came before Nanit recorded the wake: the range still holds it."""
    noise = [_event(f"m{i}", "MOTION", _ts(20 - i * 0.5)) for i in range(30)]
    fetch = AsyncMock(return_value=[_event("a", "FELL_ASLEEP", _ts(120))])
    feed = AsyncMock(return_value=_feed([*noise, _event("w", "WOKE_UP", _ts(25))]))
    coordinator = _coordinator(hass, fetch, feed)

    await coordinator.async_refresh()
    await coordinator.async_refresh()

    assert coordinator.data.state == SLEEP_STATE_AWAKE


async def test_poll_works_out_the_day(hass: HomeAssistant) -> None:
    now = dt_util.utcnow().timestamp()
    fetch = AsyncMock(
        return_value=[
            _event("a", "FELL_ASLEEP", now - 3600),
            _event("b", "WOKE_UP", now - 600),
        ]
    )
    coordinator = _coordinator(hass, fetch)

    await coordinator.async_refresh()

    assert coordinator.data.day.last_woke == datetime.fromtimestamp(now - 600, UTC)


async def test_an_event_withdrawn_from_the_range_is_dropped(hass: HomeAssistant) -> None:
    fetch = AsyncMock(
        return_value=[_event("a", "FELL_ASLEEP", _ts(120)), _event("w", "WOKE_UP", _ts(20))]
    )
    coordinator = _coordinator(hass, fetch, AsyncMock(return_value=_feed([])))

    await coordinator.async_refresh()
    assert coordinator.data.state == SLEEP_STATE_AWAKE

    await coordinator.async_refresh()

    assert coordinator.data.state == SLEEP_STATE_ASLEEP


async def test_a_long_gap_reads_the_newest_entries_again(hass: HomeAssistant) -> None:
    fetch = AsyncMock(return_value=[_event("a", "FELL_ASLEEP", _ts(120))])
    feed = AsyncMock(return_value=_feed([]))
    coordinator = _coordinator(hass, fetch, feed)

    await coordinator.async_refresh()
    coordinator._last_good = _ts(ACTIVITY_FEED_GAP / 60 + 1)
    await coordinator.async_refresh()

    assert fetch.await_count == 2
    feed.assert_not_awaited()


async def test_the_newest_entries_are_read_again_every_few_hours(
    hass: HomeAssistant,
) -> None:
    fetch = AsyncMock(return_value=[_event("a", "FELL_ASLEEP", _ts(120))])
    feed = AsyncMock(return_value=_feed([]))
    coordinator = _coordinator(hass, fetch, feed)

    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert (fetch.await_count, feed.await_count) == (1, 1)

    coordinator._last_seed = _ts(ACTIVITY_RESEED_INTERVAL / 60 + 1)
    await coordinator.async_refresh()

    assert (fetch.await_count, feed.await_count) == (2, 1)


async def test_an_event_withdrawn_after_its_hour_is_dropped_at_the_reread(
    hass: HomeAssistant,
) -> None:
    """Nanit took back a wake two hours on: the hourly range can't see it, the reread does."""
    asleep = _event("a", "FELL_ASLEEP", _ts(300))
    woke = _event("w", "WOKE_UP", _ts(120))
    fetch = AsyncMock(side_effect=[[asleep, woke], [asleep]])
    coordinator = _coordinator(hass, fetch, AsyncMock(return_value=_feed([])))

    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert coordinator.data.state == SLEEP_STATE_AWAKE

    coordinator._last_seed = _ts(ACTIVITY_RESEED_INTERVAL / 60 + 1)
    await coordinator.async_refresh()

    assert coordinator.data.state == SLEEP_STATE_ASLEEP


async def test_a_full_range_reads_the_newest_entries_instead(hass: HomeAssistant) -> None:
    full = [_event(f"m{i}", "MOTION", _ts(50 - i * 0.5)) for i in range(ACTIVITY_FEED_MAX_ROWS)]
    fetch = AsyncMock(
        side_effect=[
            [_event("a", "FELL_ASLEEP", _ts(120))],
            [_event("a", "FELL_ASLEEP", _ts(120)), _event("w", "WOKE_UP", _ts(55))],
        ]
    )
    coordinator = _coordinator(hass, fetch, AsyncMock(return_value=_feed(full)))

    await coordinator.async_refresh()
    await coordinator.async_refresh()

    assert fetch.await_count == 2
    assert coordinator.data.state == SLEEP_STATE_AWAKE


async def test_a_range_full_of_rows_some_withdrawn_reads_the_newest_entries(
    hass: HomeAssistant,
) -> None:
    """Nanit sent its 50 rows, one withdrawn: still a cut range, not a complete one."""
    rows = [_event(f"m{i}", "MOTION", _ts(10 + i * 0.5)) for i in range(ACTIVITY_FEED_MAX_ROWS - 1)]
    # Logged 40 minutes ago, in the part of the hour the full answer left out.
    asleep = _event("a", "FELL_ASLEEP", _ts(40))
    fetch = AsyncMock(side_effect=[[asleep], [asleep]])
    coordinator = _coordinator(
        hass, fetch, AsyncMock(return_value=_feed(rows, rows=ACTIVITY_FEED_MAX_ROWS))
    )

    await coordinator.async_refresh()
    await coordinator.async_refresh()

    assert fetch.await_count == 2
    assert coordinator.data.state == SLEEP_STATE_ASLEEP


async def test_auth_failure_starts_reauth(hass: HomeAssistant) -> None:
    coordinator = _coordinator(hass, AsyncMock(side_effect=NanitAuthError("nope")))

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_connection_failure_after_retries(hass: HomeAssistant) -> None:
    fetch = AsyncMock(side_effect=NanitConnectionError("Activity events fetch failed: x"))
    coordinator = _coordinator(hass, fetch)

    await coordinator.async_refresh()

    assert coordinator.last_update_success is False
    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert fetch.await_count == 3


@pytest.mark.parametrize(
    ("err", "interval"),
    [
        (NanitRequestRefused("Activity events fetch", 403), timedelta(hours=1)),
        (NanitRateLimited("Activity events fetch", 1800), timedelta(seconds=1800)),
        (NanitRateLimited("Activity events fetch", None), timedelta(minutes=15)),
    ],
)
async def test_refusal_is_not_retried_and_waits(
    hass: HomeAssistant, err: NanitRequestRefused, interval: timedelta
) -> None:
    fetch = AsyncMock(side_effect=[err, [_event("a", "WOKE_UP", _ts(5))]])
    coordinator = _coordinator(hass, fetch)

    await coordinator.async_refresh()

    assert fetch.await_count == 1
    assert coordinator.last_update_success is False
    assert coordinator.update_interval == interval
    assert coordinator.requests_held

    # A manual refresh inside the wait asks Nanit nothing.
    await coordinator.async_refresh()

    assert fetch.await_count == 1
    assert coordinator.last_update_success is False
    assert interval - timedelta(seconds=1) < coordinator.update_interval <= interval

    # Once the wait is over, the next poll asks again.
    assert coordinator._held_until is not None
    coordinator._held_until = hass.loop.time() - 1
    await coordinator.async_refresh()

    assert fetch.await_count == 2
    assert not coordinator.requests_held
    assert coordinator.update_interval == timedelta(seconds=ACTIVITY_POLL_INTERVAL)
    assert coordinator.data.state == SLEEP_STATE_AWAKE


async def test_a_refresh_late_in_the_hold_keeps_the_normal_poll(hass: HomeAssistant) -> None:
    """A refresh just before the hold ends doesn't start another full hold."""
    fetch = AsyncMock(side_effect=NanitRequestRefused("Activity events fetch", 403))
    coordinator = _coordinator(hass, fetch)
    await coordinator.async_refresh()

    coordinator._held_until = hass.loop.time() + 60
    await coordinator.async_refresh()

    assert fetch.await_count == 1
    assert coordinator.update_interval == timedelta(seconds=ACTIVITY_POLL_INTERVAL)


async def test_a_network_failure_after_the_hold_polls_as_usual(hass: HomeAssistant) -> None:
    fetch = AsyncMock(
        side_effect=[
            NanitRequestRefused("Activity events fetch", 403),
            *[NanitConnectionError("Activity events fetch failed: x")] * 3,
        ]
    )
    coordinator = _coordinator(hass, fetch)
    await coordinator.async_refresh()

    coordinator._held_until = hass.loop.time() - 1
    await coordinator.async_refresh()

    assert fetch.await_count == 4
    assert coordinator.update_interval == timedelta(seconds=ACTIVITY_POLL_INTERVAL)


# --- the sensors --------------------------------------------------------------


def _sensor_coordinator(status: SleepStatus | None) -> MagicMock:
    coordinator = MagicMock()
    coordinator.data = status
    coordinator.sleep_tracking_off = False
    coordinator.baby = Baby(uid="baby_1", name="Nursery", camera_uid="cam_1")
    return coordinator


def test_sensors_show_the_state_and_its_start() -> None:
    status = SleepStatus(event=_event("a", "VISIT", 1700000000.0, "VISIT_FELL_ASLEEP"))
    coordinator = _sensor_coordinator(status)

    state = NanitSleepStateSensor(coordinator)
    since = NanitSleepStateSinceSensor(coordinator)

    assert state.unique_id == "cam_1_sleep_state"
    assert state.options == [SLEEP_STATE_ASLEEP, SLEEP_STATE_AWAKE, SLEEP_STATE_OUT_OF_BED]
    assert state.native_value == SLEEP_STATE_ASLEEP
    assert since.unique_id == "cam_1_sleep_state_since"
    assert since.native_value == datetime.fromtimestamp(1700000000.0, UTC)
    # In local time, like the other attribute times.
    assert state.extra_state_attributes == {
        "event": "visit_fell_asleep",
        "event_time": dt_util.as_local(datetime.fromtimestamp(1700000000.0, UTC)).isoformat(),
    }


@pytest.mark.parametrize(
    ("status", "enabled"),
    [
        (SleepStatus(event=_event("a", "WOKE_UP", 1.0)), True),
        # The first fetch failed: nothing is known about the camera yet.
        (None, True),
        # The first fetch found no sleep event in the camera's last days.
        (SleepStatus(), False),
    ],
)
def test_sensors_are_registered_disabled_without_sleep_events(
    status: SleepStatus | None, enabled: bool
) -> None:
    coordinator = _sensor_coordinator(status)

    assert NanitSleepStateSensor(coordinator).entity_registry_enabled_default is enabled
    assert NanitSleepStateSinceSensor(coordinator).entity_registry_enabled_default is enabled


@pytest.mark.parametrize("status", [None, SleepStatus()])
def test_sensors_are_unknown_without_a_state(status: SleepStatus | None) -> None:
    coordinator = _sensor_coordinator(status)

    assert NanitSleepStateSensor(coordinator).native_value is None
    assert NanitSleepStateSinceSensor(coordinator).native_value is None
    assert NanitSleepStateSensor(coordinator).extra_state_attributes is None


# --- setup --------------------------------------------------------------------


def _failed_activity(cause: Exception) -> MagicMock:
    failed = UpdateFailed("Activity events fetch failed")
    failed.__cause__ = cause
    return MagicMock(
        async_config_entry_first_refresh=AsyncMock(side_effect=ConfigEntryNotReady()),
        last_exception=failed,
    )


async def _setup_hub(hass: HomeAssistant, activity: MagicMock) -> NanitHub:
    hub = NanitHub(hass, MagicMock(), _entry(hass))
    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitActivityCoordinator", return_value=activity),
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()
    return hub


async def test_refused_timeline_leaves_the_camera_without_sleep_sensors(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    """An account Nanit refuses the timeline to still sets up, without sleep sensors."""
    activity = _failed_activity(NanitRequestRefused("Activity events fetch", 403))
    hub = await _setup_hub(hass, activity)

    data = hub.camera_data[MOCK_BABY_1.camera_uid]
    assert data.activity_coordinator is None
    assert data.cloud_coordinator is not None
    await hub.async_close()


@pytest.mark.parametrize(
    "cause",
    [
        NanitConnectionError("Activity events fetch failed: x"),
        NanitRateLimited("Activity events fetch", 600),
    ],
)
async def test_failed_first_fetch_keeps_the_coordinator(
    hass: HomeAssistant, mock_nanit_client: MagicMock, cause: Exception
) -> None:
    """A hiccup at startup keeps the sensors: unavailable, back at the next good poll."""
    activity = _failed_activity(cause)
    hub = await _setup_hub(hass, activity)

    assert hub.camera_data[MOCK_BABY_1.camera_uid].activity_coordinator is activity
    await hub.async_close()


async def test_a_kept_coordinator_watches_the_care_logs(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    activity = MagicMock(async_config_entry_first_refresh=AsyncMock())
    hub = await _setup_hub(hass, activity)

    care = hub.camera_data[MOCK_BABY_1.camera_uid].care_log_coordinator
    assert care is not None
    activity.watch_care_logs.assert_called_once_with(care)
    await hub.async_close()


async def test_a_refused_timeline_does_not_watch_the_care_logs(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    activity = _failed_activity(NanitRequestRefused("Activity events fetch", 403))
    hub = await _setup_hub(hass, activity)

    activity.watch_care_logs.assert_not_called()
    await hub.async_close()


async def test_slow_first_fetch_does_not_fail_the_camera(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    """The first fetch runs after the cameras are up, outside their setup timeout."""

    async def slow_seed() -> None:
        await asyncio.sleep(0.2)

    activity = MagicMock(async_config_entry_first_refresh=AsyncMock(side_effect=slow_seed))
    with patch("custom_components.nanit.hub._CAMERA_SETUP_TIMEOUT", 0.05):
        hub = await _setup_hub(hass, activity)

    assert MOCK_BABY_1.camera_uid in hub.camera_data
    assert hub.camera_data[MOCK_BABY_1.camera_uid].activity_coordinator is activity
    activity.async_config_entry_first_refresh.assert_awaited_once()
    await hub.async_close()


async def test_auth_failure_at_setup_propagates(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    hub = NanitHub(hass, MagicMock(), _entry(hass))
    activity = MagicMock(
        async_config_entry_first_refresh=AsyncMock(side_effect=ConfigEntryAuthFailed())
    )

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitActivityCoordinator", return_value=activity),
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        with pytest.raises(ConfigEntryAuthFailed):
            await hub.async_setup()
    await hub.async_close()


# --- the day's summary --------------------------------------------------------

DENVER = ZoneInfo("America/Denver")


def _at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=DENVER)


def _timeline(*rows: tuple[datetime, str]) -> list[Any]:
    return [_event(f"e{i}", key, at.timestamp()) for i, (at, key) in enumerate(rows)]


# The morning the sensor was first checked against the Nanit app, which said
# she woke for the day at 7:49. The night before it is made up: a bedtime,
# one waking, and a feed out of bed before the 05:59 the app showed.
REAL_MORNING = _timeline(
    (_at(5, 18, 40), "PUT_IN_BED"),
    (_at(5, 18, 52), "FELL_ASLEEP"),
    (_at(6, 1, 10), "WOKE_UP"),
    (_at(6, 1, 25), "FELL_ASLEEP"),
    (_at(6, 5, 20), "REMOVED"),
    (_at(6, 5, 59), "PUT_IN_BED"),
    (_at(6, 6, 1), "FELL_ASLEEP"),
    (_at(6, 6, 53), "WOKE_UP"),
    (_at(6, 7, 6), "FELL_ASLEEP"),
    (_at(6, 7, 49), "WOKE_UP"),
    (_at(6, 8, 18), "REMOVED"),
)


def test_woke_for_the_day_is_the_end_of_the_night() -> None:
    day = build_sleep_day(REAL_MORNING, _at(6, 10, 30))

    assert day.woke_for_day == _at(6, 7, 49)
    assert day.last_woke == _at(6, 7, 49)  # not the 08:18 removal
    assert day.bedtime == _at(5, 18, 52)
    assert day.naps == ()
    night = day.last_night
    assert night is not None
    assert (night.start, night.end) == (_at(5, 18, 52), _at(6, 7, 49))
    assert night.wakings == 3
    assert night.asleep == timedelta(hours=12, minutes=57) - timedelta(minutes=15 + 41 + 13)


def test_naps_after_the_night() -> None:
    events = [
        *REAL_MORNING,
        *_timeline(
            (_at(6, 9, 58), "FELL_ASLEEP"),
            (_at(6, 11, 2), "WOKE_UP"),
            (_at(6, 13, 30), "PUT_TO_SLEEP"),
            (_at(6, 13, 40), "WOKE_UP"),  # a short wake inside the nap
            (_at(6, 13, 50), "FELL_ASLEEP"),
            (_at(6, 14, 45), "REMOVED_ASLEEP"),
        ),
    ]
    events = [_event(f"n{i}", e.key, e.timestamp) for i, e in enumerate(events)]

    day = build_sleep_day(events, _at(6, 16, 0))

    assert day.woke_for_day == _at(6, 7, 49)
    assert [(n.start, n.end, n.asleep, n.wakings) for n in day.naps] == [
        (_at(6, 9, 58), _at(6, 11, 2), timedelta(minutes=64), 0),
        (_at(6, 13, 30), _at(6, 14, 45), timedelta(minutes=65), 1),
    ]
    assert day.nap_sleep == timedelta(minutes=129)
    assert day.last_woke == _at(6, 14, 45)


def test_a_nap_still_going() -> None:
    events = [*REAL_MORNING, _event("nap", "FELL_ASLEEP", _at(6, 10, 0).timestamp())]

    day = build_sleep_day(events, _at(6, 10, 40))

    assert day.naps == (
        SleepBlock(start=_at(6, 10, 0), end=None, asleep=timedelta(minutes=40), wakings=0),
    )
    assert day.last_woke == _at(6, 7, 49)
    assert day.nap_sleep == timedelta()  # counted once it ends


def test_tonight_becomes_the_bedtime_once_it_is_a_night() -> None:
    events = [*REAL_MORNING, _event("tonight", "FELL_ASLEEP", _at(6, 19, 5).timestamp())]

    # Two hours in, it could still be an evening nap: no bedtime, no nap yet.
    early = build_sleep_day(events, _at(6, 21, 0))
    assert early.bedtime == _at(5, 18, 52)
    assert early.naps == ()

    day = build_sleep_day(events, _at(6, 22, 10))

    assert day.bedtime == _at(6, 19, 5)
    assert day.woke_for_day == _at(6, 7, 49)
    assert day.last_night is not None
    assert day.last_night.start == _at(5, 18, 52)


def test_a_long_wake_after_midnight_stays_in_the_night() -> None:
    events = _timeline(
        (_at(5, 19, 0), "FELL_ASLEEP"),
        (_at(5, 23, 0), "WOKE_UP"),
        (_at(6, 0, 30), "FELL_ASLEEP"),  # 90 minutes awake, still the night
        (_at(6, 6, 30), "WOKE_UP"),
    )

    day = build_sleep_day(events, _at(6, 9, 0))

    assert day.bedtime == _at(5, 19, 0)
    assert day.woke_for_day == _at(6, 6, 30)
    assert day.last_night is not None
    assert day.last_night.wakings == 1


def test_an_early_evening_catnap_is_a_nap_not_the_night() -> None:
    events = [
        *REAL_MORNING,
        *_timeline((_at(6, 17, 10), "FELL_ASLEEP"), (_at(6, 17, 40), "WOKE_UP")),
    ]
    events = [_event(f"c{i}", e.key, e.timestamp) for i, e in enumerate(events)]

    day = build_sleep_day(events, _at(6, 18, 0))

    assert day.bedtime == _at(5, 18, 52)
    assert [n.start for n in day.naps] == [_at(6, 17, 10)]


def test_before_waking_there_is_no_woke_for_the_day_yet() -> None:
    day = build_sleep_day(REAL_MORNING[:4], _at(6, 3, 0))

    assert day.woke_for_day is None
    assert day.bedtime == _at(5, 18, 52)
    assert day.last_night is None
    assert day.naps == ()


def test_yesterdays_wake_is_not_todays() -> None:
    day = build_sleep_day(REAL_MORNING, _at(7, 0, 30))

    assert day.woke_for_day is None
    assert day.last_night is not None


def test_short_first_stretch_is_part_of_the_night() -> None:
    events = _timeline(
        (_at(5, 19, 30), "FELL_ASLEEP"),
        (_at(5, 21, 0), "WOKE_UP"),
        (_at(5, 21, 50), "FELL_ASLEEP"),
        (_at(6, 6, 30), "WOKE_UP"),
    )
    day = build_sleep_day(events, _at(6, 9))
    assert day.bedtime == _at(5, 19, 30)
    assert day.naps == ()
    assert day.last_night is not None
    assert day.last_night.wakings == 1


def test_an_evening_catnap_before_bedtime_is_not_the_bedtime() -> None:
    events = _timeline(
        (_at(5, 17, 10), "FELL_ASLEEP"),
        (_at(5, 17, 40), "WOKE_UP"),
        (_at(5, 18, 30), "FELL_ASLEEP"),
        (_at(6, 6, 30), "WOKE_UP"),
    )

    assert build_sleep_day(events, _at(6, 9)).bedtime == _at(5, 18, 30)


def test_a_wake_in_the_evening_is_not_the_end_of_the_night() -> None:
    events = [
        *REAL_MORNING,
        *_timeline(
            (_at(6, 10, 0), "FELL_ASLEEP"),
            (_at(6, 11, 0), "WOKE_UP"),
            (_at(6, 19, 0), "FELL_ASLEEP"),
            (_at(6, 22, 15), "WOKE_UP"),  # a feed, not up for the day
        ),
    ]
    events = [_event(f"w{i}", e.key, e.timestamp) for i, e in enumerate(events)]

    day = build_sleep_day(events, _at(6, 23, 0))

    assert day.woke_for_day == _at(6, 7, 49)
    assert [n.start for n in day.naps] == [_at(6, 10, 0)]
    assert day.bedtime == _at(6, 19, 0)
    assert day.last_night is not None
    assert day.last_night.start == _at(5, 18, 52)


def test_a_feed_out_of_bed_at_night_is_not_the_end_of_the_night() -> None:
    events = _timeline(
        (_at(5, 19, 0), "FELL_ASLEEP"),
        (_at(5, 22, 15), "WOKE_UP"),
        (_at(5, 22, 20), "REMOVED"),
    )

    assert build_sleep_day(events, _at(5, 23, 0)).last_night is None


def test_a_wake_before_four_ends_the_night_once_no_sleep_can_join_it() -> None:
    events = _timeline((_at(5, 19, 0), "FELL_ASLEEP"), (_at(6, 3, 30), "WOKE_UP"))

    # From 04:00 sleep within the hour still joins it, and its event can be
    # half an hour late: over at 04:30, known at 05:00.
    assert build_sleep_day(events, _at(6, 4, 59)).woke_for_day is None
    assert build_sleep_day(events, _at(6, 5, 0)).woke_for_day == _at(6, 3, 30)


@pytest.mark.parametrize(
    ("seen", "now", "expected"),
    [
        # Woke at 06:53: back asleep at 07:06 could still follow.
        (8, _at(6, 6, 55), None),
        # Woke at 07:49: sleep could still join it until 08:00, and its
        # event could take another half hour to arrive...
        (10, _at(6, 7, 55), None),
        (10, _at(6, 8, 29), None),
        (10, _at(6, 8, 30), _at(6, 7, 49)),
        # ...out of bed or not.
        (11, _at(6, 8, 20), None),
    ],
)
def test_woke_for_the_day_is_not_shown_then_taken_back(
    seen: int, now: datetime, expected: datetime | None
) -> None:
    assert build_sleep_day(REAL_MORNING[:seen], now).woke_for_day == expected


# The night and morning of 2026-12-07 to 08 as the sensors saw them: a feed
# out of bed at 05:25, back to bed, awake at 07:00 and 07:53, back to sleep
# before 08:00, and up for the day at 08:57. Before it, the night of the 6th
# to the 7th. Woke for the day read 05:25, unknown, 05:25, unknown, 07:53,
# unknown, then 08:57, and Night sleep went back to the night before.
FLIPPING_MORNING = _timeline(
    (_at(6, 20, 40), "FELL_ASLEEP"),
    (_at(7, 8, 30), "WOKE_UP"),
    (_at(7, 8, 35), "REMOVED"),
    (_at(7, 13, 0), "FELL_ASLEEP"),
    (_at(7, 13, 50), "WOKE_UP"),
    (_at(7, 19, 15), "FELL_ASLEEP"),
    (_at(8, 4, 21), "WOKE_UP"),
    (_at(8, 4, 35), "FELL_ASLEEP"),
    (_at(8, 5, 25), "WOKE_UP"),
    (_at(8, 5, 28), "REMOVED"),
    (_at(8, 6, 5), "PUT_IN_BED"),
    (_at(8, 6, 8), "REMOVED"),
    (_at(8, 6, 15), "PUT_IN_BED"),
    (_at(8, 6, 20), "FELL_ASLEEP"),
    (_at(8, 7, 0), "WOKE_UP"),
    (_at(8, 7, 5), "FELL_ASLEEP"),
    (_at(8, 7, 53), "WOKE_UP"),
    (_at(8, 7, 54), "REMOVED"),
    (_at(8, 7, 58), "PUT_TO_SLEEP"),
    (_at(8, 8, 57), "WOKE_UP"),
    (_at(8, 9, 0), "REMOVED"),
    (_at(8, 11, 0), "FELL_ASLEEP"),
    (_at(8, 11, 45), "WOKE_UP"),
)


def _replay(events: list[Any], start: datetime, end: datetime, delay: int) -> list[SleepDay]:
    """Return the summary every minute, each event arriving ``delay`` minutes late."""
    days = []
    now = start
    while now <= end:
        arrived = now - timedelta(minutes=delay)
        days.append(build_sleep_day([e for e in events if e.timestamp <= arrived.timestamp()], now))
        now += timedelta(minutes=1)
    return days


@pytest.mark.parametrize("delay", [4, 15, 22])
def test_a_morning_of_feeds_out_of_bed_gives_one_woke_for_the_day(delay: int) -> None:
    days = _replay(FLIPPING_MORNING, _at(8, 3, 0), _at(8, 13, 0), delay)

    woke = [day.woke_for_day for day in days]
    shown = woke[next(i for i, at in enumerate(woke) if at is not None) :]
    assert set(shown) == {_at(8, 8, 57)}
    # Night sleep moves from the 6th's night to the 7th's, never back.
    nights = [day.last_night.start for day in days if day.last_night is not None]
    assert nights == sorted(nights)
    assert nights[-1] == _at(7, 19, 15)
    assert nights[0] == _at(6, 20, 40)


@pytest.mark.parametrize("delay", [4, 15, 22])
def test_nap_sleep_today_never_goes_down(delay: int) -> None:
    days = _replay(FLIPPING_MORNING, _at(8, 9, 0), _at(8, 13, 0), delay)

    minutes = [day.nap_sleep for day in days]
    assert minutes == sorted(minutes)
    assert minutes[-1] == timedelta(minutes=45)


def test_naps_logged_by_hand_count_beside_the_cameras() -> None:
    """The day the camera saw one nap and my wife logged two more outside the crib."""
    events = [
        *REAL_MORNING,
        *_timeline((_at(6, 12, 53), "FELL_ASLEEP"), (_at(6, 13, 20), "WOKE_UP")),
    ]
    events = [_event(f"l{i}", e.key, e.timestamp) for i, e in enumerate(events)]
    logged = [
        (_at(6, 9, 50).timestamp(), _at(6, 11, 0).timestamp(), 70 * 60.0),
        (_at(6, 15, 0).timestamp(), _at(6, 16, 25).timestamp(), 85 * 60.0),
    ]

    day = build_sleep_day(events, _at(6, 17, 0), logged)

    assert [(n.start, n.end) for n in day.naps] == [
        (_at(6, 9, 50), _at(6, 11, 0)),
        (_at(6, 12, 53), _at(6, 13, 20)),
        (_at(6, 15, 0), _at(6, 16, 25)),
    ]
    assert day.nap_sleep == timedelta(minutes=70 + 27 + 85)
    assert day.last_woke == _at(6, 16, 25)
    assert day.woke_for_day == _at(6, 7, 49)


def test_a_logged_nap_the_camera_also_saw_counts_once() -> None:
    events = [
        *REAL_MORNING,
        *_timeline((_at(6, 12, 53), "FELL_ASLEEP"), (_at(6, 13, 20), "WOKE_UP")),
    ]
    events = [_event(f"o{i}", e.key, e.timestamp) for i, e in enumerate(events)]
    logged = [(_at(6, 12, 45).timestamp(), _at(6, 13, 25).timestamp(), 40 * 60.0)]

    day = build_sleep_day(events, _at(6, 17, 0), logged)

    assert [(n.start, n.end) for n in day.naps] == [(_at(6, 12, 53), _at(6, 13, 20))]
    assert day.last_woke == _at(6, 13, 20)


async def test_a_care_log_update_counts_a_logged_nap_at_once(hass: HomeAssistant) -> None:
    """After a restart the Care Logs arrive after the timeline's first poll."""
    now = dt_util.utcnow().timestamp()
    fetch = AsyncMock(return_value=[_event("a", "WOKE_UP", now - 7200)])
    coordinator = _coordinator(hass, fetch)
    await coordinator.async_refresh()
    assert coordinator.data.day.naps == ()

    listeners: list[Any] = []
    care = MagicMock(data=None)
    care.async_add_listener = lambda update: listeners.append(update) or (lambda: None)
    coordinator.watch_care_logs(care)
    coordinator._hub.care_log_coordinators = {"baby_1": care}
    seen: list[SleepStatus] = []
    coordinator.async_add_listener(lambda: seen.append(coordinator.data))
    care.data = MagicMock(
        logged_sleep=(
            CareLog(
                uid="s1",
                log_type="sleep",
                timestamp=now - 3600,
                baby_uid="baby_1",
                end_timestamp=now - 1800,
            ),
        )
    )

    (update,) = listeners
    update()

    assert coordinator.data.day.last_woke == datetime.fromtimestamp(now - 1800, UTC)
    assert coordinator.data.event is not None
    assert coordinator.data.event.uid == "a"
    assert len(seen) == 1
    fetch.assert_awaited_once()  # no extra timeline fetch


async def test_watching_care_logs_that_already_have_a_nap_counts_it(
    hass: HomeAssistant,
) -> None:
    """At setup, the Care Logs' first fetch is done before the watch starts."""
    now = dt_util.utcnow().timestamp()
    coordinator = _coordinator(hass, AsyncMock(return_value=[_event("a", "WOKE_UP", now - 7200)]))
    await coordinator.async_refresh()
    logged = CareLog(
        uid="s1",
        log_type="sleep",
        timestamp=now - 3600,
        baby_uid="baby_1",
        end_timestamp=now - 1800,
    )
    care = MagicMock(data=MagicMock(logged_sleep=(logged,)))
    care.async_add_listener = lambda update: lambda: None
    coordinator._hub.care_log_coordinators = {"baby_1": care}

    coordinator.watch_care_logs(care)

    assert coordinator.data.day.last_woke == datetime.fromtimestamp(now - 1800, UTC)


async def test_poll_counts_naps_from_the_care_logs(hass: HomeAssistant) -> None:
    now = dt_util.utcnow().timestamp()
    fetch = AsyncMock(return_value=[_event("a", "WOKE_UP", now - 7200)])
    coordinator = _coordinator(hass, fetch)
    logged = CareLog(
        uid="s1",
        log_type="sleep",
        timestamp=now - 3600,
        baby_uid="baby_1",
        duration_s=1800.0,
        end_timestamp=now - 1800,
        net_duration_s=1500.0,
    )
    care = MagicMock(data=MagicMock(logged_sleep=(logged,)))
    coordinator._hub.care_log_coordinators = {"baby_1": care}

    await coordinator.async_refresh()

    assert coordinator.data.day.last_woke == datetime.fromtimestamp(now - 1800, UTC)


def test_an_empty_log_gives_an_empty_day() -> None:
    assert build_sleep_day([], _at(6, 12, 0)) == SleepDay()


# --- the sleep log --------------------------------------------------------------


def test_log_keeps_state_changes_only_and_ages_them_out() -> None:
    now = 1_000_000.0
    log = update_sleep_log(
        {},
        [
            _event("old", "FELL_ASLEEP", now - 49 * 3600),
            _event("m", "MOTION", now - 3600),
            _event("a", "WOKE_UP", now - 1800),
        ],
        now,
    )

    assert set(log) == {"a"}


def test_log_drops_an_event_nanit_withdrew() -> None:
    log = update_sleep_log(
        {}, [_event("a", "FELL_ASLEEP", 100.0), _event("b", "WOKE_UP", 200.0)], 300.0
    )

    # The next window reaches back past "b", which is gone; "a" is older
    # than the window, so it is kept.
    log = update_sleep_log(log, [_event("m", "MOTION", 150.0)], 300.0)

    assert set(log) == {"a"}


def test_log_keeps_everything_on_an_empty_fetch() -> None:
    log = update_sleep_log({}, [_event("a", "FELL_ASLEEP", 100.0)], 300.0)

    assert update_sleep_log(log, [], 300.0) == log


# --- the summary sensors --------------------------------------------------------


def _day_sensor(key: str, status: SleepStatus | None) -> NanitSleepDaySensor:
    description = next(d for d in SLEEP_DAY_SENSORS if d.key == key)
    return NanitSleepDaySensor(_sensor_coordinator(status), description)


def test_summary_sensors_show_the_day() -> None:
    day = build_sleep_day(
        [*REAL_MORNING, _event("nap", "FELL_ASLEEP", _at(6, 10, 0).timestamp())],
        _at(6, 10, 40),
    )
    status = SleepStatus(day=day)

    assert _day_sensor("wake_window_start", status).native_value == _at(6, 7, 49)
    assert _day_sensor("woke_for_the_day", status).native_value == _at(6, 7, 49)
    assert _day_sensor("bedtime", status).native_value == _at(5, 18, 52)
    night = _day_sensor("night_sleep", status)
    assert night.unique_id == "cam_1_night_sleep"
    assert night.native_value == 708
    assert night.extra_state_attributes == {
        "bedtime": "2026-12-05T18:52:00-07:00",
        "woke_up": "2026-12-06T07:49:00-07:00",
        "wakings": 3,
    }
    naps = _day_sensor("naps_today", status)
    assert naps.native_value == 1
    assert naps.extra_state_attributes == {
        "naps": [{"start": "2026-12-06T10:00:00-07:00", "end": None, "minutes": None}]
    }
    assert _day_sensor("nap_sleep_today", status).native_value == 0
    assert _day_sensor("woke_for_the_day", status).extra_state_attributes is None


@pytest.mark.parametrize("status", [None, SleepStatus()])
def test_summary_sensors_without_a_day(status: SleepStatus | None) -> None:
    assert _day_sensor("woke_for_the_day", status).native_value is None
    assert _day_sensor("night_sleep", status).native_value is None
    expected_naps = None if status is None else 0
    assert _day_sensor("naps_today", status).native_value == expected_naps
    attrs = _day_sensor("night_sleep", status).extra_state_attributes
    assert attrs == (None if status is None else {})


# --- diagnostics --------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "has_state", "days", "plan"),
    [
        (
            SleepStatus(event=_event("a", "FELL_ASLEEP", 1.0)),
            True,
            2,
            ("active", "INSIGHTS_BASIC"),
        ),
        (SleepStatus(), False, 0, (None, None)),
        (None, False, None, (None, None)),
    ],
)
async def test_diagnostics_report_only_whether_a_state_is_known(
    status: SleepStatus | None,
    has_state: bool,
    days: int | None,
    plan: tuple[str | None, str | None],
) -> None:
    activity = MagicMock(
        last_update_success=True,
        last_exception=None,
        update_interval=timedelta(seconds=ACTIVITY_POLL_INTERVAL),
        requests_held=False,
        data=status,
        sleep_window_days=days,
        subscription_status=plan[0],
        subscription_level=plan[1],
    )
    cam_data = MagicMock(
        baby=Baby(uid="baby_1", name="Nursery", camera_uid="cam_1"),
        push_coordinator=MagicMock(
            last_update_success=True, last_exception=None, connected=True, data=None
        ),
        cloud_coordinator=None,
        care_log_coordinator=None,
        activity_coordinator=activity,
    )
    entry = MagicMock(data={}, options={}, runtime_data=MagicMock(cameras={"cam_1": cam_data}))

    result = await async_get_config_entry_diagnostics(MagicMock(), entry)

    assert result["cameras"]["camera_0"]["activity_coordinator"] == {
        "last_update_success": True,
        "last_exception": None,
        "update_interval_s": float(ACTIVITY_POLL_INTERVAL),
        "requests_held": False,
        "has_state": has_state,
        "sleep_window_days": days,
        "subscription_status": plan[0],
        "subscription_level": plan[1],
    }


# --- the plan: no sleep tracking without Insights (#262) ----------------------

_COORDINATOR_LOGGER = "custom_components.nanit.coordinator"


def _plan_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The plan lines logged, each as '<LEVEL> <message>'."""
    return [
        f"{record.levelname} {record.getMessage()}"
        for record in caplog.records
        if record.name == _COORDINATOR_LOGGER and "plan" in record.getMessage()
    ]


async def test_a_plan_without_sleep_tracking_asks_for_no_timeline(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """A lapsed plan: Nanit still answers, but the old state must not be shown."""
    fetch = AsyncMock(return_value=[_event("a", "FELL_ASLEEP", _ts(120))])
    feed = AsyncMock(return_value=_feed([]))
    coordinator, plan = _planned(hass, fetch, feed, days=0)
    caplog.set_level(logging.INFO, logger=_COORDINATOR_LOGGER)

    await coordinator.async_refresh()
    await coordinator.async_refresh()

    fetch.assert_not_awaited()
    feed.assert_not_awaited()
    # Unknown, not unavailable: the poll succeeded.
    assert coordinator.last_update_success is True
    assert coordinator.data == SleepStatus()
    assert NanitSleepStateSensor(coordinator).native_value is None
    assert NanitSleepStateSinceSensor(coordinator).native_value is None
    assert coordinator.sleep_window_days == 0
    assert coordinator.update_interval == timedelta(seconds=ACTIVITY_POLL_INTERVAL)
    # The first poll reads the window setup stored; the next may refresh it
    # after a little over one network poll, so a renewal is seen soon.
    assert plan.reads == [ACTIVITY_PLAN_RECHECK_LAPSED]
    # Said once, as a warning (Home Assistant hides info by default), with
    # the baby's code and never its uid.
    (line,) = _plan_lines(caplog)
    assert line.startswith("WARNING ")
    assert baby_code("baby_1") in line
    assert "baby_1" not in line


async def test_without_a_window_the_timeline_is_read_as_before(hass: HomeAssistant) -> None:
    """A /babies row that doesn't say: no plan check, the timeline as before."""
    fetch = AsyncMock(return_value=[_event("a", "FELL_ASLEEP", _ts(120))])
    feed = AsyncMock(return_value=_feed([]))
    coordinator, plan = _planned(hass, fetch, feed, days=None)

    await coordinator.async_refresh()
    await coordinator.async_refresh()

    assert (fetch.await_count, feed.await_count) == (1, 1)
    assert coordinator.data.state == SLEEP_STATE_ASLEEP
    assert coordinator.sleep_window_days is None
    # Nothing that could ask Nanit for /babies.
    assert plan.reads == []


async def test_a_plan_with_sleep_tracking_reads_the_timeline(hass: HomeAssistant) -> None:
    fetch = AsyncMock(return_value=[_event("a", "FELL_ASLEEP", _ts(120))])
    feed = AsyncMock(return_value=_feed([]))
    coordinator, plan = _planned(hass, fetch, feed, days=2)

    await coordinator.async_refresh()
    await coordinator.async_refresh()

    assert (fetch.await_count, feed.await_count) == (1, 1)
    assert coordinator.data.state == SLEEP_STATE_ASLEEP
    assert coordinator.sleep_window_days == 2
    # Rechecked only when the newest /babies answer is an hour old.
    assert plan.reads == [ACTIVITY_PLAN_RECHECK]


async def test_a_plan_that_lapses_and_comes_back_reads_the_newest_entries_again(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    t0 = dt_util.utcnow()
    # The plan comes back 35 minutes after it was seen gone: not a blip.
    at = [t0 + timedelta(minutes=m) for m in (0, 5, 10, 45)]
    fetch = AsyncMock(
        side_effect=[
            [_event("a", "FELL_ASLEEP", t0.timestamp() - 600 * 60)],
            # After the renewal: the newest entries still hold a wake from
            # before the plan ended, and a new sleep since.
            [
                _event("w", "WOKE_UP", t0.timestamp() - 30 * 60),
                _event("b", "FELL_ASLEEP", at[3].timestamp() - 60),
            ],
        ]
    )
    feed = AsyncMock(return_value=_feed([]))
    coordinator, plan = _planned(hass, fetch, feed, days=2)
    caplog.set_level(logging.INFO, logger=_COORDINATOR_LOGGER)
    with patch("custom_components.nanit.coordinator.dt_util.utcnow") as now:
        now.return_value = at[0]
        await coordinator.async_refresh()
        now.return_value = at[1]
        await coordinator.async_refresh()
        assert (fetch.await_count, feed.await_count) == (1, 1)
        assert coordinator.data.state == SLEEP_STATE_ASLEEP

        # The plan ends: an enabled sensor goes unknown, still available.
        plan.days = 0
        now.return_value = at[2]
        await coordinator.async_refresh()

        assert (fetch.await_count, feed.await_count) == (1, 1)
        assert coordinator.last_update_success is True
        assert coordinator.data.state is None
        assert len(_plan_lines(caplog)) == 1

        # It comes back: the newest entries are read, not the hour's range
        # on top of the old log, and only the event since the lapse counts.
        plan.days = 30
        now.return_value = at[3]
        await coordinator.async_refresh()

    assert (fetch.await_count, feed.await_count) == (2, 1)
    assert coordinator.data.state == SLEEP_STATE_ASLEEP
    assert coordinator.data.event is not None
    assert coordinator.data.event.uid == "b"
    assert coordinator.sleep_window_days == 30
    lapse, renewal = _plan_lines(caplog)
    assert lapse.startswith("WARNING ")
    assert renewal.startswith("INFO ")
    assert plan.reads == [
        ACTIVITY_PLAN_RECHECK,
        ACTIVITY_PLAN_RECHECK,
        ACTIVITY_PLAN_RECHECK_LAPSED,
    ]


@pytest.mark.parametrize(("days", "enabled"), [(0, False), (2, True), (None, True)])
async def test_sensors_of_a_plan_without_sleep_tracking_are_added_disabled(
    hass: HomeAssistant, mock_nanit_client: MagicMock, days: int | None, enabled: bool
) -> None:
    """Setup on a lapsed account: the timeline still holds old events, not trusted."""
    entry = _entry(hass)
    entry.mock_state(hass, ConfigEntryState.SETUP_IN_PROGRESS)
    hub = NanitHub(hass, MagicMock(), entry)
    mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, days)]
    events = AsyncMock(return_value=[_event("a", "FELL_ASLEEP", _ts(120))])
    mock_nanit_client.async_get_activity_events = events
    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitActivityCoordinator", NanitActivityCoordinator),
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()

    activity = hub.camera_data[MOCK_BABY_1.camera_uid].activity_coordinator
    assert activity is not None
    assert NanitSleepStateSensor(activity).entity_registry_enabled_default is enabled
    assert NanitSleepStateSinceSensor(activity).entity_registry_enabled_default is enabled
    assert events.await_count == (0 if days == 0 else 1)
    await hub.async_close()


# --- the hub keeps each baby's window from the /babies reads it makes ---------


def _with_window(baby: Any, days: int | None) -> Any:
    return dataclasses.replace(baby, sleep_window_days=days)


async def test_the_hub_keeps_the_window_from_each_babies_read(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    hub = NanitHub(hass, MagicMock(), _entry(hass))
    mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, 0)]

    assert hub.sleep_window_days(MOCK_BABY_1.uid) is None
    await hub.async_get_babies_tolerant()
    assert hub.sleep_window_days(MOCK_BABY_1.uid) == 0

    # A read that leaves the baby out keeps what it had.
    mock_nanit_client.async_get_babies.return_value = []
    await hub.async_get_babies_tolerant()
    assert hub.sleep_window_days(MOCK_BABY_1.uid) == 0
    assert hub.sleep_window_days("someone_else") is None
    await hub.async_close()


async def test_the_hub_reads_babies_only_when_its_answer_is_old(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    hub = NanitHub(hass, MagicMock(), _entry(hass))
    reads = mock_nanit_client.async_get_babies_result
    mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, 0)]
    await hub.async_get_babies_tolerant()
    assert reads.await_count == 1

    # Fresh: no request.
    assert await hub.async_sleep_window_days(MOCK_BABY_1.uid, 360) == 0
    assert reads.await_count == 1

    # Old: one request, and its answer.
    hub._babies_fetched_at = hass.loop.time() - 361
    mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, 2)]
    assert await hub.async_sleep_window_days(MOCK_BABY_1.uid, 360) == 2
    assert reads.await_count == 2

    # A failed read keeps the window last read.
    hub._babies_fetched_at = hass.loop.time() - 361
    mock_nanit_client.async_get_babies.side_effect = NanitConnectionError("babies: x")
    assert await hub.async_sleep_window_days(MOCK_BABY_1.uid, 360) == 2

    # A rejected login is raised, for reauth.
    hub._babies_fetched_at = hass.loop.time() - 361
    mock_nanit_client.async_get_babies.side_effect = NanitAuthError("nope")
    with pytest.raises(NanitAuthError):
        await hub.async_sleep_window_days(MOCK_BABY_1.uid, 360)
    await hub.async_close()


async def test_with_tracking_the_plan_is_read_at_most_hourly(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    """The reader's recheck while the plan has sleep tracking: an hour, not more."""
    hub = NanitHub(hass, MagicMock(), _entry(hass))
    reads = mock_nanit_client.async_get_babies_result
    mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, 2)]
    await hub.async_get_babies_tolerant()

    hub._babies_fetched_at = hass.loop.time() - 3599
    await hub.async_sleep_window_days(MOCK_BABY_1.uid, ACTIVITY_PLAN_RECHECK)
    assert reads.await_count == 1

    hub._babies_fetched_at = hass.loop.time() - 3601
    await hub.async_sleep_window_days(MOCK_BABY_1.uid, ACTIVITY_PLAN_RECHECK)
    assert reads.await_count == 2
    await hub.async_close()


async def test_a_network_poll_tells_the_sleep_reader_the_plan_ended(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    """End to end on a real hub: the plan rides on /babies reads already made."""
    hub = NanitHub(hass, MagicMock(), _entry(hass))
    mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, 2)]
    events = AsyncMock(return_value=[_event("a", "FELL_ASLEEP", _ts(120))])
    mock_nanit_client.async_get_activity_events = events
    mock_nanit_client.async_get_activity_feed = AsyncMock(return_value=_feed([]))
    babies_reads = mock_nanit_client.async_get_babies_result
    network = NanitNetworkCoordinator(hass, _entry(hass), hub, MOCK_BABY_1)
    activity = NanitActivityCoordinator(hass, _entry(hass), hub, MOCK_BABY_1)

    await network.async_refresh()
    await activity.async_refresh()
    assert activity.data.state == SLEEP_STATE_ASLEEP

    mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, 0)]
    await network.async_refresh()
    await activity.async_refresh()

    assert activity.data.state is None
    assert events.await_count == 1
    # Only the network sensors' own polls read /babies.
    assert babies_reads.await_count == 2
    await hub.async_close()


# --- fixes from review: what a renewal shows, rows without the block, holds ---


def _age(hub: NanitHub, secs: float) -> None:
    """Pretend ``secs`` passed since the hub's newest /babies read."""
    assert hub._babies_fetched_at is not None
    hub._babies_fetched_at -= secs


async def test_a_renewal_does_not_bring_back_the_state_from_before_the_lapse(
    hass: HomeAssistant,
) -> None:
    """The timeline has nothing after a lapse, so its newest entries are all from before."""
    old = _event("a", "FELL_ASLEEP", _ts(5 * 24 * 60))
    fetch = AsyncMock(return_value=[old])
    coordinator, plan = _planned(hass, fetch, days=0)
    await coordinator.async_refresh()
    assert coordinator.data.state is None

    plan.days = 30
    await coordinator.async_refresh()
    assert fetch.await_count == 1
    assert coordinator.last_update_success is True
    assert coordinator.data.state is None

    # Nor at a later read of the newest entries.
    coordinator._last_seed = _ts(ACTIVITY_RESEED_INTERVAL / 60 + 1)
    await coordinator.async_refresh()
    assert fetch.await_count == 2
    assert coordinator.data.state is None


def _logged_nap_care(now: float) -> MagicMock:
    """A Care Log reader holding one nap logged by hand, and its listeners."""
    logged = CareLog(
        uid="s1",
        log_type="sleep",
        timestamp=now - 3600,
        baby_uid="baby_1",
        end_timestamp=now - 1800,
    )
    care = MagicMock(data=MagicMock(logged_sleep=(logged,)))
    care.listeners = []
    care.async_add_listener = lambda update: care.listeners.append(update) or (lambda: None)
    return care


async def test_the_summary_is_unknown_while_the_plan_has_no_sleep_tracking(
    hass: HomeAssistant,
) -> None:
    """An empty day would claim no naps; a logged nap would be taken back at the next poll."""
    now = dt_util.utcnow().timestamp()
    fetch = AsyncMock(return_value=[_event("a", "WOKE_UP", now - 7200)])
    coordinator, plan = _planned(hass, fetch, days=0)
    care = _logged_nap_care(now)
    coordinator._hub.care_log_coordinators = {"baby_1": care}
    await coordinator.async_refresh()
    seen: list[SleepStatus] = []
    coordinator.async_add_listener(lambda: seen.append(coordinator.data))

    coordinator.watch_care_logs(care)
    (update,) = care.listeners
    update()

    assert coordinator.data == SleepStatus()
    assert seen == []
    for description in SLEEP_DAY_SENSORS:
        sensor = NanitSleepDaySensor(coordinator, description)
        assert sensor.native_value is None, description.key
        assert sensor.extra_state_attributes is None, description.key

    # Back with the plan, the summary shows again. The camera's wake from
    # before the lapse was noticed doesn't count (#266), so the wake window
    # starts at the end of the logged nap.
    plan.days = 2
    fetch.return_value = [_event("b", "WOKE_UP", now - 600)]
    await coordinator.async_refresh()
    update()

    naps = NanitSleepDaySensor(
        coordinator, next(d for d in SLEEP_DAY_SENSORS if d.key == "naps_today")
    )
    assert naps.native_value == 1
    wake = NanitSleepDaySensor(
        coordinator, next(d for d in SLEEP_DAY_SENSORS if d.key == "wake_window_start")
    )
    assert wake.native_value == datetime.fromtimestamp(now - 1800, UTC)


async def test_a_row_without_the_block_does_not_end_the_lapse(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    """0, then a /babies row without subscription.limits: still lapsed."""
    hub = NanitHub(hass, MagicMock(), _entry(hass))
    mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, 0)]
    events = AsyncMock(return_value=[_event("a", "FELL_ASLEEP", _ts(3 * 24 * 60))])
    mock_nanit_client.async_get_activity_events = events
    mock_nanit_client.async_get_activity_feed = AsyncMock(return_value=_feed([]))
    network = NanitNetworkCoordinator(hass, _entry(hass), hub, MOCK_BABY_1)
    activity = NanitActivityCoordinator(hass, _entry(hass), hub, MOCK_BABY_1)
    await network.async_refresh()
    await activity.async_refresh()
    assert activity.data.state is None

    mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, None)]
    await network.async_refresh()
    await activity.async_refresh()

    assert hub.sleep_window_days(MOCK_BABY_1.uid) == 0
    assert activity.last_update_success, repr(activity.last_exception)
    assert activity.sleep_window_days == 0
    assert activity.data.state is None
    events.assert_not_awaited()
    await hub.async_close()


async def test_a_hold_from_before_the_lapse_ends_with_it(hass: HomeAssistant) -> None:
    fetch = AsyncMock(side_effect=NanitRequestRefused("Activity events fetch", 403))
    coordinator, plan = _planned(hass, fetch, days=2)
    await coordinator.async_refresh()
    assert coordinator.requests_held

    plan.days = 0
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    # Nothing is held while no timeline request goes out.
    assert not coordinator.requests_held
    assert coordinator.update_interval == timedelta(seconds=ACTIVITY_POLL_INTERVAL)

    plan.days = 30
    fetch.side_effect = None
    fetch.return_value = [_event("a", "FELL_ASLEEP", _ts(-1))]
    await coordinator.async_refresh()
    assert coordinator.last_update_success, repr(coordinator.last_exception)
    assert coordinator.data.state == SLEEP_STATE_ASLEEP


async def test_a_lapse_resets_a_throttled_interval(hass: HomeAssistant) -> None:
    fetch = AsyncMock(side_effect=NanitRateLimited("Activity events fetch", 7200))
    coordinator, plan = _planned(hass, fetch, days=2)
    await coordinator.async_refresh()
    assert coordinator.update_interval == timedelta(seconds=7200)

    plan.days = 0
    await coordinator.async_refresh()
    assert coordinator.update_interval == timedelta(seconds=ACTIVITY_POLL_INTERVAL)


async def test_an_empty_seed_after_a_renewal_shows_no_old_state(hass: HomeAssistant) -> None:
    """The log from before the lapse is forgotten, not carried over the renewal."""
    fetch = AsyncMock(side_effect=[[_event("a", "FELL_ASLEEP", _ts(60))], []])
    coordinator, plan = _planned(hass, fetch, days=2)
    await coordinator.async_refresh()
    assert coordinator.data.state == SLEEP_STATE_ASLEEP

    plan.days = 0
    await coordinator.async_refresh()
    plan.days = 2
    await coordinator.async_refresh()

    assert fetch.await_count == 2
    assert coordinator.data.state is None


async def test_the_plan_reaches_diagnostics_from_the_babies_row(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    hub = NanitHub(hass, MagicMock(), _entry(hass))
    mock_nanit_client.async_get_babies.return_value = [
        dataclasses.replace(
            MOCK_BABY_1,
            sleep_window_days=2,
            subscription_status="active",
            subscription_level="INSIGHTS_BASIC",
        )
    ]
    mock_nanit_client.async_get_activity_events = AsyncMock(return_value=[])
    activity = NanitActivityCoordinator(hass, _entry(hass), hub, MOCK_BABY_1)
    await hub.async_get_babies_tolerant()
    await activity.async_refresh()

    assert (activity.subscription_status, activity.subscription_level) == (
        "active",
        "INSIGHTS_BASIC",
    )
    await hub.async_close()


async def test_the_raw_babies_path_records_the_window(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    hub = NanitHub(hass, MagicMock(), _entry(hass))
    mock_nanit_client.async_get_babies_result.side_effect = KeyError("camera")
    raw = AsyncMock(
        return_value=_models.BabiesFetch(babies=(_with_window(MOCK_BABY_1, 0),), dropped=0)
    )
    with patch.object(hub, "_async_get_babies_raw", raw):
        await hub.async_get_babies_tolerant()

    assert hub.sleep_window_days(MOCK_BABY_1.uid) == 0
    await hub.async_close()


async def test_two_babies_share_one_babies_read(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    hub = NanitHub(hass, MagicMock(), _entry(hass))
    babies = [_with_window(MOCK_BABY_1, 0), _with_window(MOCK_BABY_2, 0)]
    gate = asyncio.Event()

    async def slow() -> list[Any]:
        await gate.wait()
        return babies

    mock_nanit_client.async_get_babies.side_effect = slow
    first = asyncio.ensure_future(hub.async_sleep_window_days(MOCK_BABY_1.uid, 360))
    second = asyncio.ensure_future(hub.async_sleep_window_days(MOCK_BABY_2.uid, 360))
    await asyncio.sleep(0)
    gate.set()

    assert (await first, await second) == (0, 0)
    assert mock_nanit_client.async_get_babies_result.await_count == 1
    await hub.async_close()


async def test_a_failed_babies_read_is_not_retried_at_every_poll(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    hub = NanitHub(hass, MagicMock(), _entry(hass))
    mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, 0)]
    await hub.async_get_babies_tolerant()
    reads = mock_nanit_client.async_get_babies_result
    _age(hub, 400)
    mock_nanit_client.async_get_babies.side_effect = NanitRateLimited("Babies fetch", None)

    assert await hub.async_sleep_window_days(MOCK_BABY_1.uid, 360) == 0
    assert await hub.async_sleep_window_days(MOCK_BABY_1.uid, 360) == 0
    assert reads.await_count == 2  # setup's, then one failed try

    _age(hub, 400)
    assert await hub.async_sleep_window_days(MOCK_BABY_1.uid, 360) == 0
    assert reads.await_count == 3
    await hub.async_close()


async def test_a_rejected_login_on_the_plan_read_starts_reauth(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    hub = NanitHub(hass, MagicMock(), _entry(hass))
    mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, 0)]
    activity = NanitActivityCoordinator(hass, _entry(hass), hub, MOCK_BABY_1)
    await hub.async_get_babies_tolerant()
    await activity.async_refresh()
    _age(hub, 400)
    mock_nanit_client.async_get_babies.side_effect = NanitAuthError("x")

    with pytest.raises(ConfigEntryAuthFailed):
        await activity._async_update_data()
    await hub.async_close()


@pytest.mark.parametrize(
    ("days", "network", "own_reads", "timeline"),
    [
        (0, True, 0, 0),  # lapsed, WiFi sensors polling
        (0, False, 6, 0),  # lapsed, WiFi sensors disabled: every second poll
        (2, True, 0, 13),  # active, WiFi sensors polling
        (2, False, 1, 13),  # active, WiFi sensors disabled: hourly
    ],
)
async def test_requests_over_an_hour(
    hass: HomeAssistant,
    mock_nanit_client: MagicMock,
    days: int,
    network: bool,
    own_reads: int,
    timeline: int,
) -> None:
    """Every request a real hub sends over 13 five-minute polls, per configuration."""
    hub = NanitHub(hass, MagicMock(), _entry(hass))
    mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, days)]
    events = AsyncMock(return_value=[_event("a", "FELL_ASLEEP", _ts(5))])
    feed = AsyncMock(return_value=_feed([]))
    mock_nanit_client.async_get_activity_events = events
    mock_nanit_client.async_get_activity_feed = feed
    net = NanitNetworkCoordinator(hass, _entry(hass), hub, MOCK_BABY_1)
    act = NanitActivityCoordinator(hass, _entry(hass), hub, MOCK_BABY_1)
    reads = mock_nanit_client.async_get_babies_result
    await hub.async_get_babies_tolerant()  # setup's read
    await act.async_refresh()  # the first poll, at setup
    base = reads.await_count
    net_reads = 0
    t0 = dt_util.utcnow()
    with patch("custom_components.nanit.coordinator.dt_util.utcnow") as now:
        for i in range(1, 14):
            _age(hub, ACTIVITY_POLL_INTERVAL)
            now.return_value = t0 + timedelta(seconds=ACTIVITY_POLL_INTERVAL * i)
            if network:
                await net.async_refresh()
                net_reads += 1
            await act.async_refresh()
            assert act.last_update_success, repr(act.last_exception)

    assert reads.await_count - base - net_reads == own_reads
    assert events.await_count + feed.await_count - (1 if days else 0) == timeline
    await hub.async_close()


# --- round three: blips, an active row without the window, a 429's wait -------


def _poll_at(t0: datetime, minutes: float) -> datetime:
    return t0 + timedelta(minutes=minutes)


async def test_a_brief_lapse_hides_nothing(hass: HomeAssistant) -> None:
    """One read saying 0 on a paid plan: once it is back, the timeline counts as it was."""
    t0 = dt_util.utcnow()
    asleep = _event("a", "FELL_ASLEEP", t0.timestamp() - 2 * 3600)
    fetch = AsyncMock(return_value=[asleep])
    feed = AsyncMock(return_value=_feed([]))
    coordinator, plan = _planned(hass, fetch, feed, days=2)
    with patch("custom_components.nanit.coordinator.dt_util.utcnow") as now:
        now.return_value = _poll_at(t0, 0)
        await coordinator.async_refresh()
        assert coordinator.data.state == SLEEP_STATE_ASLEEP
        plan.days = 0
        now.return_value = _poll_at(t0, 5)
        await coordinator.async_refresh()
        assert coordinator.data.state is None
        plan.days = 2
        now.return_value = _poll_at(t0, 10)
        await coordinator.async_refresh()
        assert coordinator.data.state == SLEEP_STATE_ASLEEP

        # A wake from just before the blip, which Nanit records late, counts.
        late = _event("w", "WOKE_UP", _poll_at(t0, 5).timestamp() - 300)
        feed.return_value = _feed([late])
        now.return_value = _poll_at(t0, 15)
        await coordinator.async_refresh()

    assert coordinator.data.state == SLEEP_STATE_AWAKE


async def test_a_lapse_of_the_forgiven_length_hides_the_events_before_it(
    hass: HomeAssistant,
) -> None:
    t0 = dt_util.utcnow()
    fetch = AsyncMock(return_value=[_event("a", "FELL_ASLEEP", t0.timestamp() - 2 * 3600)])
    coordinator, plan = _planned(hass, fetch, days=2)
    with patch("custom_components.nanit.coordinator.dt_util.utcnow") as now:
        now.return_value = _poll_at(t0, 0)
        await coordinator.async_refresh()
        plan.days = 0
        now.return_value = _poll_at(t0, 5)
        await coordinator.async_refresh()
        plan.days = 2
        now.return_value = _poll_at(t0, ACTIVITY_LAPSE_FORGIVEN / 60)
        await coordinator.async_refresh()

    assert fetch.await_count == 2
    assert coordinator.data.state is None


async def test_a_blip_after_a_long_lapse_keeps_its_floor(hass: HomeAssistant) -> None:
    """A forgiven blip doesn't bring back what an earlier real lapse hid."""
    t0 = dt_util.utcnow()
    old = _event("a", "FELL_ASLEEP", t0.timestamp() - 3 * 24 * 3600)
    fetch = AsyncMock(return_value=[old])
    coordinator, plan = _planned(hass, fetch, days=0)
    with patch("custom_components.nanit.coordinator.dt_util.utcnow") as now:
        now.return_value = _poll_at(t0, 0)
        await coordinator.async_refresh()  # lapsed at the first read
        plan.days = 2
        now.return_value = _poll_at(t0, 5)
        await coordinator.async_refresh()
        plan.days = 0
        now.return_value = _poll_at(t0, 10)
        await coordinator.async_refresh()  # a blip
        plan.days = 2
        now.return_value = _poll_at(t0, 15)
        await coordinator.async_refresh()

    assert fetch.await_count == 2
    assert coordinator.data.state is None


async def test_a_pre_lapse_event_from_the_last_hour_is_dropped_at_renewal(
    hass: HomeAssistant,
) -> None:
    """The stale event is minutes old, not days: the floor is the lapse, not an hour before."""
    t0 = dt_util.utcnow()
    fetch = AsyncMock(return_value=[_event("a", "FELL_ASLEEP", t0.timestamp() - 600)])
    coordinator, plan = _planned(hass, fetch, days=0)
    with patch("custom_components.nanit.coordinator.dt_util.utcnow") as now:
        now.return_value = _poll_at(t0, 0)
        await coordinator.async_refresh()
        plan.days = 2
        now.return_value = _poll_at(t0, 5)
        await coordinator.async_refresh()

    assert coordinator.data.state is None


async def test_the_hour_range_after_a_renewal_is_filtered_too(hass: HomeAssistant) -> None:
    t0 = dt_util.utcnow()
    stale = _event("a", "FELL_ASLEEP", t0.timestamp() - 600)
    fetch = AsyncMock(return_value=[])
    feed = AsyncMock(return_value=_feed([stale]))
    coordinator, plan = _planned(hass, fetch, feed, days=0)
    with patch("custom_components.nanit.coordinator.dt_util.utcnow") as now:
        now.return_value = _poll_at(t0, 0)
        await coordinator.async_refresh()
        plan.days = 2
        now.return_value = _poll_at(t0, 5)
        await coordinator.async_refresh()  # the newest entries (none)
        now.return_value = _poll_at(t0, 10)
        await coordinator.async_refresh()  # the hour's range

    assert feed.await_count == 1
    assert coordinator.data.state is None


async def test_the_hub_keeps_status_from_a_row_without_the_window(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    hub = NanitHub(hass, MagicMock(), _entry(hass))
    mock_nanit_client.async_get_babies.return_value = [
        dataclasses.replace(MOCK_BABY_1, sleep_window_days=None, subscription_status="active")
    ]
    await hub.async_get_babies_tolerant()

    assert hub.subscription(MOCK_BABY_1.uid) == ("active", None)
    await hub.async_close()


@pytest.mark.parametrize(
    ("minutes", "state"),
    [(25, SLEEP_STATE_ASLEEP), (29.99, SLEEP_STATE_ASLEEP), (30, None), (90, None)],
)
async def test_only_a_lapse_under_half_an_hour_is_forgiven(
    hass: HomeAssistant, minutes: int, state: str | None
) -> None:
    t0 = dt_util.utcnow()
    fetch = AsyncMock(return_value=[_event("a", "FELL_ASLEEP", t0.timestamp() - 2 * 3600)])
    coordinator, plan = _planned(hass, fetch, days=2)
    with patch("custom_components.nanit.coordinator.dt_util.utcnow") as now:
        now.return_value = _poll_at(t0, 0)
        await coordinator.async_refresh()
        plan.days = 0
        now.return_value = _poll_at(t0, 5)
        await coordinator.async_refresh()
        plan.days = 2
        now.return_value = _poll_at(t0, minutes)
        await coordinator.async_refresh()

    assert coordinator.data.state == state


# --- round four: a lapse is measured from the last answer that showed tracking --


def _hub_reading(
    hass: HomeAssistant, client: MagicMock, asleep_at: float
) -> tuple[NanitHub, NanitActivityCoordinator]:
    """A real hub whose babies show a paid plan, and a reader whose timeline says asleep."""
    hub = NanitHub(hass, MagicMock(), _entry(hass))
    client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, 2)]
    client.async_get_activity_events = AsyncMock(
        return_value=[_event("a", "FELL_ASLEEP", asleep_at)]
    )
    client.async_get_activity_feed = AsyncMock(return_value=_feed([]))
    return hub, NanitActivityCoordinator(hass, _entry(hass), hub, MOCK_BABY_1)


async def test_a_lapse_noticed_late_is_measured_from_the_last_answer_with_tracking(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    """WiFi sensors disabled: the plan is read hourly, so a long lapse is seen only briefly."""
    t0 = dt_util.utcnow()
    hub, activity = _hub_reading(hass, mock_nanit_client, t0.timestamp() - 2 * 3600)
    with patch("custom_components.nanit.coordinator.dt_util.utcnow") as now:
        now.return_value = t0
        await hub.async_get_babies_tolerant()  # setup's read
        await activity.async_refresh()
        assert activity.data.state == SLEEP_STATE_ASLEEP

        # The plan ends a minute later. The reader sees it at its hourly read.
        mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, 0)]
        minute = 0
        while not activity.sleep_tracking_off:
            minute += 5
            _age(hub, ACTIVITY_POLL_INTERVAL + 1)
            now.return_value = _poll_at(t0, minute)
            await activity.async_refresh()
        noticed = minute

        # Back a few minutes after it was noticed.
        mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, 2)]
        while activity.sleep_tracking_off:
            minute += 5
            _age(hub, ACTIVITY_POLL_INTERVAL + 1)
            now.return_value = _poll_at(t0, minute)
            await activity.async_refresh()

    assert noticed >= 60
    assert minute - noticed < ACTIVITY_LAPSE_FORGIVEN / 60
    assert activity.data.state is None
    await hub.async_close()


async def test_a_blip_between_fresh_answers_is_still_forgiven(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    """WiFi sensors polling: one answer says 0, the next says 2 again."""
    t0 = dt_util.utcnow()
    hub, activity = _hub_reading(hass, mock_nanit_client, t0.timestamp() - 2 * 3600)
    network = NanitNetworkCoordinator(hass, _entry(hass), hub, MOCK_BABY_1)
    with patch("custom_components.nanit.coordinator.dt_util.utcnow") as now:
        for minute, days in ((0, 2), (5, 0), (10, 2)):
            mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, days)]
            now.return_value = _poll_at(t0, minute)
            await network.async_refresh()
            await activity.async_refresh()
            assert activity.sleep_tracking_off is (days == 0)

    assert activity.data.state == SLEEP_STATE_ASLEEP
    await hub.async_close()


async def test_failed_reads_do_not_shorten_a_lapse(
    hass: HomeAssistant, mock_nanit_client: MagicMock, _mono: _Mono
) -> None:
    """An hour and more of failed reads, then a lapse seen for one poll: not a blip."""
    t0 = dt_util.utcnow()
    hub, activity = _hub_reading(hass, mock_nanit_client, t0.timestamp() - 2 * 3600)
    with patch("custom_components.nanit.coordinator.dt_util.utcnow") as now:
        now.return_value = t0
        await hub.async_get_babies_tolerant()
        await activity.async_refresh()

        mock_nanit_client.async_get_babies.side_effect = NanitConnectionError("babies: x")
        for minute in range(60, 100, 10):
            _age(hub, ACTIVITY_PLAN_RECHECK + 1)
            now.return_value = _poll_at(t0, minute)
            await activity.async_refresh()
        assert hub.tracking_seen_at(MOCK_BABY_1.uid) == t0.timestamp() + _mono.offset

        mock_nanit_client.async_get_babies.side_effect = None
        for minute, days in ((100, 0), (105, 2)):
            mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, days)]
            _age(hub, ACTIVITY_PLAN_RECHECK + 1)
            now.return_value = _poll_at(t0, minute)
            await activity.async_refresh()
            assert activity.sleep_tracking_off is (days == 0)

    assert activity.data.state is None
    await hub.async_close()


async def test_the_hub_notes_when_an_answer_last_showed_tracking(
    hass: HomeAssistant, mock_nanit_client: MagicMock, _mono: _Mono
) -> None:
    hub = NanitHub(hass, MagicMock(), _entry(hass))
    t0 = dt_util.utcnow()
    with patch("custom_components.nanit.coordinator.dt_util.utcnow") as now:
        for minute, days in ((0, 2), (5, 0), (10, None)):
            mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, days)]
            now.return_value = _poll_at(t0, minute)
            await hub.async_get_babies_tolerant()

    assert hub.tracking_seen_at(MOCK_BABY_1.uid) == t0.timestamp() + _mono.offset
    assert hub.tracking_seen_at("someone_else") is None
    await hub.async_close()


# --- round five: the lapse is measured on the loop's monotonic clock ----------


async def _answer_then_poll(
    network: NanitNetworkCoordinator,
    activity: NanitActivityCoordinator,
    client: MagicMock,
    now: MagicMock,
    t0: datetime,
    minute: float,
    days: int,
) -> None:
    """The WiFi sensors' poll reads a window of ``days``, then the sleep reader polls."""
    client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, days)]
    now.return_value = _poll_at(t0, minute)
    await network.async_refresh()
    await activity.async_refresh()


async def test_a_wall_clock_step_back_does_not_shorten_a_lapse(
    hass: HomeAssistant, mock_nanit_client: MagicMock, _mono: _Mono
) -> None:
    """A 90 minute lapse while the host clock is set back 65 minutes: not a blip."""
    t0 = dt_util.utcnow()
    hub, activity = _hub_reading(hass, mock_nanit_client, t0.timestamp() - 2 * 3600)
    network = NanitNetworkCoordinator(hass, _entry(hass), hub, MOCK_BABY_1)
    with patch("custom_components.nanit.coordinator.dt_util.utcnow") as now:
        await _answer_then_poll(network, activity, mock_nanit_client, now, t0, 0, 2)
        assert activity.data.state == SLEEP_STATE_ASLEEP
        await _answer_then_poll(network, activity, mock_nanit_client, now, t0, 5, 0)
        assert activity.sleep_tracking_off
        # 85 minutes on the loop's clock, 20 on the wall clock.
        _mono.offset += 65 * 60
        await _answer_then_poll(network, activity, mock_nanit_client, now, t0, 90 - 65, 2)

    assert activity.data.state is None
    await hub.async_close()


async def test_a_blip_after_hours_of_tracking_is_forgiven(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    """The lapse counts from the last answer with tracking, not the first."""
    t0 = dt_util.utcnow()
    hub, activity = _hub_reading(hass, mock_nanit_client, t0.timestamp() - 2 * 3600)
    network = NanitNetworkCoordinator(hass, _entry(hass), hub, MOCK_BABY_1)
    with patch("custom_components.nanit.coordinator.dt_util.utcnow") as now:
        for minute in range(0, 120, 5):
            await _answer_then_poll(network, activity, mock_nanit_client, now, t0, minute, 2)
        await _answer_then_poll(network, activity, mock_nanit_client, now, t0, 120, 0)
        assert activity.sleep_tracking_off
        await _answer_then_poll(network, activity, mock_nanit_client, now, t0, 125, 2)

    assert activity.data.state == SLEEP_STATE_ASLEEP
    await hub.async_close()


async def test_a_second_blip_is_measured_from_its_own_last_answer_with_tracking(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    t0 = dt_util.utcnow()
    hub, activity = _hub_reading(hass, mock_nanit_client, t0.timestamp() - 2 * 3600)
    network = NanitNetworkCoordinator(hass, _entry(hass), hub, MOCK_BABY_1)
    answers = [(0, 2), (5, 0), (10, 2), *[(m, 2) for m in range(15, 140, 5)], (140, 0), (145, 2)]
    with patch("custom_components.nanit.coordinator.dt_util.utcnow") as now:
        for minute, days in answers:
            await _answer_then_poll(network, activity, mock_nanit_client, now, t0, minute, days)

    assert activity.data.state == SLEEP_STATE_ASLEEP
    await hub.async_close()


async def test_the_floor_is_when_the_lapse_was_noticed(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    """WiFi sensors disabled: an event between the last answer with tracking and the
    hourly read that saw the lapse is from before it, and stays hidden after the renewal."""
    t0 = dt_util.utcnow()
    hub = NanitHub(hass, MagicMock(), _entry(hass))
    mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, 2)]
    asleep = _event("a", "FELL_ASLEEP", _poll_at(t0, 20).timestamp())
    mock_nanit_client.async_get_activity_events = AsyncMock(return_value=[])
    mock_nanit_client.async_get_activity_feed = AsyncMock(return_value=_feed([asleep]))
    activity = NanitActivityCoordinator(hass, _entry(hass), hub, MOCK_BABY_1)
    with patch("custom_components.nanit.coordinator.dt_util.utcnow") as now:
        now.return_value = t0
        await hub.async_get_babies_tolerant()
        await activity.async_refresh()
        minute = 0
        while not activity.sleep_tracking_off:
            minute += 5
            if minute == 40:
                mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, 0)]
            _age(hub, ACTIVITY_POLL_INTERVAL)
            now.return_value = _poll_at(t0, minute)
            await activity.async_refresh()
            if minute == 30:
                assert activity.data.state == SLEEP_STATE_ASLEEP

        mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, 2)]
        mock_nanit_client.async_get_activity_events.return_value = [asleep]
        while activity.sleep_tracking_off:
            minute += 5
            _age(hub, ACTIVITY_POLL_INTERVAL)
            now.return_value = _poll_at(t0, minute)
            await activity.async_refresh()

    assert activity.data.state is None
    await hub.async_close()


async def test_an_event_after_a_lapse_noticed_before_the_renewal_counts(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    """The floor is when the lapse was noticed, not the renewal poll."""
    t0 = dt_util.utcnow()
    hub, activity = _hub_reading(hass, mock_nanit_client, t0.timestamp() - 2 * 3600)
    network = NanitNetworkCoordinator(hass, _entry(hass), hub, MOCK_BABY_1)
    with patch("custom_components.nanit.coordinator.dt_util.utcnow") as now:
        await _answer_then_poll(network, activity, mock_nanit_client, now, t0, 0, 2)
        for minute in range(5, 120, 5):
            await _answer_then_poll(network, activity, mock_nanit_client, now, t0, minute, 0)
        mock_nanit_client.async_get_activity_events.return_value = [
            _event("a", "FELL_ASLEEP", t0.timestamp() - 2 * 3600),
            _event("b", "FELL_ASLEEP", _poll_at(t0, 118).timestamp()),
        ]
        await _answer_then_poll(network, activity, mock_nanit_client, now, t0, 120, 2)

    assert activity.data.state == SLEEP_STATE_ASLEEP
    assert activity.data.event is not None
    assert activity.data.event.uid == "b"
    await hub.async_close()


async def test_an_active_row_without_the_window_keeps_the_plan_read(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    """WiFi sensors disabled: after such a row the plan is still read, so a lapse is seen."""
    t0 = dt_util.utcnow()
    hub, activity = _hub_reading(hass, mock_nanit_client, t0.timestamp() - 2 * 3600)
    with patch("custom_components.nanit.coordinator.dt_util.utcnow") as now:
        now.return_value = t0
        await hub.async_get_babies_tolerant()
        await activity.async_refresh()
        mock_nanit_client.async_get_babies.return_value = [
            dataclasses.replace(MOCK_BABY_1, sleep_window_days=None, subscription_status="active")
        ]
        _age(hub, ACTIVITY_PLAN_RECHECK + 1)
        now.return_value = _poll_at(t0, 65)
        await activity.async_refresh()
        assert activity.sleep_window_days == 2

        reads = mock_nanit_client.async_get_babies_result
        base = reads.await_count
        mock_nanit_client.async_get_babies.return_value = [_with_window(MOCK_BABY_1, 0)]
        _age(hub, ACTIVITY_PLAN_RECHECK + 1)
        now.return_value = _poll_at(t0, 130)
        await activity.async_refresh()

    assert reads.await_count == base + 1
    assert activity.sleep_tracking_off
    await hub.async_close()
