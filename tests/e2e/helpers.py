"""The simulated account's ids and the helpers the tests and fixtures share."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import timedelta
from importlib.util import find_spec

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

# The installed test plugin, as in tests/unit/harness.py. Not imported from
# there: with packages/aionanit on PYTHONPATH (the HA 2025.12 leg), "tests"
# is aionanit's test package.
if find_spec("pytest_homeassistant") is not None:
    from pytest_homeassistant.common import async_fire_time_changed
else:
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.nanit.const import DOMAIN

CAMERA_UID = "N301CAM0A1B2C3"
BABY_UID = "b7e2d9f4"
BABY_NAME = "Nursery"

# A second camera, for accounts with two.
SECOND_CAMERA_UID = "N301CAM0D4E5F6"
SECOND_BABY_UID = "c9f1a3e7"
SECOND_BABY_NAME = "Playroom"

# A Sound & Light Machine, paired with the first camera's baby.
SPEAKER_UID = "L151ABC1234567"

# Every entity a camera registers, with the state it shows once set up
# against the simulated camera (None: disabled by default). The entity ids
# come from the baby's name.
EXPECTED_STATES: dict[str, str | None] = {
    "binary_sensor.nursery_breathing_alert": None,
    "binary_sensor.nursery_connectivity": None,
    "binary_sensor.nursery_motion": "off",
    "binary_sensor.nursery_sound": "off",
    "button.nursery_restart_camera": "unknown",
    "calendar.nursery_care_log": "off",
    "camera.nursery_camera": "idle",
    "event.nursery_notification": "unknown",
    "light.nursery_night_light": "off",
    "media_player.nursery_sound_machine": "idle",
    "sensor.nursery_bottle_volume_today": None,
    "sensor.nursery_breathing": None,
    "sensor.nursery_breathing_rate": None,
    "sensor.nursery_diaper_changes_today": None,
    "sensor.nursery_feedings_today": None,
    "sensor.nursery_humidity": "45.0",
    "sensor.nursery_illuminance": None,
    "sensor.nursery_last_diaper_change": None,
    "sensor.nursery_last_feeding": None,
    "sensor.nursery_last_pumping": None,
    "sensor.nursery_nursing_time_today": None,
    "sensor.nursery_pumped_volume_today": None,
    "sensor.nursery_temperature": "21.5",
    "sensor.nursery_wifi_frequency": "5180",
    "sensor.nursery_wifi_signal_strength": "-52",
    "sensor.nursery_wifi_ssid": "Home",
    "switch.nursery_camera_power": "on",
}


def advance(hass: HomeAssistant, delta: timedelta) -> None:
    """Run every asyncio timer due within ``delta``, without real sleeps.

    ``async_fire_time_changed`` runs each due ``TimerHandle`` on the loop,
    not only Home Assistant's: aionanit's reconnect backoff, keepalive and
    poll loops and aiohttp's own timers run too. It does not move
    ``time.time()``, ``loop.time()`` or ``time.monotonic()``, so anything
    that compares against those, such as ``TokenManager``'s token expiry,
    sees no time pass. A test of that needs another tool.
    """
    async_fire_time_changed(hass, dt_util.utcnow() + delta)


async def advance_until(
    hass: HomeAssistant, delta: timedelta, predicate: Callable[[], bool], what: str
) -> None:
    """Advance by ``delta`` until ``predicate()`` is true, for timers armed along the way.

    For a chain such as a poll that sends, then sleeps before it publishes:
    the sleep is only armed once the sends went out. The deadline is kept in
    real time: ``advance`` would fire an ``asyncio.timeout`` too.
    """
    deadline = time.monotonic() + 5.0
    while True:
        advance(hass, delta)
        if predicate():
            return
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.01)


def entity_id(hass: HomeAssistant, platform: str, key: str, device: str = CAMERA_UID) -> str:
    """Return the entity id of a device's entity with this unique id key."""
    found = er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{device}_{key}")
    assert found is not None, f"no {platform} entity {device}_{key}"
    return found


def state(hass: HomeAssistant, entity: str) -> str:
    """Return an entity's state, failing if it has none."""
    current = hass.states.get(entity)
    assert current is not None, f"{entity} has no state"
    return current.state
