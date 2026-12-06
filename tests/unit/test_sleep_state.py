"""Sleep state from the activity timeline: the coordinator, its summary and its sensors."""

from __future__ import annotations

import importlib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from aionanit.exceptions import (
    NanitAuthError,
    NanitConnectionError,
    NanitRateLimited,
    NanitRequestRefused,
)
from custom_components.nanit.const import ACTIVITY_EVENT_LIMIT, ACTIVITY_POLL_INTERVAL, DOMAIN
from custom_components.nanit.coordinator import (
    SLEEP_STATE_ASLEEP,
    SLEEP_STATE_AWAKE,
    SLEEP_STATE_OUT_OF_BED,
    NanitActivityCoordinator,
    SleepStatus,
    build_sleep_status,
    sleep_state_of,
)
from custom_components.nanit.hub import NanitHub
from custom_components.nanit.sensor import NanitSleepStateSensor, NanitSleepStateSinceSensor

from .conftest import MOCK_BABY_1, MOCK_EMAIL, mock_entry_data_v2

_models = importlib.import_module("aionanit.models")
ActivityEvent = _models.ActivityEvent
Baby = _models.Baby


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


def _coordinator(hass: HomeAssistant, fetch: AsyncMock) -> NanitActivityCoordinator:
    hub = MagicMock()
    hub.client.async_get_activity_events = fetch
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


# --- the summary ---------------------------------------------------------------


def test_newest_state_change_wins_whatever_the_order() -> None:
    events = [
        _event("b", "WOKE_UP", 200.0),
        _event("c", "MOTION", 300.0),
        _event("a", "FELL_ASLEEP", 100.0),
    ]
    status = build_sleep_status(events, None)

    assert status.state == SLEEP_STATE_AWAKE
    assert status.since == datetime.fromtimestamp(200.0, UTC)


def test_no_state_change_yet_is_unknown() -> None:
    status = build_sleep_status([_event("m", "MOTION", 1.0)], None)

    assert status.state is None
    assert status.since is None


def test_motion_filling_the_window_keeps_the_previous_state() -> None:
    previous = build_sleep_status([_event("a", "FELL_ASLEEP", 100.0)], None)
    noise = [_event(f"m{i}", "MOTION", 200.0 + i) for i in range(5)]

    status = build_sleep_status(noise, previous)

    assert status.state == SLEEP_STATE_ASLEEP
    assert status.event == previous.event


def test_a_newer_event_replaces_the_previous_state() -> None:
    previous = build_sleep_status([_event("a", "FELL_ASLEEP", 100.0)], None)

    status = build_sleep_status([_event("b", "REMOVED", 200.0)], previous)

    assert status.state == SLEEP_STATE_OUT_OF_BED


def test_an_older_late_event_does_not_replace_a_newer_one() -> None:
    previous = build_sleep_status([_event("b", "WOKE_UP", 200.0)], None)

    # Nanit recorded an older event late. The window is the newest entries
    # by their own time (checked against the live API), so the newer one is
    # still in it.
    status = build_sleep_status(
        [_event("a", "FELL_ASLEEP", 150.0), _event("b", "WOKE_UP", 200.0)], previous
    )

    assert status.state == SLEEP_STATE_AWAKE


def test_an_event_nanit_withdrew_is_dropped() -> None:
    previous = build_sleep_status(
        [_event("a", "FELL_ASLEEP", 100.0), _event("b", "WOKE_UP", 200.0)], None
    )

    # The window still reaches back past "b", which is gone.
    status = build_sleep_status([_event("a", "FELL_ASLEEP", 100.0)], previous)

    assert status.state == SLEEP_STATE_ASLEEP


def test_an_empty_fetch_keeps_the_previous_state() -> None:
    previous = build_sleep_status([_event("a", "FELL_ASLEEP", 100.0)], None)

    assert build_sleep_status([], previous).state == SLEEP_STATE_ASLEEP


# --- the coordinator ----------------------------------------------------------


async def test_poll_asks_for_the_newest_entries(hass: HomeAssistant) -> None:
    fetch = AsyncMock(return_value=[_event("a", "FELL_ASLEEP", 100.0)])
    coordinator = _coordinator(hass, fetch)

    await coordinator.async_refresh()

    fetch.assert_awaited_once_with("baby_1", ACTIVITY_EVENT_LIMIT)
    assert coordinator.data.state == SLEEP_STATE_ASLEEP


async def test_poll_carries_the_state_forward(hass: HomeAssistant) -> None:
    fetch = AsyncMock(
        side_effect=[[_event("a", "FELL_ASLEEP", 100.0)], [_event("m", "MOTION", 200.0)]]
    )
    coordinator = _coordinator(hass, fetch)

    await coordinator.async_refresh()
    await coordinator.async_refresh()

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
    fetch = AsyncMock(side_effect=[err, [_event("a", "WOKE_UP", 1.0)]])
    coordinator = _coordinator(hass, fetch)

    await coordinator.async_refresh()

    assert fetch.await_count == 1
    assert coordinator.last_update_success is False
    assert coordinator.update_interval == interval

    await coordinator.async_refresh()

    assert coordinator.update_interval == timedelta(seconds=ACTIVITY_POLL_INTERVAL)
    assert coordinator.data.state == SLEEP_STATE_AWAKE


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


@pytest.mark.parametrize("status", [None, SleepStatus()])
def test_sensors_are_unknown_without_a_state(status: SleepStatus | None) -> None:
    coordinator = _sensor_coordinator(status)

    assert NanitSleepStateSensor(coordinator).native_value is None
    assert NanitSleepStateSinceSensor(coordinator).native_value is None


# --- setup --------------------------------------------------------------------


async def test_failed_first_fetch_leaves_the_camera_without_sleep_sensors(
    hass: HomeAssistant, mock_nanit_client: MagicMock
) -> None:
    """An account Nanit refuses the timeline to still sets up, without sleep sensors."""
    hub = NanitHub(hass, MagicMock(), _entry(hass))
    activity = MagicMock(
        async_config_entry_first_refresh=AsyncMock(side_effect=ConfigEntryNotReady())
    )

    with (
        patch("custom_components.nanit.hub.NanitPushCoordinator") as push_cls,
        patch("custom_components.nanit.hub.NanitActivityCoordinator", return_value=activity),
    ):
        push_cls.return_value = MagicMock(async_setup=AsyncMock())
        await hub.async_setup()

    data = hub.camera_data[MOCK_BABY_1.camera_uid]
    assert data.activity_coordinator is None
    assert data.cloud_coordinator is not None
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
