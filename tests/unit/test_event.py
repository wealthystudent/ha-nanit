"""Tests for the Nanit notification event entity."""

from __future__ import annotations

import asyncio
import copy
import math
import re
import sys
import time
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.event import DOMAIN as EVENT_DOMAIN
from homeassistant.components.event import EventEntity
from homeassistant.const import EVENT_STATE_CHANGED, STATE_UNAVAILABLE
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.setup import async_setup_component

from aionanit.models import CloudEvent
from custom_components.nanit import event as event_module
from custom_components.nanit.const import CLOUD_EVENT_WINDOW, DOMAIN
from custom_components.nanit.coordinator import NanitCloudCoordinator
from custom_components.nanit.event import NanitNotificationEvent

from .conftest import MOCK_BABY_1
from .harness import (
    MockConfigEntry,
    MockEntityPlatform,
    async_fire_time_changed,
    mock_restore_cache_with_extra_data,
)

ENTITY_ID = "event.nursery_notification"


def _message(message_id: int | None, kind: Any = "MOTION", age: float = 5.0) -> CloudEvent:
    return CloudEvent(
        event_type=kind,
        timestamp=time.time() - age,
        baby_uid=MOCK_BABY_1.uid,
        message_id=message_id,
    )


class _Fired:
    """The events that reach a state trigger, as (event type, extra attributes).

    Follows HA's state trigger, as the README automation uses it: a change
    from or to unavailable, and the state the entity is added with, trigger
    nothing, and only a change of the state string itself counts.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        hass.bus.async_listen(EVENT_STATE_CHANGED, self._on_change)

    @callback
    def _on_change(self, event: Event[Any]) -> None:
        if event.data["entity_id"] != ENTITY_ID:
            return
        old: State | None = event.data["old_state"]
        new: State | None = event.data["new_state"]
        if (
            old is None
            or new is None
            or STATE_UNAVAILABLE in (old.state, new.state)
            or old.state == new.state
        ):
            return
        extra = {
            k: v
            for k, v in new.attributes.items()
            if k not in ("event_type", "event_types", "friendly_name", "icon")
        }
        self.events.append((new.attributes["event_type"], extra))


async def _setup(
    hass: HomeAssistant, data: list[CloudEvent] | None
) -> tuple[NanitCloudCoordinator, _Fired]:
    coordinator, fired, _ = await _setup_entity(hass, data)
    return coordinator, fired


async def _setup_entity(
    hass: HomeAssistant, data: list[CloudEvent] | None
) -> tuple[NanitCloudCoordinator, _Fired, NanitNotificationEvent]:
    assert await async_setup_component(hass, EVENT_DOMAIN, {})
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    coordinator = NanitCloudCoordinator(hass, entry, MagicMock(), MOCK_BABY_1)
    if data is not None:
        coordinator.async_set_updated_data(data)
    fired = _Fired(hass)
    entity = NanitNotificationEvent(coordinator)
    entity.entity_id = ENTITY_ID
    platform = MockEntityPlatform(
        hass, domain=EVENT_DOMAIN, platform_name=DOMAIN, platform=event_module
    )
    await platform.async_add_entities([entity])
    await hass.async_block_till_done()
    return coordinator, fired, entity


# On HA before 2026.8 (CI's oldest supported version) the events of one poll
# fire EVENT_GAP apart. Tests that don't look at the spacing let it pass.
_SPACED = event_module.EVENT_GAP > 0


async def _poll(
    hass: HomeAssistant,
    coordinator: NanitCloudCoordinator,
    data: list,
    *,
    spaced: bool = _SPACED,
) -> None:
    coordinator.async_set_updated_data(data)
    await hass.async_block_till_done()
    for _ in data if spaced else ():
        await asyncio.sleep(event_module.EVENT_GAP * 2)
        await hass.async_block_till_done()


async def _fail(hass: HomeAssistant, coordinator: NanitCloudCoordinator) -> None:
    coordinator.async_set_update_error(UpdateFailed("down"))
    await hass.async_block_till_done()


async def _readme_automation_runs(hass: HomeAssistant) -> list[str]:
    """Set up the README's automation for motion and for sound; return their runs."""
    readme = (Path(__file__).parents[2] / "README.md").read_text(encoding="utf-8")
    (block,) = (b for b in re.findall(r"```yaml\n(.*?)```", readme, re.S) if ENTITY_ID in b)
    automations = []
    for kind in ("motion", "sound"):
        automation = copy.deepcopy(yaml.safe_load(block))
        automation["alias"] = kind
        automation["conditions"][0]["state"] = kind
        automation["actions"] = [{"event": "readme_run", "event_data": {"kind": kind}}]
        automations.append(automation)
    assert await async_setup_component(hass, "automation", {"automation": automations})
    await hass.async_block_till_done()
    runs: list[str] = []

    @callback
    def _on_run(event: Event[Any]) -> None:
        runs.append(event.data["kind"])

    hass.bus.async_listen("readme_run", _on_run)
    return runs


@pytest.fixture
def ha_before_2026_8(monkeypatch: pytest.MonkeyPatch) -> None:
    """Take away the 1 ms step HA 2026.8 added to each event's timestamp."""
    monkeypatch.setattr(sys.modules[EventEntity.__module__], "timedelta", lambda **_: timedelta(0))
    monkeypatch.setattr(event_module, "EVENT_GAP", 0.01)


async def test_messages_there_at_startup_never_fire(hass: HomeAssistant) -> None:
    first = [_message(11, "SOUND"), _message(10)]
    coordinator, fired = await _setup(hass, first)

    await _poll(hass, coordinator, first)

    assert fired.events == []
    assert hass.states.get(ENTITY_ID).state == "unknown"


async def test_a_new_message_fires_once(hass: HomeAssistant) -> None:
    coordinator, fired = await _setup(hass, [_message(10)])

    newer = [_message(11, "SOUND"), _message(10)]
    await _poll(hass, coordinator, newer)
    await _poll(hass, coordinator, newer)
    await _fail(hass, coordinator)
    await _poll(hass, coordinator, newer)

    assert fired.events == [("sound", {})]
    state = hass.states.get(ENTITY_ID)
    assert state.attributes["event_types"] == [
        "motion",
        "sound",
        "temperature",
        "humidity",
        "other",
    ]


async def test_new_messages_fire_oldest_first_one_per_kind(hass: HomeAssistant) -> None:
    coordinator, fired = await _setup(hass, [_message(10)])

    await _poll(
        hass,
        coordinator,
        [
            _message(15, "MOTION"),
            _message(14, "humidity"),
            _message(13, "MOTION"),
            _message(12, "TEMPERATURE"),
            _message(10),
        ],
    )

    assert fired.events == [("temperature", {}), ("motion", {}), ("humidity", {})]


async def test_an_unknown_type_fires_as_other(hass: HomeAssistant) -> None:
    coordinator, fired = await _setup(hass, [])

    await _poll(
        hass,
        coordinator,
        [
            _message(4, "<b>x</b>"),
            _message(3, None),
            _message(2, "TODDLER_LEFT_THE_BED"),
            _message(1, "baby_standing"),
        ],
    )

    assert fired.events == [
        ("other", {"nanit_type": "BABY_STANDING"}),
        ("other", {"nanit_type": "TODDLER_LEFT_THE_BED"}),
        ("other", {}),
    ]


async def test_an_old_message_does_not_fire(hass: HomeAssistant) -> None:
    """With nothing in the list at startup, a list that shows up later is mostly old."""
    coordinator, fired = await _setup(hass, [])

    await _poll(
        hass,
        coordinator,
        [_message(2, "SOUND"), _message(1, age=CLOUD_EVENT_WINDOW + 60)],
    )

    assert fired.events == [("sound", {})]


async def test_messages_without_id_or_usable_time_or_older_id_do_not_fire(
    hass: HomeAssistant,
) -> None:
    coordinator, fired = await _setup(hass, [_message(10)])
    no_time = CloudEvent(
        event_type="SOUND", timestamp="soon", baby_uid=MOCK_BABY_1.uid, message_id=12
    )
    not_finite = [
        CloudEvent(event_type="SOUND", timestamp=t, baby_uid=MOCK_BABY_1.uid, message_id=i)
        for i, t in ((13, math.nan), (14, math.inf))
    ]

    await _poll(
        hass,
        coordinator,
        [*not_finite, no_time, _message(None, "SOUND"), _message(9), _message(10)],
    )
    await _poll(hass, coordinator, [_message(11), no_time, _message(10)])

    assert fired.events == []


async def test_first_list_after_a_failed_start_does_not_fire(hass: HomeAssistant) -> None:
    coordinator, fired = await _setup(hass, None)

    await _poll(hass, coordinator, [_message(10)])
    await _poll(hass, coordinator, [_message(11), _message(10)])

    assert fired.events == [("motion", {})]


async def test_restart_keeps_the_last_event_and_fires_nothing_old(hass: HomeAssistant) -> None:
    fired_at = "2026-11-30T21:00:00.000+00:00"
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(ENTITY_ID, fired_at),
                {"last_event_type": "sound", "last_event_attributes": None},
            )
        ],
    )
    coordinator, fired = await _setup(hass, [_message(11, "SOUND"), _message(10)])

    await _poll(hass, coordinator, [_message(11, "SOUND"), _message(10)])

    assert fired.events == []
    state = hass.states.get(ENTITY_ID)
    assert state.state == fired_at
    assert state.attributes["event_type"] == "sound"


@pytest.mark.parametrize("skew", [timedelta(minutes=-2), timedelta(minutes=2)])
async def test_a_skewed_clock_still_fires_once(hass: HomeAssistant, skew: timedelta) -> None:
    """Nanit's clock a little off from Home Assistant's changes nothing: ids decide."""
    coordinator, fired = await _setup(hass, [_message(10)])
    skewed = _message(11, age=-skew.total_seconds())

    await _poll(hass, coordinator, [skewed, _message(10)])
    await _poll(hass, coordinator, [skewed, _message(10)])

    assert fired.events == [("motion", {})]


async def test_the_readme_automation_runs_once_for_each_new_kind(hass: HomeAssistant) -> None:
    coordinator, _ = await _setup(hass, [_message(10)])
    runs = await _readme_automation_runs(hass)

    newer = [_message(12, "MOTION"), _message(11, "SOUND"), _message(10)]
    await _poll(hass, coordinator, newer)
    await _poll(hass, coordinator, newer)

    assert runs == ["sound", "motion"]


async def test_a_message_in_the_poll_after_a_failure_reaches_automations(
    hass: HomeAssistant,
) -> None:
    coordinator, fired = await _setup(hass, [_message(10)])
    runs = await _readme_automation_runs(hass)

    await _fail(hass, coordinator)
    assert hass.states.get(ENTITY_ID).state == STATE_UNAVAILABLE
    await _poll(hass, coordinator, [_message(11, "SOUND"), _message(10)])
    await _fail(hass, coordinator)
    await _poll(hass, coordinator, [_message(11, "SOUND"), _message(10)])

    assert runs == ["sound"]
    assert fired.events == [("sound", {})]


@pytest.mark.usefixtures("ha_before_2026_8")
@pytest.mark.parametrize(
    ("gap", "expected"),
    [
        pytest.param(
            0.0,
            ["sound"],
            marks=pytest.mark.skipif(
                _SPACED, reason="the fixture stands in for HA before 2026.8, not needed on it"
            ),
        ),
        (0.01, ["sound", "motion"]),
    ],
)
async def test_two_kinds_in_one_poll_both_run_before_ha_2026_8(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
    gap: float,
    expected: list[str],
) -> None:
    """With the clock still, events fired at once share a state; spaced, each counts."""
    monkeypatch.setattr(event_module, "EVENT_GAP", gap)
    coordinator, _ = await _setup(hass, [_message(10)])
    runs = await _readme_automation_runs(hass)

    await _poll(
        hass,
        coordinator,
        [_message(12, "MOTION"), _message(11, "SOUND"), _message(10)],
        spaced=False,
    )
    assert runs == ["sound"]
    freezer.tick(timedelta(milliseconds=10))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert runs == expected


@pytest.mark.usefixtures("ha_before_2026_8")
async def test_spaced_events_are_dropped_once_unavailable(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    coordinator, fired = await _setup(hass, [_message(10)])

    await _poll(
        hass,
        coordinator,
        [_message(12, "MOTION"), _message(11, "SOUND"), _message(10)],
        spaced=False,
    )
    await _fail(hass, coordinator)
    freezer.tick(timedelta(milliseconds=10))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    await _poll(
        hass,
        coordinator,
        [_message(12, "MOTION"), _message(11, "SOUND"), _message(10)],
        spaced=False,
    )
    freezer.tick(timedelta(milliseconds=10))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert fired.events == [("sound", {})]


@pytest.mark.usefixtures("ha_before_2026_8")
async def test_spaced_events_are_cancelled_on_remove(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    coordinator, fired, entity = await _setup_entity(hass, [_message(10)])

    await _poll(
        hass,
        coordinator,
        [_message(12, "MOTION"), _message(11, "SOUND"), _message(10)],
        spaced=False,
    )
    await entity.async_remove()
    freezer.tick(timedelta(milliseconds=10))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert fired.events == [("sound", {})]
    assert entity._cancel_next is None
    assert not entity._queued


async def test_only_cameras_with_a_cloud_coordinator_get_one(hass: HomeAssistant) -> None:
    with_cloud = MagicMock(cloud_coordinator=MagicMock(baby=MOCK_BABY_1))
    without = MagicMock(cloud_coordinator=None)
    entry = MagicMock(runtime_data=MagicMock(cameras={"a": with_cloud, "b": without}))
    add = MagicMock()

    await event_module.async_setup_entry(hass, entry, add)

    entities = list(add.call_args.args[0])
    assert [e.unique_id for e in entities] == ["cam_1_cloud_notification"]
