"""Home Assistant end to end against a simulated Nanit account and camera.

Nothing below the aiohttp session is mocked: the config flow logs in, the
hub fetches the account, aionanit opens the relay WebSocket and speaks
protobuf to the simulated camera, and the entity platforms write states.
The tests then act on either side (a service call, a frame from the
camera, a relay drop) and check what the other side sees.
"""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import Event, EventStateChangedData, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event

from aionanit.models import NightLightState
from aionanit.proto import Control, RequestType, Settings

from .fake_nanit import FakeCamera, FakeNanit, wait_until
from .helpers import CAMERA_UID, EXPECTED_STATES, advance, entity_id, state

# Past the coordinator's 30 s availability grace period.
PAST_GRACE = timedelta(seconds=31)

# Past the transport's first backoff (1.85 s x 1.618 plus up to 1 s jitter).
# A socket that drops within 30 s of opening counts as a failed attempt, so
# the transport waits that out before it reconnects. advance() doesn't move
# the loop's clock, so every drop here comes from a young socket.
PAST_FIRST_BACKOFF = timedelta(seconds=5)

# Firmware differs: some cameras answer a PUT with their new state, some
# with an empty response, and aionanit then merges what it asked for.
echo_or_not = pytest.mark.parametrize("echo", [True, False], ids=["echo", "no-echo"])


def backoffs(caplog: pytest.LogCaptureFixture) -> int:
    """Count the transport's backoff sleeps so far.

    Keyed on transport.py's "Reconnecting in" log line, which it writes as it
    starts its backoff sleep: once the record is here the sleep is scheduled
    and advance() can end it. Rewording that line makes these tests time out.
    """
    return sum(r.getMessage().startswith("Reconnecting in") for r in caplog.records)


async def test_setup_registers_every_entity_with_the_camera_state(
    hass: HomeAssistant, nanit_entry: ConfigEntry, fake_nanit: FakeNanit, camera: FakeCamera
) -> None:
    registry = er.async_get(hass)
    entries = er.async_entries_for_config_entry(registry, nanit_entry.entry_id)
    assert {e.entity_id for e in entries} == set(EXPECTED_STATES)

    states = {e.entity_id: None if e.disabled_by else state(hass, e.entity_id) for e in entries}
    assert states == EXPECTED_STATES

    assert fake_nanit.logins == 1
    # The session init the relay saw, in order: full state, then sensor push on.
    assert await camera.session_init() == [
        "GET_STATUS",
        "GET_SETTINGS",
        "GET_SENSOR_DATA",
        "GET_CONTROL",
        "GET_PLAYBACK",
        "GET_SOUNDTRACKS",
        "PUT_CONTROL",
    ]
    transfer = camera.requests(RequestType.PUT_CONTROL)[-1].control.sensor_data_transfer
    assert transfer.temperature and transfer.humidity


async def test_pushed_sensor_frame_updates_temperature_and_humidity(
    hass: HomeAssistant, nanit_entry: ConfigEntry, fake_nanit: FakeNanit
) -> None:
    temperature = entity_id(hass, "sensor", "temperature")
    humidity = entity_id(hass, "sensor", "humidity")

    await fake_nanit.push_sensors(CAMERA_UID, temperature=23.4, humidity=51.2)

    await wait_until(lambda: state(hass, temperature) == "23.4", "pushed temperature")
    assert state(hass, humidity) == "51.2"


async def test_malformed_relay_frame_is_skipped_and_the_next_push_lands(
    hass: HomeAssistant, nanit_entry: ConfigEntry, fake_nanit: FakeNanit, camera: FakeCamera
) -> None:
    temperature = entity_id(hass, "sensor", "temperature")

    # Field 1 claims five bytes and carries three: no protobuf parser accepts it.
    await fake_nanit.push_raw(CAMERA_UID, b"\x0a\x05abc")
    await fake_nanit.push_sensors(CAMERA_UID, temperature=19.5, humidity=50.0)

    await wait_until(lambda: state(hass, temperature) == "19.5", "push after the bad frame")
    assert camera.connects == 1
    assert len(camera.sockets) == 1
    # no_errors_logged checks that the bad frame logged no error.


@echo_or_not
async def test_night_light_turn_on_sends_put_control_and_follows_the_answer(
    hass: HomeAssistant, nanit_entry: ConfigEntry, camera: FakeCamera, echo: bool
) -> None:
    light = entity_id(hass, "light", "night_light")
    assert state(hass, light) == "off"
    client = nanit_entry.runtime_data.cameras[CAMERA_UID].camera
    # A field changed on the camera that only an echo tells the client about.
    timeout_before = client.state.control.night_light_timeout
    camera.control.night_light_timeout = 900
    camera.echo = echo

    await hass.services.async_call("light", "turn_on", {"entity_id": light}, blocking=True)

    commands = camera.requests(RequestType.PUT_CONTROL)[1:]  # after the sensor push one
    assert len(commands) == 1
    assert commands[0].control == Control(night_light=Control.LIGHT_ON)
    assert camera.requests(RequestType.PUT_SETTINGS) == []
    assert client.state.control.night_light is NightLightState.ON
    assert client.state.control.night_light_timeout == (900 if echo else timeout_before)
    assert state(hass, light) == "on"


@echo_or_not
async def test_camera_power_switch_follows_the_camera_and_commands_it(
    hass: HomeAssistant,
    nanit_entry: ConfigEntry,
    fake_nanit: FakeNanit,
    camera: FakeCamera,
    echo: bool,
) -> None:
    power = entity_id(hass, "switch", "camera_power")
    assert state(hass, power) == "on"
    client = nanit_entry.runtime_data.cameras[CAMERA_UID].camera

    # Turned off in the Nanit app: the camera pushes its new settings.
    await fake_nanit.push_settings(CAMERA_UID, Settings(sleep_mode=True))
    await wait_until(lambda: state(hass, power) == "off", "camera power off from push")
    # A field changed on the camera that only an echo tells the client about.
    volume_before = client.state.settings.volume
    camera.settings.volume = 70
    camera.echo = echo

    await hass.services.async_call("switch", "turn_on", {"entity_id": power}, blocking=True)

    assert [r.settings for r in camera.requests(RequestType.PUT_SETTINGS)] == [
        Settings(sleep_mode=False)
    ]
    assert camera.settings.sleep_mode is False
    assert client.state.settings.sleep_mode is False
    assert client.state.settings.volume == (70 if echo else volume_before)
    assert state(hass, power) == "on"


async def test_relay_drop_reconnects_inside_the_grace_period(
    hass: HomeAssistant,
    nanit_entry: ConfigEntry,
    fake_nanit: FakeNanit,
    camera: FakeCamera,
    caplog: pytest.LogCaptureFixture,
) -> None:
    temperature = entity_id(hass, "sensor", "temperature")
    caplog.set_level(logging.INFO, logger="aionanit.ws.transport")
    seen: list[str] = []

    def record(event: Event[EventStateChangedData]) -> None:
        if (new := event.data["new_state"]) is not None:
            seen.append(new.state)

    unsubscribe = async_track_state_change_event(hass, temperature, record)
    try:
        await fake_nanit.drop_relay(CAMERA_UID)
        await wait_until(lambda: backoffs(caplog) == 1, "backoff after the quick drop")
        advance(hass, PAST_FIRST_BACKOFF)
        # The client reconnects and sets the session up again.
        await wait_until(
            lambda: len(camera.requests(RequestType.PUT_CONTROL)) == 2, "session re-init"
        )
        assert camera.connects == 2

        await fake_nanit.push_sensors(CAMERA_UID, temperature=22.8, humidity=47.0)
        await wait_until(lambda: state(hass, temperature) == "22.8", "push after reconnect")

        advance(hass, PAST_GRACE)
        # The polls that came due run in background tasks: let them finish, or
        # teardown cuts their TLS handshake and the fake server logs an error.
        await hass.async_block_till_done(wait_background_tasks=True)
        assert state(hass, temperature) == "22.8"
    finally:
        unsubscribe()
    assert STATE_UNAVAILABLE not in seen


async def test_relay_outage_past_the_grace_period_marks_unavailable_then_recovers(
    hass: HomeAssistant,
    nanit_entry: ConfigEntry,
    fake_nanit: FakeNanit,
    camera: FakeCamera,
    caplog: pytest.LogCaptureFixture,
) -> None:
    temperature = entity_id(hass, "sensor", "temperature")
    caplog.set_level(logging.INFO, logger="aionanit.ws.transport")

    camera.online = False
    await fake_nanit.drop_relay(CAMERA_UID)
    await wait_until(lambda: backoffs(caplog) == 1, "backoff after the quick drop")
    assert camera.refused == 0
    advance(hass, PAST_FIRST_BACKOFF)
    # Each refused attempt is followed by the next backoff sleep.
    await wait_until(lambda: backoffs(caplog) - 1 == camera.refused == 1, "first refused reconnect")
    assert state(hass, temperature) == "21.5"  # inside the grace period

    advance(hass, PAST_GRACE)
    await hass.async_block_till_done()
    assert state(hass, temperature) == STATE_UNAVAILABLE
    await wait_until(
        lambda: backoffs(caplog) - 1 == camera.refused == 2, "second refused reconnect"
    )

    camera.online = True
    advance(hass, timedelta(seconds=10))
    await wait_until(lambda: state(hass, temperature) == "21.5", "entities back")
    await wait_until(lambda: len(camera.requests(RequestType.PUT_CONTROL)) == 2, "session re-init")
    assert camera.connects == 2
