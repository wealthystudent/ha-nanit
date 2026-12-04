"""Home Assistant end to end with a Sound & Light Machine on the account.

The speaker sits behind the remote relay (``fake_speaker.py``), which its
transport reaches with the ``websockets`` library on its own TLS. The tests
check its entities against the speaker's state, the commands Home Assistant
sends, and the ``aionanit_sl`` rules in AGENTS.md as the speaker sees them:
one request in flight, no re-send on a slow ack, combined Settings writes,
light on with explicit hue and saturation, the sticky readiness gate, and no
LAN socket when mDNS finds no address.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from unittest.mock import MagicMock

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.nanit.aionanit_sl.sound_light_pb2 import (
    Color,
    Disconnected,
    Settings,
    Sound,
)

from .fake_nanit import FakeNanit, wait_until
from .fake_speaker import ACK_MODES, AckMode, FakeSpeaker, request_kind
from .helpers import (
    BABY_NAME,
    BABY_UID,
    CAMERA_UID,
    SPEAKER_UID,
    advance,
    advance_until,
    entity_id,
    state,
)

# Every entity the speaker registers, with the state it shows once set up
# against the simulated speaker (None: disabled by default).
EXPECTED_STATES: dict[str, str | None] = {
    "binary_sensor.nursery_sound_light_charging": "on",
    "binary_sensor.nursery_sound_light_connectivity": "on",
    "light.nursery_sound_light_light": "off",
    "number.nursery_sound_light_clock_brightness": "4",
    "number.nursery_sound_light_volume": "25.0",
    "select.nursery_sound_light_sound_track": "White Noise",
    "sensor.nursery_sound_light_battery": "75",
    "sensor.nursery_sound_light_connection_mode": "cloud",
    "sensor.nursery_sound_light_firmware": "1.3.1",
    "sensor.nursery_sound_light_humidity": "41.0",
    "sensor.nursery_sound_light_temperature": "22.5",
    "sensor.nursery_sound_light_wifi_signal_strength": None,
    "switch.nursery_sound_light_clock_display": "on",
    "switch.nursery_sound_light_power": "on",
    "switch.nursery_sound_light_sound": "on",
}

# The ones from the speaker's battery, network and firmware replies. Setup
# publishes once its settings arrive, and these replies may come after that,
# so they may only show after the 30 s poll.
DIAGNOSTICS = {
    "binary_sensor.nursery_sound_light_charging",
    "sensor.nursery_sound_light_battery",
    "sensor.nursery_sound_light_firmware",
}

# The light on command for the speaker's starting state: power is on, the
# lamp is dimmed to zero, so it restores full brightness and sends the
# stored color explicitly.
LIGHT_ON = Settings(
    isOn=True, brightness=1.0, color=Color(noColor=False, hue=0.125, saturation=0.75)
)

# Past the 0.15 s window in which the client gathers commands into one write.
PAST_COALESCING = timedelta(seconds=1)
# Past the 10 s the transport waits for a command's ack.
PAST_ACK_TIMEOUT = timedelta(seconds=11)
# Past the 30 s backup poll (and the 2 s it waits before it publishes).
PAST_POLL = timedelta(seconds=31)

ack_modes = pytest.mark.parametrize("ack", ACK_MODES)


@pytest.fixture
def account(fake_nanit: FakeNanit) -> FakeNanit:
    """The nursery's camera, and a Sound & Light Machine paired with the same baby."""
    fake_nanit.add_camera(CAMERA_UID, BABY_UID, BABY_NAME)
    fake_nanit.add_speaker(SPEAKER_UID, BABY_UID)
    return fake_nanit


@pytest.fixture
def speaker(account: FakeNanit) -> FakeSpeaker:
    """Return the simulated speaker."""
    return account.speakers[SPEAKER_UID]


def speaker_entity(hass: HomeAssistant, platform: str, key: str) -> str:
    """Return the entity id of the speaker's entity with this unique id key."""
    return entity_id(hass, platform, key, device=SPEAKER_UID)


async def set_volume(hass: HomeAssistant, percent: float) -> None:
    volume = speaker_entity(hass, "number", "sound_machine_volume")
    await hass.services.async_call(
        "number", "set_value", {"entity_id": volume, "value": percent}, blocking=True
    )


async def turn_light_on(hass: HomeAssistant) -> None:
    light = speaker_entity(hass, "light", "sound_light_light")
    await hass.services.async_call("light", "turn_on", {"entity_id": light}, blocking=True)


def volume_state(hass: HomeAssistant) -> str:
    return state(hass, speaker_entity(hass, "number", "sound_machine_volume"))


async def no_more_sends() -> None:
    """Give a send that must not happen the time it would take to reach the speaker.

    Nothing to wait for when the client behaves, so this is a short real
    wait: a frame crosses the local socket in well under a millisecond.
    """
    await asyncio.sleep(0.1)


async def test_speaker_entities_show_the_speaker_state(
    hass: HomeAssistant, nanit_entry: ConfigEntry, fake_nanit: FakeNanit, speaker: FakeSpeaker
) -> None:
    registry = er.async_get(hass)
    entries = [
        e
        for e in er.async_entries_for_config_entry(registry, nanit_entry.entry_id)
        if e.unique_id.startswith(f"{SPEAKER_UID}_")
    ]
    assert {e.entity_id for e in entries} == set(EXPECTED_STATES)

    def states() -> dict[str, str | None]:
        return {e.entity_id: None if e.disabled_by else state(hass, e.entity_id) for e in entries}

    settled = {k: v for k, v in EXPECTED_STATES.items() if k not in DIAGNOSTICS}
    assert {k: v for k, v in states().items() if k not in DIAGNOSTICS} == settled

    # Setup reads the speaker and writes nothing to it.
    await wait_until(lambda: len(speaker.received) >= 5, "setup's reads")
    assert [request_kind(r) for r in speaker.received[:5]] == [
        "getSettings",  # saved sounds
        "getSettings",  # everything
        "getStatus",
        "network",
        "firmware",
    ]
    assert speaker.connects == 1
    # The pairing view listed the speaker as this baby's, so the account
    # list was not needed.
    assert fake_nanit.speaker_lists == 0

    await advance_until(hass, PAST_POLL, lambda: states() == EXPECTED_STATES, "the poll")
    assert "settings" not in {request_kind(r) for r in speaker.received}


@pytest.fixture
def pairing_view_down(account: FakeNanit) -> None:
    """Make the app's pairing view fail, so setup asks the account's speaker list."""
    account.candidates_down = True


async def test_account_speaker_list_stands_in_when_the_pairing_view_fails(
    hass: HomeAssistant, pairing_view_down: None, nanit_entry: ConfigEntry, fake_nanit: FakeNanit
) -> None:
    assert fake_nanit.speaker_lists == 1
    # It lists the speaker as attached to a baby, so it stays the nursery's.
    registry = er.async_get(hass)
    speaker_entities = {
        e.entity_id
        for e in er.async_entries_for_config_entry(registry, nanit_entry.entry_id)
        if e.unique_id.startswith(f"{SPEAKER_UID}_")
    }
    assert speaker_entities == set(EXPECTED_STATES)


async def test_speaker_stays_on_the_relay_when_mdns_finds_no_lan_address(
    hass: HomeAssistant,
    nanit_entry: ConfigEntry,
    speaker: FakeSpeaker,
    mock_async_zeroconf: MagicMock,
) -> None:
    # sl_discovery browsed Home Assistant's (empty) zeroconf for the speaker.
    assert mock_async_zeroconf.zeroconf.async_add_listener.called
    assert state(hass, speaker_entity(hass, "sensor", "sl_connection_mode")) == "cloud"
    sound_light = nanit_entry.runtime_data.speakers[SPEAKER_UID].sound_light
    assert sound_light.connection_mode == "cloud"
    # No device token was fetched and no LAN socket opened: the fake would
    # have noted /speakers/{uid}/udtokens or a non-relay connect as
    # unhandled, which fails the test at teardown.
    assert speaker.connects == 1


async def test_pushed_speaker_settings_update_the_entities(
    hass: HomeAssistant, nanit_entry: ConfigEntry, fake_nanit: FakeNanit
) -> None:
    volume = speaker_entity(hass, "number", "sound_machine_volume")
    sound = speaker_entity(hass, "switch", "sl_sound_switch")

    # Changed in the Nanit app: the speaker pushes its new settings.
    await fake_nanit.push_speaker_settings(
        SPEAKER_UID, Settings(volume=0.5, sound=Sound(noSound=True))
    )

    await wait_until(lambda: state(hass, volume) == "50.0", "pushed volume")
    assert state(hass, sound) == "off"


@ack_modes
async def test_light_on_sends_one_settings_with_explicit_hue_and_saturation(
    hass: HomeAssistant, nanit_entry: ConfigEntry, speaker: FakeSpeaker, ack: AckMode
) -> None:
    speaker.ack = ack
    light = speaker_entity(hass, "light", "sound_light_light")
    assert state(hass, light) == "off"

    await turn_light_on(hass)
    advance(hass, PAST_COALESCING)

    await wait_until(lambda: speaker.commands() != [], "the light command")
    await no_more_sends()
    assert speaker.commands() == [LIGHT_ON]
    assert state(hass, light) == "on"
    assert speaker.settings.brightness == 1.0


@ack_modes
async def test_volume_change_sends_only_the_volume(
    hass: HomeAssistant, nanit_entry: ConfigEntry, speaker: FakeSpeaker, ack: AckMode
) -> None:
    speaker.ack = ack
    await set_volume(hass, 55)
    advance(hass, PAST_COALESCING)

    await wait_until(lambda: speaker.commands() != [], "the volume command")
    await no_more_sends()
    assert speaker.commands() == [Settings(volume=0.55)]
    assert volume_state(hass) == "55.0"


async def test_commands_in_one_window_go_out_as_one_combined_settings(
    hass: HomeAssistant, nanit_entry: ConfigEntry, speaker: FakeSpeaker
) -> None:
    # Like a scene: two entities commanded at once. Service calls run their
    # handlers without yielding, so let the loop run between the two: only
    # the window can combine them then, not the lack of a chance to send.
    await set_volume(hass, 40)
    for _ in range(5):
        await asyncio.sleep(0)
    await turn_light_on(hass)
    advance(hass, PAST_COALESCING)

    await wait_until(lambda: speaker.commands() != [], "the combined command")
    await no_more_sends()
    combined = Settings()
    combined.CopyFrom(LIGHT_ON)
    combined.volume = 0.4
    assert speaker.commands() == [combined]


async def test_one_command_in_flight_until_the_speaker_acks(
    hass: HomeAssistant, nanit_entry: ConfigEntry, fake_nanit: FakeNanit, speaker: FakeSpeaker
) -> None:
    speaker.hold_acks = True
    await set_volume(hass, 40)
    advance(hass, PAST_COALESCING)
    await wait_until(lambda: len(speaker.commands()) == 1, "the volume command")

    # A second command while the first is unacked waits for the ack.
    await turn_light_on(hass)
    advance(hass, PAST_COALESCING)
    await no_more_sends()
    assert speaker.commands() == [Settings(volume=0.4)]

    await fake_nanit.release_speaker_acks(SPEAKER_UID)
    await wait_until(lambda: len(speaker.commands()) == 2, "the light command after the ack")
    assert speaker.commands()[1] == LIGHT_ON
    assert state(hass, speaker_entity(hass, "light", "sound_light_light")) == "on"


async def test_slow_ack_is_not_resent_and_keeps_the_new_state(
    hass: HomeAssistant, nanit_entry: ConfigEntry, fake_nanit: FakeNanit, speaker: FakeSpeaker
) -> None:
    light = speaker_entity(hass, "light", "sound_light_light")
    speaker.hold_acks = True
    await set_volume(hass, 40)
    advance(hass, PAST_COALESCING)
    await wait_until(lambda: len(speaker.commands()) == 1, "the volume command")

    # The speaker is busy: no ack within the transport's 10 s. The client
    # gives up waiting, keeps its optimistic state and frees the line.
    advance(hass, PAST_ACK_TIMEOUT)
    await turn_light_on(hass)
    advance(hass, PAST_COALESCING)
    await wait_until(lambda: len(speaker.commands()) == 2, "the next command")

    # The volume went out once; the next command is the light, not a re-send.
    assert speaker.commands() == [Settings(volume=0.4), LIGHT_ON]
    assert volume_state(hass) == "40.0"

    # The late ack lands without effect, though it carries the state from
    # before the light went on (the lamp at zero).
    await fake_nanit.release_speaker_acks(SPEAKER_UID)
    await no_more_sends()
    assert len(speaker.commands()) == 2
    assert volume_state(hass) == "40.0"
    assert state(hass, light) == "on"


@pytest.mark.parametrize("expected_errors", [["Control command failed"]])
async def test_rejected_command_rolls_back_the_new_state(
    hass: HomeAssistant, nanit_entry: ConfigEntry, speaker: FakeSpeaker
) -> None:
    speaker.reject_next = 500
    await set_volume(hass, 40)
    assert volume_state(hass) == "40.0"  # optimistic

    advance(hass, PAST_COALESCING)
    await wait_until(lambda: volume_state(hass) == "25.0", "the rollback")
    assert speaker.commands() == [Settings(volume=0.4)]
    assert speaker.settings.volume == 0.25


async def test_backend_frames_after_connected_do_not_hold_commands(
    hass: HomeAssistant, nanit_entry: ConfigEntry, fake_nanit: FakeNanit, speaker: FakeSpeaker
) -> None:
    connectivity = speaker_entity(hass, "binary_sensor", "sl_connectivity")
    # What the speaker sends now and then while it works normally.
    await fake_nanit.push_speaker_backend(SPEAKER_UID, Disconnected)
    await fake_nanit.push_speaker_backend(SPEAKER_UID, None)
    # One socket keeps the order: once this push shows, both were handled.
    await fake_nanit.push_speaker_settings(SPEAKER_UID, Settings(volume=0.3))
    await wait_until(lambda: volume_state(hass) == "30.0", "the pushed volume")
    assert state(hass, connectivity) == "on"

    # A command goes out at once, not after the 10 s wait for an attach.
    await set_volume(hass, 40)
    advance(hass, PAST_COALESCING)
    await wait_until(lambda: speaker.commands() != [], "the volume command", timeout=2.0)
    assert speaker.commands() == [Settings(volume=0.4)]
    assert state(hass, connectivity) == "on"


async def test_command_waits_until_the_relay_reports_the_speaker(
    hass: HomeAssistant, nanit_entry: ConfigEntry, fake_nanit: FakeNanit, speaker: FakeSpeaker
) -> None:
    # The relay restarts, and the speaker is not behind it yet when the
    # transport reconnects: no Connected frame.
    speaker.attached = False
    await fake_nanit.drop_speaker_relay(SPEAKER_UID)
    await wait_until(lambda: speaker.connects == 2 and speaker.sockets, "the reconnect")

    await set_volume(hass, 40)
    advance(hass, PAST_COALESCING)
    await no_more_sends()
    # Held back: a request sent now would reach no device.
    assert speaker.commands() == []

    await fake_nanit.attach_speaker(SPEAKER_UID)
    await wait_until(lambda: speaker.commands() != [], "the volume command after the attach")
    assert speaker.commands() == [Settings(volume=0.4)]
    assert volume_state(hass) == "40.0"
