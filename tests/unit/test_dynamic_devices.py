"""Devices added to the Nanit account after setup appear without a reload."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import dt as dt_util

from aionanit.exceptions import NanitAuthError, NanitConnectionError
from aionanit.models import AccountSpeaker, Baby
from custom_components.nanit.baby_code import baby_code
from custom_components.nanit.const import (
    CONF_MANUAL_SPEAKERS,
    CONF_READ_ONLY,
    CONF_UNPAIRED_SPEAKERS,
    DOMAIN,
)
from custom_components.nanit.coordinator import NanitNetworkCoordinator
from custom_components.nanit.device_links import async_get_device
from custom_components.nanit.hub import NanitDevices, NanitHub, new_devices_signal

from .conftest import MOCK_EMAIL, mock_entry_data_v2
from .harness import MockConfigEntry, async_fire_time_changed
from .test_via_device_e2e import (  # noqa: F401
    BABY,
    _make_camera,
    _make_sound_light,
    camera_fails,
    nanit_env,
)

NEW_CAMERA_BABY = Baby(uid="baby_6", name="Playroom", camera_uid="cam_6")
NEW_SPEAKER_BABY = Baby(uid="baby_7", name="Den", camera_uid="", speaker_uid="spk_7")
CAMERA_ONLY_BABY = Baby(uid="baby_4", name="Nursery", camera_uid="cam_4")
NEW_CAMERA_BABY_ONLINE = dataclasses.replace(NEW_CAMERA_BABY, camera_connected=True)
SECOND_CAMERA_BABY = Baby(uid="baby_8", name="Guest room", camera_uid="cam_8")


def _entry(hass: HomeAssistant, *, read_only: bool = False) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=mock_entry_data_v2(),
        options={CONF_READ_ONLY: True} if read_only else {},
        version=2,
        minor_version=3,
        unique_id=MOCK_EMAIL,
    )
    entry.add_to_hass(hass)
    return entry


async def _setup(hass: HomeAssistant, entry: MockConfigEntry) -> NanitHub:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry.runtime_data.hub


async def _seen(hass: HomeAssistant, hub: NanitHub, babies: list[Baby]) -> None:
    """Hand the hub a device list, as a camera's network poll does."""
    hub.async_device_list_seen(babies)
    await hass.async_block_till_done(wait_background_tasks=True)


def _entities_of(hass: HomeAssistant, entry: MockConfigEntry, uid: str) -> list[er.RegistryEntry]:
    device = async_get_device(dr.async_get(hass), (DOMAIN, uid), entry.entry_id)
    if device is None:
        return []
    return er.async_entries_for_device(
        er.async_get(hass), device.id, include_disabled_entities=True
    )


def _all_entities(hass: HomeAssistant, entry: MockConfigEntry) -> set[str]:
    return {
        e.unique_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }


async def test_new_camera_is_added_without_a_reload(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A baby with a camera in a later device list gets its entities, care logs included."""
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    assert _entities_of(hass, entry, "cam_6") == []

    caplog.set_level(logging.WARNING)
    with patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload:
        await _seen(hass, hub, [BABY, NEW_CAMERA_BABY])
    reload.assert_not_awaited()

    assert entry.state is ConfigEntryState.LOADED
    assert "cam_6" in hub.camera_data
    domains = {e.domain for e in _entities_of(hass, entry, "cam_6")}
    assert {"camera", "sensor", "binary_sensor", "event", "switch", "light", "button"} <= domains
    assert "media_player" in domains
    # The care log sensors and calendar of the new baby, on its camera's device.
    code = baby_code(NEW_CAMERA_BABY.uid)
    unique_ids = {e.unique_id for e in _entities_of(hass, entry, "cam_6")}
    assert f"{entry.entry_id}_{code}_last_feeding" in unique_ids
    assert f"{entry.entry_id}_{code}_care_log_calendar" in unique_ids
    assert (
        hub.camera_data["cam_6"].care_log_coordinator
        is (hub.care_log_coordinators[NEW_CAMERA_BABY.uid])
    )
    assert NEW_CAMERA_BABY in hub.babies
    assert "cam_6" in hub.live_device_uids
    camera_entity = next(e for e in _entities_of(hass, entry, "cam_6") if e.domain == "camera")
    assert hass.states.get(camera_entity.entity_id) is not None
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not errors, [r.getMessage() for r in errors]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_repeated_device_lists_add_nothing_twice(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """Every later poll lists the device again; it is set up once."""
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    await _seen(hass, hub, [BABY, NEW_CAMERA_BABY, NEW_SPEAKER_BABY])
    after_first = _all_entities(hass, entry)
    calls = nanit_env.camera.call_count

    for _ in range(3):
        await _seen(hass, hub, [BABY, NEW_CAMERA_BABY, NEW_SPEAKER_BABY])
    # A poll that arrives while devices are still being added waits for the next.
    hub.async_device_list_seen([BABY, NEW_CAMERA_BABY])
    hub.async_device_list_seen([BABY, NEW_CAMERA_BABY])
    await hass.async_block_till_done(wait_background_tasks=True)

    assert _all_entities(hass, entry) == after_first
    assert nanit_env.camera.call_count == calls
    assert set(hub.camera_data) == {"cam_4", "cam_6"}
    assert set(hub.speaker_data) == {"spk_4", "spk_7"}

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_concurrent_polls_set_a_device_up_once(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """Two cameras' network polls landing during a setup set the new devices up once."""
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    gate = asyncio.Event()
    slow = _make_camera("cam_6", "baby_6", fail=False)
    slow.async_start = AsyncMock(side_effect=gate.wait)
    nanit_env.camera.side_effect = lambda **_kw: slow

    hub.async_device_list_seen([BABY, NEW_CAMERA_BABY])
    await asyncio.sleep(0)
    hub.async_device_list_seen([BABY, NEW_CAMERA_BABY])
    gate.set()
    await hass.async_block_till_done(wait_background_tasks=True)

    cameras = [c for c in nanit_env.camera.call_args_list if c.kwargs["uid"] == "cam_6"]
    assert len(cameras) == 1
    calendars = [e for e in _entities_of(hass, entry, "cam_6") if e.domain == "calendar"]
    assert len(calendars) == 1

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_new_speaker_is_added_without_a_reload(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """A Sound & Light Machine of a new baby gets its entities and its pairing is saved."""
    entry = _entry(hass)
    hub = await _setup(hass, entry)

    await _seen(hass, hub, [BABY, NEW_SPEAKER_BABY])

    assert "spk_7" in hub.speaker_data
    domains = {e.domain for e in _entities_of(hass, entry, "spk_7")}
    assert {"switch", "number", "select", "light", "sensor", "binary_sensor"} <= domains
    assert entry.data["speaker_uid_map"]["baby_7"] == "spk_7"
    assert hub.speaker_uid_map["baby_7"] == "spk_7"
    assert "spk_7" in hub.live_device_uids
    # A baby without a camera gets its care log entities on a device of its own.
    code = baby_code(NEW_SPEAKER_BABY.uid)
    assert f"{entry.entry_id}_{code}_last_feeding" in _all_entities(hass, entry)
    speaker = async_get_device(dr.async_get(hass), (DOMAIN, "spk_7"), entry.entry_id)
    assert speaker is not None and speaker.via_device_id is None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_speaker_newly_paired_to_a_known_baby_links_to_its_camera(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """A machine paired to a baby already set up joins that baby's camera."""
    nanit_env.async_get_babies.return_value = [CAMERA_ONLY_BABY]
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    assert hub.speaker_data == {}
    entities_before = _all_entities(hass, entry)

    await _seen(hass, hub, [BABY])

    assert set(hub.speaker_data) == {"spk_4"}
    dev_reg = dr.async_get(hass)
    camera = async_get_device(dev_reg, (DOMAIN, "cam_4"), entry.entry_id)
    speaker = async_get_device(dev_reg, (DOMAIN, "spk_4"), entry.entry_id)
    assert camera is not None and speaker is not None
    assert speaker.via_device_id == camera.id
    # Nothing of the camera or the baby's care logs is added again.
    added = _all_entities(hass, entry) - entities_before
    assert added and all(uid.startswith("spk_4_") for uid in added)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_read_only_mode_adds_no_controls(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """In read-only mode a new device gets only the observing entities."""
    entry = _entry(hass, read_only=True)
    hub = await _setup(hass, entry)

    await _seen(hass, hub, [BABY, NEW_CAMERA_BABY, NEW_SPEAKER_BABY])

    camera_entities = _entities_of(hass, entry, "cam_6")
    domains = {e.domain for e in camera_entities} | {
        e.domain for e in _entities_of(hass, entry, "spk_7")
    }
    assert domains <= {"sensor", "binary_sensor", "event", "camera", "calendar"}
    assert "camera" in domains
    assert any(e.unique_id == "cam_6_camera_power" for e in camera_entities)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_unload_cleans_up_added_devices(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """Devices added after setup stop with the entry, and no listener outlives it."""
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    await _seen(hass, hub, [BABY, NEW_CAMERA_BABY, NEW_SPEAKER_BABY])
    camera = hub.camera_data["cam_6"].camera
    sound_light = hub.speaker_data["spk_7"].sound_light
    camera_entity = next(e for e in _entities_of(hass, entry, "cam_6") if e.domain == "camera")
    care_log = hub.care_log_coordinators[NEW_CAMERA_BABY.uid]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    camera.async_stop.assert_awaited()
    sound_light.async_stop.assert_awaited()
    care_log.async_shutdown.assert_awaited()
    assert hub.camera_data == {}
    assert hub.speaker_data == {}
    assert hub.care_log_coordinators == {}
    assert hass.states.get(camera_entity.entity_id).state == STATE_UNAVAILABLE
    # The platforms no longer listen: a late signal adds nothing.
    before = _all_entities(hass, entry)
    async_dispatcher_send(hass, new_devices_signal(entry.entry_id), NanitDevices())
    await hass.async_block_till_done()
    assert _all_entities(hass, entry) == before


async def test_unload_while_adding_stops_the_new_camera(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """An unload during a device's setup cancels it and stops the half-started camera."""
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    started = asyncio.Event()
    slow = _make_camera("cam_6", "baby_6", fail=False)

    async def _hang() -> None:
        started.set()
        await asyncio.Event().wait()

    slow.async_start = AsyncMock(side_effect=_hang)
    nanit_env.camera.side_effect = lambda **_kw: slow

    hub.async_device_list_seen([BABY, NEW_CAMERA_BABY])
    await started.wait()
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    slow.async_stop.assert_awaited()
    assert _entities_of(hass, entry, "cam_6") == []
    assert hub.camera_data == {}


async def test_new_camera_that_fails_is_retried_in_place(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """A new camera that can't connect is retried without a reload once Nanit reports it."""
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    nanit_env.camera.side_effect = lambda **kw: _make_camera(kw["uid"], kw["baby_uid"], fail=True)

    await _seen(hass, hub, [BABY, NEW_CAMERA_BABY])

    assert "cam_6" not in hub.camera_data
    assert "cam_6" in hub.failed_camera_uids
    assert ir.async_get(hass).async_get_issue(DOMAIN, "camera_connection_failed_cam_6")
    assert _entities_of(hass, entry, "cam_6") == []
    # The baby's care logs are still added, on a device of their own.
    code = baby_code(NEW_CAMERA_BABY.uid)
    assert f"{entry.entry_id}_{code}_last_feeding" in _all_entities(hass, entry)
    # Not tried again while Nanit doesn't report it connected.
    calls = nanit_env.camera.call_count
    await _seen(hass, hub, [BABY, NEW_CAMERA_BABY])
    await _seen(hass, hub, [BABY, dataclasses.replace(NEW_CAMERA_BABY, camera_connected=False)])
    assert nanit_env.camera.call_count == calls

    nanit_env.camera.side_effect = lambda **kw: _make_camera(kw["uid"], kw["baby_uid"], fail=False)
    with patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload:
        await _seen(hass, hub, [BABY, NEW_CAMERA_BABY_ONLINE])
    reload.assert_not_awaited()

    assert "cam_6" in hub.camera_data
    assert hub.failed_camera_uids == set()
    assert ir.async_get(hass).async_get_issue(DOMAIN, "camera_connection_failed_cam_6") is None
    assert {e.domain for e in _entities_of(hass, entry, "cam_6")} >= {"camera", "sensor"}
    assert (
        hub.camera_data["cam_6"].care_log_coordinator
        is (hub.care_log_coordinators[NEW_CAMERA_BABY.uid])
    )

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_a_new_camera_is_retried_in_place_once(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """A retry that fails again is left for the next reload, and reloads nothing itself."""
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    nanit_env.camera.side_effect = lambda **kw: _make_camera(kw["uid"], kw["baby_uid"], fail=True)
    await _seen(hass, hub, [BABY, NEW_CAMERA_BABY])

    with patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload:
        await _seen(hass, hub, [BABY, NEW_CAMERA_BABY_ONLINE])
        assert "cam_6" in hub.failed_camera_uids
        calls = nanit_env.camera.call_count
        for minutes in (6, 12):
            await _seen(hass, hub, [BABY, NEW_CAMERA_BABY_ONLINE])
            # The hub's own check doesn't fetch for it either.
            hub._device_list_seen_at = None
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=minutes))
            await hass.async_block_till_done(wait_background_tasks=True)
    reload.assert_not_awaited()
    assert nanit_env.camera.call_count == calls
    assert "cam_6" not in hub.camera_data
    assert hub._pending_camera_retries() == set()

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_a_retry_that_fails_otherwise_still_counts_as_failed(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """An unexpected error on the in-place retry keeps the camera failed, with its issue."""
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    nanit_env.camera.side_effect = lambda **kw: _make_camera(kw["uid"], kw["baby_uid"], fail=True)
    await _seen(hass, hub, [BABY, NEW_CAMERA_BABY])
    broken = _make_camera("cam_6", "baby_6", fail=False)
    broken.async_start = AsyncMock(side_effect=RuntimeError("bug"))
    nanit_env.camera.side_effect = lambda **_kw: broken

    with patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload:
        await _seen(hass, hub, [BABY, NEW_CAMERA_BABY_ONLINE])
        calls = nanit_env.camera.call_count
        await _seen(hass, hub, [BABY, NEW_CAMERA_BABY_ONLINE])
    reload.assert_not_awaited()

    assert nanit_env.camera.call_count == calls
    assert "cam_6" not in hub.camera_data
    assert "cam_6" in hub.failed_camera_uids
    assert ir.async_get(hass).async_get_issue(DOMAIN, "camera_connection_failed_cam_6")
    broken.async_stop.assert_awaited()

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_a_retried_camera_keeps_one_subscription(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """The client hands the retry the same camera; the failed attempt no longer listens."""
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    camera = _make_camera("cam_6", "baby_6", fail=True)
    live: list[Any] = []

    def _subscribe(callback: Any) -> Any:
        live.append(callback)
        return lambda: live.remove(callback)

    camera.subscribe = MagicMock(side_effect=_subscribe)
    nanit_env.camera.side_effect = lambda **_kw: camera
    await _seen(hass, hub, [BABY, NEW_CAMERA_BABY])
    assert "cam_6" not in hub.camera_data
    assert live == []

    camera.async_start = AsyncMock()
    await _seen(hass, hub, [BABY, NEW_CAMERA_BABY_ONLINE])

    assert "cam_6" in hub.camera_data
    assert camera.subscribe.call_count == 2
    assert len(live) == 1
    assert live[0].__self__ is hub.camera_data["cam_6"].push_coordinator

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_two_additions_in_separate_polls(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """An add that never suspends still frees the one-task guard for the next one."""
    entry = _entry(hass)
    hub = await _setup(hass, entry)

    await _seen(hass, hub, [BABY, NEW_CAMERA_BABY])
    assert "cam_6" in hub.camera_data
    await _seen(hass, hub, [BABY, NEW_CAMERA_BABY, SECOND_CAMERA_BABY])

    assert "cam_8" in hub.camera_data
    assert {e.domain for e in _entities_of(hass, entry, "cam_8")} >= {"camera", "sensor"}

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def _live_states(hass: HomeAssistant, entry: MockConfigEntry) -> list[str]:
    """Return the entity ids of the entry that still have a live state."""
    live = []
    for reg_entry in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id):
        state = hass.states.get(reg_entry.entity_id)
        if state is not None and state.state != STATE_UNAVAILABLE:
            live.append(reg_entry.entity_id)
    return live


async def test_an_add_that_ends_during_unload_leaves_no_entities(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """An add still under way when the platforms unload adds no entity to them."""
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    gate = asyncio.Event()
    slow = _make_camera("cam_6", "baby_6", fail=False)
    slow.async_start = AsyncMock(side_effect=gate.wait)
    nanit_env.camera.side_effect = lambda **_kw: slow
    hub.async_device_list_seen([BABY, NEW_CAMERA_BABY])
    await asyncio.sleep(0)

    unload_platforms = hass.config_entries.async_unload_platforms
    when_platforms_unload: dict[str, Any] = {}

    async def _unload_then_finish_the_add(*args: Any, **kwargs: Any) -> bool:
        when_platforms_unload.update(
            add_task=hub._add_task,
            camera_stopped=slow.async_stop.await_count > 0,
            device_check=hub._unsubscribe_device_check,
        )
        ok = await unload_platforms(*args, **kwargs)
        gate.set()
        if (task := hub._add_task) is not None:
            await asyncio.wait({task})
        return ok

    with patch.object(hass.config_entries, "async_unload_platforms", _unload_then_finish_the_add):
        assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    # The add is stopped before the platforms go, not just ignored by them.
    assert when_platforms_unload == {
        "add_task": None,
        "camera_stopped": True,
        "device_check": None,
    }
    assert _live_states(hass, entry) == []
    assert _entities_of(hass, entry, "cam_6") == []
    slow.async_stop.assert_awaited()


async def test_a_signal_during_unload_adds_nothing(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """The platforms ignore new devices once the entry is no longer loaded."""
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    camera = hub.camera_data["cam_4"]
    unload_platforms = hass.config_entries.async_unload_platforms

    async def _unload_then_signal(*args: Any, **kwargs: Any) -> bool:
        ok = await unload_platforms(*args, **kwargs)
        async_dispatcher_send(
            hass, new_devices_signal(entry.entry_id), NanitDevices(cameras=[camera])
        )
        return ok

    with patch.object(hass.config_entries, "async_unload_platforms", _unload_then_signal):
        assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert _live_states(hass, entry) == []


async def test_a_baby_without_a_clean_uid_is_skipped(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """A baby uid that doesn't look like one keys no reader and no saved pairing."""
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    odd = Baby(uid="baby 9/..", name="Odd", camera_uid="cam_9", speaker_uid="spk_9")
    calls = nanit_env.camera.call_count

    await _seen(hass, hub, [BABY, odd])

    assert nanit_env.camera.call_count == calls
    assert "spk_9" not in hub.speaker_data
    assert odd.uid not in hub.care_log_coordinators
    assert odd.uid not in entry.data.get("speaker_uid_map", {})

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_hub_checks_the_list_itself_without_a_camera_poll(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """On an account with no camera polling the list, the hub fetches it every 5 minutes."""
    nanit_env.async_get_babies.return_value = [NEW_SPEAKER_BABY]
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    assert hub.camera_data == {}

    nanit_env.async_get_babies.return_value = [NEW_SPEAKER_BABY, NEW_CAMERA_BABY]
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
    await hass.async_block_till_done(wait_background_tasks=True)

    assert "cam_6" in hub.camera_data
    assert {e.domain for e in _entities_of(hass, entry, "cam_6")} >= {"camera", "sensor"}

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_hub_skips_its_fetch_while_camera_polls_hand_it_the_list(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """No extra request while a network poll has fetched the list lately."""
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    await _seen(hass, hub, [BABY])
    fetch = AsyncMock(return_value=[BABY])
    with patch.object(hub, "async_get_babies_tolerant", fetch):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
        await hass.async_block_till_done()
        fetch.assert_not_awaited()

        # Once the polls stop (sensors disabled), the hub fetches it itself.
        hub._device_list_seen_at = None
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=12))
        await hass.async_block_till_done()
        fetch.assert_awaited_once()

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_hub_does_not_fetch_with_polling_turned_off(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """With polling off for the entry, the hub starts no fetch of its own."""
    entry = _entry(hass)
    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    hub = await _setup(hass, entry)
    fetch = AsyncMock(return_value=[BABY, NEW_CAMERA_BABY])
    with patch.object(hub, "async_get_babies_tolerant", fetch):
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=6))
        await hass.async_block_till_done()
    fetch.assert_not_awaited()
    # A list fetched anyway (a manual sensor update) still adds the camera.
    await _seen(hass, hub, [BABY, NEW_CAMERA_BABY])
    assert "cam_6" in hub.camera_data

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_a_recovered_camera_reloads_instead_of_adding(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
    camera_fails,  # noqa: F811
) -> None:
    """When the list also brings a failed camera back, the reload adds everything."""
    camera_fails[0] = True
    nanit_env.async_get_babies.return_value = [BABY]
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    assert hub.failed_camera_uids == {"cam_4"}
    back = Baby(
        uid="baby_4", name="Nursery", camera_uid="cam_4", speaker_uid="spk_4", camera_connected=True
    )
    with patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload:
        await _seen(hass, hub, [back, NEW_CAMERA_BABY])
        reload.assert_awaited_once()
    assert "cam_6" not in hub.camera_data

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_device_list_ignored_before_the_platforms_are_set_up(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    """A network poll during setup adds nothing: the platforms don't listen yet."""
    entry = _entry(hass)
    hub = NanitHub(hass, MagicMock(), entry)
    await hub.async_setup()
    hub.async_device_list_seen([NEW_CAMERA_BABY])
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "cam_6" not in hub.camera_data
    # The list still counts as seen, so the hub's first check doesn't fetch it again.
    assert hub._device_list_seen_at is not None
    await hub.async_close()


async def test_network_poll_hands_the_list_to_the_hub(hass: HomeAssistant) -> None:
    """The camera's network poll passes the whole device list on."""
    entry = _entry(hass)
    hub = MagicMock()
    hub.async_get_babies_tolerant = AsyncMock(return_value=[BABY, NEW_CAMERA_BABY])
    coordinator = NanitNetworkCoordinator(hass, entry, hub, BABY)
    await coordinator.async_refresh()
    hub.async_device_list_seen.assert_called_once_with([BABY, NEW_CAMERA_BABY])


async def test_a_failed_poll_hands_nothing_on(hass: HomeAssistant) -> None:
    entry = _entry(hass)
    hub = MagicMock()
    hub.async_get_babies_tolerant = AsyncMock(side_effect=NanitConnectionError("down"))
    coordinator = NanitNetworkCoordinator(hass, entry, hub, BABY)
    with patch("custom_components.nanit.coordinator._POLL_RETRY_DELAYS", ()):
        await coordinator.async_refresh()
    hub.async_device_list_seen.assert_not_called()


async def test_an_expired_login_while_adding_starts_reauth(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    broken = _make_camera("cam_6", "baby_6", fail=False)
    broken.async_start = AsyncMock(side_effect=NanitAuthError("expired"))
    nanit_env.camera.side_effect = lambda **_kw: broken

    with patch.object(entry, "async_start_reauth") as reauth:
        await _seen(hass, hub, [BABY, NEW_CAMERA_BABY])
    reauth.assert_called_once_with(hass)
    broken.async_stop.assert_awaited()
    assert _entities_of(hass, entry, "cam_6") == []

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_a_new_speaker_that_fails_to_start_keeps_the_rest(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    both = Baby(uid="baby_6", name="Playroom", camera_uid="cam_6", speaker_uid="spk_6")

    with patch(
        "custom_components.nanit.hub.NanitSoundLightCoordinator.async_setup",
        AsyncMock(side_effect=NanitConnectionError("speaker down")),
    ):
        await _seen(hass, hub, [BABY, both])

    assert "spk_6" not in hub.speaker_data
    assert "failed to start" in caplog.text
    assert "cam_6" in hub.camera_data
    assert _entities_of(hass, entry, "cam_6")

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_a_new_camera_whose_network_poll_fails_still_joins(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """As at setup, a failed optional coordinator only leaves its sensors out."""
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    failing = MagicMock(async_refresh=AsyncMock(), last_update_success=False, last_exception=None)
    with patch("custom_components.nanit.hub.NanitNetworkCoordinator", return_value=failing):
        await _seen(hass, hub, [BABY, NEW_CAMERA_BABY])

    assert hub.camera_data["cam_6"].network_coordinator is None
    unique_ids = {e.unique_id for e in _entities_of(hass, entry, "cam_6")}
    assert "cam_6_temperature" in unique_ids
    assert not any("wifi" in uid for uid in unique_ids)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_an_unexpected_error_skips_only_that_baby(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    broken = _make_camera("cam_6", "baby_6", fail=False)
    broken.async_start = AsyncMock(side_effect=RuntimeError("bug"))
    nanit_env.camera.side_effect = lambda **_kw: broken

    await _seen(hass, hub, [BABY, NEW_CAMERA_BABY, NEW_SPEAKER_BABY])

    assert "Could not add the new devices of baby" in caplog.text
    assert "cam_6" not in hub.camera_data
    assert "spk_7" in hub.speaker_data
    assert _entities_of(hass, entry, "spk_7")

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


# ---------------------------------------------------------------------------
# Machines paired to no baby: an hourly GET /speakers from the device check
# ---------------------------------------------------------------------------

UNPAIRED = AccountSpeaker(uid="spk_9", name="Bedroom", attached_to_baby=False)
CHECKS_PER_HOUR = 12


class _DeviceChecks:
    """Run the hub's 5 minute device check, one tick at a time."""

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass
        self._ticks = 0

    async def run(self, count: int, *, wait: bool = True) -> None:
        for _ in range(count):
            self._ticks += 1
            async_fire_time_changed(
                self._hass, dt_util.utcnow() + timedelta(minutes=5 * self._ticks, seconds=1)
            )
            if wait:
                await self._hass.async_block_till_done(wait_background_tasks=True)


async def test_an_unpaired_speaker_is_added_after_the_slow_check(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A machine paired to no baby gets its entities an hour later, and is saved."""
    caplog.set_level(logging.WARNING)
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    nanit_env.async_get_account_speakers.reset_mock()
    nanit_env.async_get_account_speakers.return_value = [UNPAIRED]
    checks = _DeviceChecks(hass)

    with patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload:
        await checks.run(CHECKS_PER_HOUR)
    reload.assert_not_awaited()

    nanit_env.async_get_account_speakers.assert_awaited_once()
    assert "spk_9" in hub.speaker_data
    domains = {e.domain for e in _entities_of(hass, entry, "spk_9")}
    assert {"switch", "number", "select", "light", "sensor", "binary_sensor"} <= domains
    speaker = async_get_device(dr.async_get(hass), (DOMAIN, "spk_9"), entry.entry_id)
    assert speaker is not None and speaker.via_device_id is None
    assert entry.data[CONF_UNPAIRED_SPEAKERS] == {"spk_9": "Bedroom"}
    assert hub.unpaired_speakers == {"spk_9": "Bedroom"}
    assert "spk_9" in hub.live_device_uids
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not errors, [r.getMessage() for r in errors]

    # The next hour asks again and sets nothing up twice.
    entities = _all_entities(hass, entry)
    speaker_data = hub.speaker_data["spk_9"]
    await checks.run(CHECKS_PER_HOUR)
    assert nanit_env.async_get_account_speakers.await_count == 2
    assert hub.speaker_data["spk_9"] is speaker_data
    assert _all_entities(hass, entry) == entities

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_no_speaker_lookup_before_the_slow_interval(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """The device checks and network polls of the first hour don't ask GET /speakers."""
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    nanit_env.async_get_account_speakers.reset_mock()
    nanit_env.async_get_account_speakers.return_value = [UNPAIRED]

    await _DeviceChecks(hass).run(CHECKS_PER_HOUR - 1)
    await _seen(hass, hub, [BABY])

    nanit_env.async_get_account_speakers.assert_not_awaited()
    assert "spk_9" not in hub.speaker_data

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_a_known_speaker_is_not_set_up_twice(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """A machine this run set up, saved, paired or added by hand is not new."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**mock_entry_data_v2(), CONF_UNPAIRED_SPEAKERS: {"spk_5": "Attic"}},
        options={CONF_MANUAL_SPEAKERS: {"L151ABC1234567": "By hand"}},
        version=2,
        minor_version=3,
        unique_id=MOCK_EMAIL,
    )
    entry.add_to_hass(hass)
    hub = await _setup(hass, entry)
    assert set(hub.speaker_data) == {"spk_4", "spk_5", "L151ABC1234567"}
    entities = _all_entities(hass, entry)
    speakers = dict(hub.speaker_data)

    nanit_env.async_get_account_speakers.return_value = [
        AccountSpeaker(uid="spk_5", name="Attic", attached_to_baby=False),
        # The same machines in another case.
        AccountSpeaker(uid="SPK_4", name="Nursery", attached_to_baby=False),
        AccountSpeaker(uid="l151abc1234567", name="By hand", attached_to_baby=False),
    ]
    await _DeviceChecks(hass).run(CHECKS_PER_HOUR)

    nanit_env.async_get_account_speakers.assert_awaited()
    assert all(hub.speaker_data[uid] is data for uid, data in speakers.items())
    assert set(hub.speaker_data) == set(speakers)
    assert _all_entities(hass, entry) == entities
    # A machine a baby is paired with is not saved as unpaired.
    assert "SPK_4" not in entry.data[CONF_UNPAIRED_SPEAKERS]
    assert entry.data[CONF_UNPAIRED_SPEAKERS]["spk_5"] == "Attic"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_the_hourly_lookup_adds_to_the_saved_machines(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """A saved machine GET /speakers misses for an hour stays saved."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**mock_entry_data_v2(), CONF_UNPAIRED_SPEAKERS: {"spk_5": "Attic"}},
        version=2,
        minor_version=3,
        unique_id=MOCK_EMAIL,
    )
    entry.add_to_hass(hass)
    hub = await _setup(hass, entry)
    assert entry.data[CONF_UNPAIRED_SPEAKERS] == {"spk_5": "Attic"}

    nanit_env.async_get_account_speakers.return_value = [UNPAIRED]
    await _DeviceChecks(hass).run(CHECKS_PER_HOUR)

    assert entry.data[CONF_UNPAIRED_SPEAKERS] == {"spk_5": "Attic", "spk_9": "Bedroom"}
    assert {"spk_5", "spk_9"} <= set(hub.speaker_data)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    "error", [NanitConnectionError("down"), NanitAuthError("expired"), ValueError("odd")]
)
async def test_a_failed_speaker_lookup_is_harmless(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    """A failed GET /speakers is logged at debug and asked again an hour later."""
    caplog.set_level(logging.DEBUG, logger="custom_components.nanit.hub")
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    stored = dict(entry.data)
    nanit_env.async_get_account_speakers.reset_mock()
    nanit_env.async_get_account_speakers.side_effect = error
    checks = _DeviceChecks(hass)

    with patch.object(entry, "async_start_reauth") as reauth:
        await checks.run(CHECKS_PER_HOUR)
        reauth.assert_not_called()
    assert entry.state is ConfigEntryState.LOADED
    assert "Account speakers lookup failed" in caplog.text
    warnings = [
        r
        for r in caplog.records
        if r.levelno >= logging.WARNING and r.name.startswith("custom_components.nanit")
    ]
    assert not warnings, [r.getMessage() for r in warnings]
    assert dict(entry.data) == stored
    # Not asked again on the next device check.
    await checks.run(1)
    assert nanit_env.async_get_account_speakers.await_count == 1

    nanit_env.async_get_account_speakers.side_effect = None
    nanit_env.async_get_account_speakers.return_value = [UNPAIRED]
    await checks.run(CHECKS_PER_HOUR - 1)
    assert "spk_9" in hub.speaker_data

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_an_unpaired_speaker_paired_later_is_not_duplicated(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A machine moving between unpaired and paired stays one device."""
    caplog.set_level(logging.WARNING)
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    nanit_env.async_get_account_speakers.return_value = [UNPAIRED]
    checks = _DeviceChecks(hass)
    await checks.run(CHECKS_PER_HOUR)
    nine = hub.speaker_data["spk_9"]
    speaker_entities = {e.unique_id for e in _entities_of(hass, entry, "spk_9")}
    assert speaker_entities

    # Paired to a new baby in the app: the baby is new, the machine isn't.
    await _seen(
        hass, hub, [BABY, Baby(uid="baby_9", name="Bedroom", camera_uid="", speaker_uid="spk_9")]
    )
    assert hub.speaker_data["spk_9"] is nine
    assert {e.unique_id for e in _entities_of(hass, entry, "spk_9")} == speaker_entities
    assert "baby_9" in hub.care_log_coordinators

    # And the other way: a machine paired at first that GET /speakers then
    # reports unpaired is not set up again either.
    await _seen(hass, hub, [BABY, NEW_SPEAKER_BABY])
    seven = hub.speaker_data["spk_7"]
    nanit_env.async_get_account_speakers.return_value = [
        UNPAIRED,
        AccountSpeaker(uid="spk_7", name="Den", attached_to_baby=False),
    ]
    await checks.run(CHECKS_PER_HOUR)
    assert hub.speaker_data["spk_7"] is seven
    assert hub.speaker_data["spk_9"] is nine
    assert set(hub.speaker_data) == {"spk_4", "spk_7", "spk_9"}
    # Paired, so not saved as unpaired.
    assert "spk_7" not in entry.data[CONF_UNPAIRED_SPEAKERS]
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert not errors, [r.getMessage() for r in errors]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_unload_while_adding_an_unpaired_speaker_leaves_nothing(
    hass: HomeAssistant,
    nanit_env,  # noqa: F811
) -> None:
    """An unload during an unpaired machine's setup stops it before it has entities."""
    entry = _entry(hass)
    hub = await _setup(hass, entry)
    started = asyncio.Event()
    slow = _make_sound_light("spk_9")

    async def _hang() -> None:
        started.set()
        await asyncio.Event().wait()

    slow.async_start = AsyncMock(side_effect=_hang)
    nanit_env.async_get_account_speakers.return_value = [UNPAIRED]
    checks = _DeviceChecks(hass)
    await checks.run(CHECKS_PER_HOUR - 1)
    with patch("custom_components.nanit.hub.NanitSoundLight", return_value=slow):
        await checks.run(1, wait=False)
        await asyncio.wait_for(started.wait(), timeout=5)
        assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    slow.async_stop.assert_awaited()
    assert _entities_of(hass, entry, "spk_9") == []
    assert _live_states(hass, entry) == []
    assert hub.speaker_data == {}
