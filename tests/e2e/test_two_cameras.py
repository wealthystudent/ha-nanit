"""Home Assistant end to end with two cameras on one account.

Each camera has its own relay socket. Both get their entities, and a
command for one camera reaches only that camera's socket.
"""

from __future__ import annotations

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from aionanit.proto import Control, RequestType, SensorType

from .fake_nanit import FakeNanit, wait_until
from .helpers import (
    BABY_NAME,
    BABY_UID,
    CAMERA_UID,
    EXPECTED_STATES,
    SECOND_BABY_NAME,
    SECOND_BABY_UID,
    SECOND_CAMERA_UID,
    entity_id,
    state,
)

# What the session init sends each camera.
SESSION_INIT = [
    "GET_STATUS",
    "GET_SETTINGS",
    "GET_SENSOR_DATA",
    "GET_CONTROL",
    "GET_PLAYBACK",
    "GET_SOUNDTRACKS",
    "PUT_CONTROL",
]


@pytest.fixture
def account(fake_nanit: FakeNanit) -> FakeNanit:
    """The nursery's camera and the playroom's camera, on one account."""
    fake_nanit.add_camera(CAMERA_UID, BABY_UID, BABY_NAME)
    playroom = fake_nanit.add_camera(SECOND_CAMERA_UID, SECOND_BABY_UID, SECOND_BABY_NAME)
    playroom.sensors[SensorType.TEMPERATURE].value_milli = 19000  # a cooler room
    return fake_nanit


async def test_both_cameras_register_their_entities(
    hass: HomeAssistant, nanit_entry: ConfigEntry, account: FakeNanit
) -> None:
    playroom_states = {
        entity.replace("nursery", "playroom"): value for entity, value in EXPECTED_STATES.items()
    }
    playroom_states["sensor.playroom_temperature"] = "19.0"

    registry = er.async_get(hass)
    entries = er.async_entries_for_config_entry(registry, nanit_entry.entry_id)
    states = {e.entity_id: None if e.disabled_by else state(hass, e.entity_id) for e in entries}
    assert states == EXPECTED_STATES | playroom_states

    for camera in account.cameras.values():
        assert camera.connects == 1
        assert await camera.session_init() == SESSION_INIT


async def test_a_command_reaches_only_its_cameras_relay_socket(
    hass: HomeAssistant, nanit_entry: ConfigEntry, account: FakeNanit
) -> None:
    nursery = account.cameras[CAMERA_UID]
    playroom = account.cameras[SECOND_CAMERA_UID]
    light = entity_id(hass, "light", "night_light", device=SECOND_CAMERA_UID)
    assert light == "light.playroom_night_light"
    assert await playroom.session_init() == SESSION_INIT

    await hass.services.async_call("light", "turn_on", {"entity_id": light}, blocking=True)

    await wait_until(lambda: len(playroom.received) == len(SESSION_INIT) + 2, "the command")
    assert playroom.received[-1].type == RequestType.PUT_CONTROL
    assert playroom.received[-1].control == Control(night_light=Control.LIGHT_ON)
    assert playroom.control.night_light == Control.LIGHT_ON
    assert await nursery.session_init() == SESSION_INIT
    assert nursery.control.night_light == Control.LIGHT_OFF
    assert state(hass, light) == "on"
    assert state(hass, "light.nursery_night_light") == "off"
