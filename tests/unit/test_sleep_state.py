"""Sleep state from the activity timeline: the coordinator, its summary and its sensors."""

from __future__ import annotations

import asyncio
import importlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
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
from custom_components.nanit.const import (
    ACTIVITY_FEED_GAP,
    ACTIVITY_FEED_MAX_ROWS,
    ACTIVITY_FEED_WINDOW,
    ACTIVITY_POLL_INTERVAL,
    ACTIVITY_RESEED_INTERVAL,
    ACTIVITY_SEED_LIMIT,
    DOMAIN,
)
from custom_components.nanit.coordinator import NanitActivityCoordinator
from custom_components.nanit.diagnostics import async_get_config_entry_diagnostics
from custom_components.nanit.hub import NanitHub
from custom_components.nanit.sensor import NanitSleepStateSensor, NanitSleepStateSinceSensor
from custom_components.nanit.sleep_state import (
    SLEEP_STATE_ASLEEP,
    SLEEP_STATE_AWAKE,
    SLEEP_STATE_OUT_OF_BED,
    SleepStatus,
    sleep_state_of,
    sleep_status,
    update_sleep_log,
)

from .conftest import MOCK_BABY_1, MOCK_EMAIL, mock_entry_data_v2

_models = importlib.import_module("aionanit.models")
ActivityEvent = _models.ActivityEvent
ActivityFeed = _models.ActivityFeed
Baby = _models.Baby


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


def _entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, data=mock_entry_data_v2(), version=2, unique_id=MOCK_EMAIL
    )
    entry.add_to_hass(hass)
    return entry


def _coordinator(
    hass: HomeAssistant, fetch: AsyncMock, feed: AsyncMock | None = None
) -> NanitActivityCoordinator:
    hub = MagicMock()
    hub.client.async_get_activity_events = fetch
    hub.client.async_get_activity_feed = feed or AsyncMock(return_value=_feed([]))
    baby = Baby(uid="baby_1", name="Nursery", camera_uid="cam_1")
    return NanitActivityCoordinator(hass, _entry(hass), hub, baby)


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


# --- diagnostics --------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "has_state"),
    [
        (SleepStatus(event=_event("a", "FELL_ASLEEP", 1.0)), True),
        (SleepStatus(), False),
        (None, False),
    ],
)
async def test_diagnostics_report_only_whether_a_state_is_known(
    status: SleepStatus | None, has_state: bool
) -> None:
    activity = MagicMock(
        last_update_success=True,
        last_exception=None,
        update_interval=timedelta(seconds=ACTIVITY_POLL_INTERVAL),
        requests_held=False,
        data=status,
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
    }
