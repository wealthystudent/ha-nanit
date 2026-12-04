"""Tests for aionanit_sl/sound_light.py, the NanitSoundLight facade.

The facade keeps its original public surface but now sits on the ported
transport, adding command coalescing, the pin-guard, optimistic state with
rollback, and the validated light semantics (off = brightness:0, on =
explicit hue/saturation restore). These tests drive the facade against a
mocked transport; the transport itself is covered by the test_sl_transport*
suites against in-process fake servers.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any
from unittest.mock import AsyncMock, MagicMock, call

import pytest
import websockets

from aionanit.exceptions import NanitAuthError
from custom_components.nanit.aionanit_sl import sound_light as sound_light_mod
from custom_components.nanit.aionanit_sl import sound_light_pb2 as pb2
from custom_components.nanit.aionanit_sl import transport as transport_mod
from custom_components.nanit.aionanit_sl.exceptions import NanitTransportError
from custom_components.nanit.aionanit_sl.models import (
    SoundLightEvent,
    SoundLightEventKind,
    SoundLightFullState,
)
from custom_components.nanit.aionanit_sl.sound_light import NanitSoundLight
from custom_components.nanit.aionanit_sl.sound_light_pb2 import Message
from custom_components.nanit.aionanit_sl.transport import TRANSPORT_REMOTE

from .test_sl_transport_reconnect import _FakeNanit, _wait_until


def _make_sound_light(
    device_ip: str | None = None,
    speaker_uid: str = "L101TEST",
) -> NanitSoundLight:
    """Create a NanitSoundLight instance with mocked dependencies."""
    token_manager = MagicMock()
    token_manager.async_get_access_token = AsyncMock(return_value="mock_access_token")

    rest_client = MagicMock()
    rest_client.base_url = "https://api.nanit.com"
    rest_client.async_get_device_token = AsyncMock(return_value="mock_device_token")

    session = MagicMock()

    return NanitSoundLight(
        speaker_uid=speaker_uid,
        token_manager=token_manager,
        rest_client=rest_client,
        session=session,
        device_ip=device_ip,
    )


def _mock_transport(sl: NanitSoundLight) -> MagicMock:
    """Replace the facade's transport with a mock and mark the facade started."""
    api = MagicMock()
    api.send_control_command = AsyncMock()
    api.close = AsyncMock()
    api.is_websocket_connected = MagicMock(return_value=True)
    api.is_device_attached = MagicMock(return_value=True)
    api.active_transport = MagicMock(return_value="local")
    api.get_device_state = MagicMock(return_value={})
    sl._api = api
    sl._stopped = False
    return api


async def _flushed(sl: NanitSoundLight) -> None:
    """Wait for the coalescing window to elapse and all flush tasks to finish."""
    await asyncio.sleep(0.05)
    for task in list(sl._flush_tasks):
        await task


@pytest.fixture(autouse=True)
def _fast_coalesce(monkeypatch):
    monkeypatch.setattr(sound_light_mod, "COMMAND_COALESCE_DELAY", 0.01)


class TestDeviceTokenFetcher:
    """The device-token fetcher the facade wires into the transport."""

    async def test_retry_passes_failed_token_and_uses_fresh_one(self) -> None:
        """On a 401 the fetcher hands the failed token to the refresh and
        retries with the freshly rotated one."""
        token_manager = MagicMock()
        token_manager.async_get_access_token = AsyncMock(return_value="stale_access")
        token_manager.async_force_refresh = AsyncMock()
        token_manager.access_token = "fresh_access"

        rest_client = MagicMock()
        rest_client.base_url = "https://api.nanit.com"
        rest_client.async_get_device_token = AsyncMock(
            side_effect=[NanitAuthError("Access token invalid"), "device_jwt"]
        )

        sl = NanitSoundLight(
            speaker_uid="L101TEST",
            token_manager=token_manager,
            rest_client=rest_client,
            session=MagicMock(),
        )

        token = await sl._api._device_token_fetcher("L101TEST")

        assert token == "device_jwt"
        token_manager.async_force_refresh.assert_awaited_once_with(failed_token="stale_access")
        assert rest_client.async_get_device_token.await_args_list == [
            call("stale_access", "L101TEST"),
            call("fresh_access", "L101TEST"),
        ]


class TestProperties:
    def test_speaker_uid(self) -> None:
        sl = _make_sound_light(speaker_uid="L101ABC")
        assert sl.speaker_uid == "L101ABC"

    def test_initial_state(self) -> None:
        sl = _make_sound_light()
        assert sl.state == SoundLightFullState()

    def test_initial_connected_false(self) -> None:
        sl = _make_sound_light()
        assert sl.connected is False

    def test_connection_mode_unavailable_when_disconnected(self) -> None:
        sl = _make_sound_light()
        assert sl.connection_mode == "unavailable"

    def test_connection_mode_follows_active_transport(self) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        assert sl.connection_mode == "local"
        api.active_transport.return_value = "cloud"
        assert sl.connection_mode == "cloud"
        api.active_transport.return_value = None
        assert sl.connection_mode == "unavailable"

    def test_connected_requires_socket_and_attachment(self) -> None:
        """A relay socket can be up while the device is detached behind it."""
        sl = _make_sound_light()
        api = _mock_transport(sl)
        assert sl.connected is True
        api.is_device_attached.return_value = False
        assert sl.connected is False
        api.is_device_attached.return_value = True
        api.is_websocket_connected.return_value = False
        assert sl.connected is False


class TestRestoreState:
    def test_restore_state_updates_internal_state(self) -> None:
        sl = _make_sound_light()
        new_state = SoundLightFullState(power_on=True, brightness=0.5)
        sl.restore_state(new_state)
        assert sl.state.power_on is True
        assert sl.state.brightness == 0.5

    def test_restore_state_replaces_completely(self) -> None:
        sl = _make_sound_light()
        sl.restore_state(SoundLightFullState(volume=0.8))
        sl.restore_state(SoundLightFullState(brightness=0.3))
        # Second restore should replace, not merge
        assert sl.state.volume is None
        assert sl.state.brightness == 0.3

    def test_restore_state_seeds_color_and_track_restores(self) -> None:
        """Restored color/track survive a restart as the light-on/sound-on restores."""
        sl = _make_sound_light()
        sl.restore_state(
            SoundLightFullState(color_r=0.1, color_g=0.9, current_track="Rain", brightness=0.4)
        )
        assert sl._last_color == {"hue": 0.1, "saturation": 0.9, "brightness": 0.4}
        assert sl._last_track == "Rain"
        assert sl._last_brightness == 0.4


class TestSubscription:
    def test_subscribe_and_fire_event(self) -> None:
        sl = _make_sound_light()
        events: list[SoundLightEvent] = []
        sl.subscribe(events.append)
        sl._fire_event(SoundLightEventKind.CONNECTION_CHANGE)
        assert len(events) == 1
        assert events[0].kind == SoundLightEventKind.CONNECTION_CHANGE

    def test_unsubscribe(self) -> None:
        sl = _make_sound_light()
        events: list[SoundLightEvent] = []
        unsub = sl.subscribe(events.append)
        unsub()
        sl._fire_event(SoundLightEventKind.CONNECTION_CHANGE)
        assert len(events) == 0

    def test_subscriber_exception_does_not_propagate(self) -> None:
        sl = _make_sound_light()

        def bad_callback(event: SoundLightEvent) -> None:
            raise RuntimeError("boom")

        sl.subscribe(bad_callback)
        # Should not raise
        sl._fire_event(SoundLightEventKind.STATE_UPDATE)


class TestCoalescing:
    async def test_burst_of_commands_flushes_as_one_send(self) -> None:
        """A scene touching several entities sends ONE combined command."""
        sl = _make_sound_light()
        api = _mock_transport(sl)

        await sl.async_set_power(True)
        await sl.async_set_volume(0.5)
        await sl.async_set_track("Pink Noise")
        await sl.async_set_sound_on(True)
        await _flushed(sl)

        assert api.send_control_command.await_count == 1
        kwargs = api.send_control_command.await_args.kwargs
        assert kwargs == {"is_on": True, "volume": 0.5, "sound": "Pink Noise"}

    async def test_setters_raise_when_stopped(self) -> None:
        sl = _make_sound_light()
        with pytest.raises(NanitTransportError):
            await sl.async_set_power(True)


class TestLightSemantics:
    async def test_light_off_sends_brightness_zero(self) -> None:
        """Light OFF is brightness:0 (round-trips the stored color)."""
        sl = _make_sound_light()
        api = _mock_transport(sl)

        await sl.async_set_light_enabled(False)
        await _flushed(sl)

        kwargs = api.send_control_command.await_args.kwargs
        assert kwargs == {"brightness": 0.0}

    async def test_light_on_from_off_powers_restores_and_guards_sound(self) -> None:
        """Light ON from a powered-off device: isOn + brightness restore +
        explicit hue/sat + the "No sound" guard so audio can't resume."""
        sl = _make_sound_light()
        api = _mock_transport(sl)
        sl._device_view = {"is_on": False, "brightness": 0.0, "hue": 0.1, "saturation": 0.9}
        sl._last_color = {"hue": 0.25, "saturation": 0.8, "brightness": 0.6}
        sl._last_brightness = 0.6

        await sl.async_set_light_enabled(True)
        await _flushed(sl)

        kwargs = api.send_control_command.await_args.kwargs
        assert kwargs["is_on"] is True
        assert kwargs["sound"] == "No sound"
        assert kwargs["brightness"] == 0.6
        assert kwargs["color"] == {"noColor": False, "hue": 0.25, "saturation": 0.8}

    async def test_light_on_while_running_keeps_sound_and_brightness(self) -> None:
        """Light ON on an already-running device: no sound guard, no forced
        brightness, but color is still sent explicitly (the only reliable
        restore against the app's noColor off)."""
        sl = _make_sound_light()
        api = _mock_transport(sl)
        sl._device_view = {"is_on": True, "brightness": 0.7, "hue": 0.5, "saturation": 0.5}

        await sl.async_set_light_enabled(True)
        await _flushed(sl)

        kwargs = api.send_control_command.await_args.kwargs
        assert kwargs["is_on"] is True
        assert "sound" not in kwargs
        assert "brightness" not in kwargs
        assert kwargs["color"] == {"noColor": False, "hue": 0.5, "saturation": 0.5}

    async def test_set_color_saves_restore_and_sends_explicit_huesat(self) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)

        await sl.async_set_color(0.33, 0.66)
        await _flushed(sl)

        kwargs = api.send_control_command.await_args.kwargs
        assert kwargs["color"] == {"noColor": False, "hue": 0.33, "saturation": 0.66}
        assert sl._last_color["hue"] == 0.33
        assert sl._last_color["saturation"] == 0.66


class TestSoundSemantics:
    async def test_sound_off_selects_no_sound(self) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        await sl.async_set_sound_on(False)
        await _flushed(sl)
        assert api.send_control_command.await_args.kwargs == {"sound": "No sound"}

    async def test_sound_on_resumes_last_track(self) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        sl._last_track = "Rain"
        await sl.async_set_sound_on(True)
        await _flushed(sl)
        assert api.send_control_command.await_args.kwargs == {"sound": "Rain"}

    async def test_sound_on_without_known_track_sends_bare_resume(self) -> None:
        """No track ever seen: sound=None → bare noSound:false (device resumes)."""
        sl = _make_sound_light()
        api = _mock_transport(sl)
        await sl.async_set_sound_on(True)
        await _flushed(sl)
        assert api.send_control_command.await_args.kwargs == {"sound": None}

    async def test_set_track_while_playing_switches_immediately(self) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        sl._device_view = {"current_sound": "Rain"}
        await sl.async_set_track("Ocean")
        await _flushed(sl)
        assert api.send_control_command.await_args.kwargs == {"sound": "Ocean"}
        assert sl._last_track == "Ocean"

    async def test_set_track_while_off_is_preference_only(self) -> None:
        """Picking a track while sound is off must NOT start playback.

        The sound switch owns on/off. The pick is stored client-side, shown
        in the select, and played when the switch turns on.
        """
        sl = _make_sound_light()
        api = _mock_transport(sl)
        sl._device_view = {"current_sound": "No sound"}

        await sl.async_set_track("Ocean")
        await _flushed(sl)

        api.send_control_command.assert_not_awaited()
        assert sl.state.current_track == "Ocean"  # shown in the select
        assert sl._last_track == "Ocean"

        # The sound switch turning on plays the staged pick.
        await sl.async_set_sound_on(True)
        await _flushed(sl)
        assert api.send_control_command.await_args.kwargs == {"sound": "Ocean"}


class TestOptimisticStateAndRollback:
    async def test_optimistic_state_applies_immediately(self) -> None:
        sl = _make_sound_light()
        _mock_transport(sl)
        events: list[SoundLightEvent] = []
        sl.subscribe(events.append)

        await sl.async_set_power(True)

        # Before the flush even runs, the published state already shows it.
        assert sl.state.power_on is True
        assert any(e.kind == SoundLightEventKind.STATE_UPDATE for e in events)

        await _flushed(sl)  # let the pending flush finish (no lingering timer)

    async def test_failed_send_rolls_back_optimistic_state(self) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        sl._device_view = {"is_on": False, "brightness": 0.5}
        sl._publish()
        assert sl.state.power_on is False

        api.send_control_command.side_effect = ConnectionError("device unreachable")
        await sl.async_set_power(True)
        assert sl.state.power_on is True  # optimistic
        await _flushed(sl)

        assert sl.state.power_on is False  # rolled back


class TestPinGuard:
    async def test_stale_echo_is_suppressed_until_confirmed(self) -> None:
        """A contradicting device echo inside the pin window can't flap a
        just-commanded value back; a confirming echo releases the pin."""
        sl = _make_sound_light()
        api = _mock_transport(sl)
        sl._device_view = {"is_on": False, "brightness": 0.5}
        sl._publish()

        await sl.async_set_power(True)
        await _flushed(sl)
        assert sl.state.power_on is True

        # Stale echo: the device still reports the pre-command value.
        api.get_device_state.return_value = {"is_on": False}
        sl._ingest_device_state()
        assert sl.state.power_on is True  # suppressed

        # Confirmation releases the pin...
        api.get_device_state.return_value = {"is_on": True}
        sl._ingest_device_state()
        assert sl.state.power_on is True
        # ...so a genuine later external change flows again.
        api.get_device_state.return_value = {"is_on": False}
        sl._ingest_device_state()
        assert sl.state.power_on is False

    async def test_pinned_float_confirms_at_float32_precision(self) -> None:
        """The device echoes float32; the pin must compare in wire precision."""
        sl = _make_sound_light()
        api = _mock_transport(sl)

        await sl.async_set_brightness(0.3)  # 0.3 is not exactly representable
        await _flushed(sl)

        import struct

        echoed = struct.unpack("<f", struct.pack("<f", 0.3))[0]
        api.get_device_state.return_value = {"brightness": echoed}
        sl._ingest_device_state()
        assert "brightness" not in sl._pinned_fields  # confirmed, pin released


class TestStateMapping:
    async def test_full_state_maps_onto_model(self) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        api.get_device_state.return_value = {
            "is_on": True,
            "brightness": 0.8,
            "volume": 0.4,
            "hue": 0.1,
            "saturation": 0.9,
            "current_sound": "Rain",
            "available_sounds": ["No sound", "Rain", "Ocean"],
            "temperature": 21.5,
            "humidity": 45.0,
        }
        sl._ingest_device_state()

        s = sl.state
        assert s.power_on is True
        assert s.brightness == 0.8
        assert s.volume == 0.4
        assert s.color_r == 0.1
        assert s.color_g == 0.9
        assert s.sound_on is True
        assert s.current_track == "Rain"
        assert s.available_tracks == ("Rain", "Ocean")  # "No sound" stripped
        assert s.temperature_c == 21.5
        assert s.humidity_pct == 45.0
        assert s.light_enabled is True  # isOn && brightness>0 && !noColor

    async def test_no_sound_keeps_last_track_and_flips_sound_off(self) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        api.get_device_state.return_value = {"current_sound": "Rain"}
        sl._ingest_device_state()
        assert sl.state.sound_on is True
        assert sl.state.current_track == "Rain"

        api.get_device_state.return_value = {"current_sound": "No sound"}
        sl._ingest_device_state()
        assert sl.state.sound_on is False
        assert sl.state.current_track == "Rain"  # retained for the select

    async def test_light_enabled_reflects_no_color_off(self) -> None:
        """An app-side "Light off" (noColor:true) reads as light off in HA."""
        sl = _make_sound_light()
        api = _mock_transport(sl)
        api.get_device_state.return_value = {"is_on": True, "brightness": 0.8, "no_color": True}
        sl._ingest_device_state()
        assert sl.state.light_enabled is False

    async def test_light_enabled_reflects_brightness_zero_off(self) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        api.get_device_state.return_value = {"is_on": True, "brightness": 0.0, "no_color": False}
        sl._ingest_device_state()
        assert sl.state.light_enabled is False


class TestConnectionEvents:
    async def test_connection_change_fires_on_transition_only(self) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        events: list[SoundLightEvent] = []
        sl.subscribe(events.append)

        sl._on_connection_change("L101TEST")  # disconnected -> connected
        assert [e.kind for e in events] == [SoundLightEventKind.CONNECTION_CHANGE]

        sl._on_connection_change("L101TEST")  # still connected: no event
        assert len(events) == 1

        api.is_websocket_connected.return_value = False
        sl._on_connection_change("L101TEST")  # connected -> disconnected
        assert len(events) == 2

    async def test_async_stop_closes_transport_and_fires_event(self) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        sl._last_connected = True
        events: list[SoundLightEvent] = []
        sl.subscribe(events.append)

        await sl.async_stop()

        api.close.assert_awaited_once()
        assert events[-1].kind == SoundLightEventKind.CONNECTION_CHANGE
        assert sl._stopped is True


class TestEndToEndWithRealTransport:
    """Drive the facade through its REAL transport against the fake relay.

    Everything else in this file mocks the transport. This covers the wiring
    between the two: callback registration, device registration, the startup
    state prime, and a command flowing all the way to the wire.
    """

    @pytest.mark.usefixtures("socket_enabled")
    async def test_start_command_and_stop_against_fake_relay(self, monkeypatch) -> None:
        server = _FakeNanit()
        await server.start()
        monkeypatch.setattr(
            transport_mod, "SOUND_LIGHT_WS_BASE_URL", f"ws://127.0.0.1:{server.port}"
        )
        # Keep startup fast: the fake's GetSettings ack carries no settings,
        # so don't sit out the full initial-state wait.
        monkeypatch.setattr(sound_light_mod, "_INITIAL_STATE_ATTEMPTS", 1)
        monkeypatch.setattr(sound_light_mod, "_INITIAL_STATE_INTERVAL", 0.01)

        async def no_local(_uid: str) -> None:
            return None

        sl = _make_sound_light()
        sl._api.set_local_host_resolver(no_local)  # skip real mDNS in tests
        events: list[SoundLightEvent] = []
        sl.subscribe(events.append)

        await sl.async_start()
        await _wait_until(lambda: sl.connected)
        assert sl.connection_mode == "cloud"
        assert any(e.kind == SoundLightEventKind.CONNECTION_CHANGE for e in events)

        await sl.async_set_power(True)
        await _flushed(sl)

        def got_power_on() -> bool:
            from google.protobuf.message import DecodeError

            for raw in server.received:
                msg = pb2.Message()
                try:
                    msg.ParseFromString(raw)
                except DecodeError:
                    continue
                if msg.HasField("request") and msg.request.settings.isOn:
                    return True
            return False

        await _wait_until(got_power_on)

        await sl.async_stop()
        assert sl.connected is False
        await server.stop()


class TestReviewRegressions:
    """Regressions from the multi-agent review of PR #105."""

    async def test_light_on_during_restore_window_keeps_sound(self) -> None:
        """Restored state says the speaker is playing; the live view is still
        empty. Light-on must NOT silence the audio (and must not clobber the
        restored brightness with a forced restore)."""
        sl = _make_sound_light()
        api = _mock_transport(sl)
        sl.restore_state(
            SoundLightFullState(power_on=True, sound_on=True, current_track="Rain", brightness=0.5)
        )
        assert sl._device_view == {}  # the restore window

        await sl.async_set_light_enabled(True)
        await _flushed(sl)

        kwargs = api.send_control_command.await_args.kwargs
        assert "sound" not in kwargs
        assert "brightness" not in kwargs

    async def test_light_on_with_unknown_everything_does_not_silence(self) -> None:
        """Nothing restored, nothing live: unknown power must not be treated
        as off (silencing audio that may be playing)."""
        sl = _make_sound_light()
        api = _mock_transport(sl)

        await sl.async_set_light_enabled(True)
        await _flushed(sl)

        assert "sound" not in api.send_control_command.await_args.kwargs

    async def test_last_color_not_poisoned_by_pinned_stale_echo(self) -> None:
        """A lagging pre-command echo inside the pin window must not rewrite
        the color-restore memory (the light would relight in the OLD color)."""
        sl = _make_sound_light()
        api = _mock_transport(sl)

        await sl.async_set_color(0.6, 1.0)
        await _flushed(sl)
        assert sl._last_color["hue"] == 0.6

        # Stale echo: the device still reports the pre-command red.
        api.get_device_state.return_value = {"hue": 0.0, "saturation": 1.0, "no_color": False}
        sl._ingest_device_state()

        assert sl._last_color["hue"] == pytest.approx(0.6, abs=1e-6)

    async def test_batch_success_does_not_erase_next_batch_rollback(self) -> None:
        """Batch A succeeding must not clear batch B's rollback baseline."""
        sl = _make_sound_light()
        api = _mock_transport(sl)
        sl._device_view = {"volume": 0.2}
        sl._publish()

        # Batch A (power) succeeds; batch B (volume) fails.
        api.send_control_command.side_effect = [None, ConnectionError("boom")]

        await sl.async_set_power(True)
        await _flushed(sl)  # batch A sent and succeeded

        await sl.async_set_volume(0.9)
        await _flushed(sl)  # batch B sent and failed

        assert sl.state.volume == 0.2  # rolled back despite batch A's success
        assert sl.state.power_on is True  # batch A's result untouched

    async def test_rollback_returns_never_known_field_to_unknown(self) -> None:
        """A failed command on a field with no prior value must not leave the
        optimistic value published."""
        sl = _make_sound_light()
        api = _mock_transport(sl)
        api.send_control_command.side_effect = ConnectionError("unreachable")

        await sl.async_set_brightness(0.5)
        await _flushed(sl)

        assert sl.state.brightness is None

    async def test_failed_sound_off_with_unknown_prior_returns_to_unknown(self) -> None:
        """Restored state says sound is on but the live view is empty. A
        failed sound off must not leave sound published as off."""
        sl = _make_sound_light()
        api = _mock_transport(sl)
        sl.restore_state(SoundLightFullState(sound_on=True, current_track="Ocean"))
        api.send_control_command.side_effect = ConnectionError("unreachable")

        await sl.async_set_sound_on(False)
        assert sl.state.sound_on is False  # optimistic
        await _flushed(sl)

        assert sl.state.sound_on is None
        assert sl.state.current_track == "Ocean"

    async def test_track_pick_during_failed_sound_off_survives(self) -> None:
        """A pick made while sound shows off is only a preference. A failed
        sound off must not wipe it, since "No sound" never changes the track."""
        sl = _make_sound_light()
        api = _mock_transport(sl)
        sl.restore_state(SoundLightFullState(sound_on=True, current_track="Ocean"))
        api.send_control_command.side_effect = ConnectionError("unreachable")

        await sl.async_set_sound_on(False)
        await sl.async_set_track("Wind")
        await _flushed(sl)

        assert sl.state.current_track == "Wind"
        assert sl._last_track == "Wind"

    async def test_failed_brightness_change_keeps_previous_light_on_brightness(self) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        api.get_device_state.return_value = {"is_on": True, "brightness": 0.5}
        sl._ingest_device_state()
        api.send_control_command.side_effect = ConnectionError("unreachable")

        await sl.async_set_brightness(0.9)
        await _flushed(sl)

        assert sl.state.brightness == 0.5
        api.send_control_command.side_effect = None
        await sl.async_set_brightness(0)
        await _flushed(sl)
        await sl.async_set_light_enabled(True)
        await _flushed(sl)
        assert api.send_control_command.await_args.kwargs["brightness"] == 0.5

    @pytest.mark.parametrize("known", [False, True])
    async def test_failed_track_change_restores_track_and_preference(self, known: bool) -> None:
        """A failed track change goes back to the previous track in the
        select, and the next sound on plays that track, not the failed one."""
        sl = _make_sound_light()
        api = _mock_transport(sl)
        sl.restore_state(SoundLightFullState(sound_on=True, current_track="Ocean"))
        if known:
            api.get_device_state.return_value = {"current_sound": "Ocean"}
            sl._ingest_device_state()
        api.send_control_command.side_effect = ConnectionError("unreachable")

        await sl.async_set_track("Rain")
        assert sl.state.current_track == "Rain"  # optimistic
        await _flushed(sl)

        assert sl.state.current_track == "Ocean"
        assert sl.state.sound_on is (True if known else None)
        api.send_control_command.side_effect = None
        await sl.async_set_sound_on(True)
        await _flushed(sl)
        assert api.send_control_command.await_args.kwargs == {"sound": "Ocean"}

    async def test_failed_color_change_keeps_previous_light_on_color(self) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        api.get_device_state.return_value = {"hue": 0.0, "saturation": 1.0, "brightness": 0.5}
        sl._ingest_device_state()
        api.send_control_command.side_effect = ConnectionError("unreachable")

        await sl.async_set_color(0.6, 1.0)
        await _flushed(sl)

        assert sl.state.color_r == 0.0
        api.send_control_command.side_effect = None
        await sl.async_set_light_enabled(True)
        await _flushed(sl)
        assert api.send_control_command.await_args.kwargs["color"] == {
            "noColor": False,
            "hue": 0.0,
            "saturation": 1.0,
        }


class _OrderWs:
    """Fake socket that records each command's volume and acks it."""

    closed = False

    def __init__(self, api: Any, sent: list[float]) -> None:
        self._api = api
        self._sent = sent

    async def send(self, data: bytes) -> None:
        msg = Message()
        msg.ParseFromString(data)
        self._sent.append(round(msg.request.settings.volume, 2))
        future = self._api._pending_responses["L101TEST"][msg.request.id]
        asyncio.get_running_loop().call_soon(future.set_result, 200)

    async def close(self) -> None:
        self.closed = True


class TestSendOrder:
    async def test_commands_reach_the_device_in_queue_order(self, monkeypatch) -> None:
        """While the local socket is still connecting, a newer command must
        not overtake the older one on the already open relay socket."""
        sl = _make_sound_light()
        api = sl._api
        api.register_device("L101TEST")
        sl._stopped = False
        sent: list[float] = []

        async def fake_connect(_device_info: dict[str, Any], transport: str) -> None:
            if transport == TRANSPORT_REMOTE:
                api._websockets[api._conn_key("L101TEST", transport)] = _OrderWs(api, sent)
                api._mark_attached("L101TEST")
            else:
                await asyncio.sleep(0.3)  # mDNS resolve and local handshake

        monkeypatch.setattr(api, "_connect_transport", fake_connect)

        await sl.async_set_volume(0.3)
        await asyncio.sleep(0.1)  # the first send is still connecting
        await sl.async_set_volume(0.8)
        await _flushed(sl)

        assert sent == [0.3, 0.8]
        assert sl.state.volume == 0.8
        await api.close()

    @pytest.mark.parametrize("second_fails", [False, True])
    async def test_failed_send_keeps_fields_queued_behind_it(self, second_fails: bool) -> None:
        """A batch waiting for the send in flight still owns its fields, so
        the first batch's rollback can't overwrite them. If it fails too, it
        rolls back to the value before the first batch, which never landed."""
        sl = _make_sound_light()
        api = _mock_transport(sl)
        sl._device_view = {"volume": 0.2}
        sl._publish()
        release = asyncio.Event()

        async def send(_uid: str, **kwargs: Any) -> None:
            if kwargs["volume"] == 0.3:
                await release.wait()
                raise ConnectionError("dropped")
            if second_fails:
                raise ConnectionError("unreachable")

        api.send_control_command.side_effect = send

        await sl.async_set_volume(0.3)
        await asyncio.sleep(0.05)  # first batch in flight
        await sl.async_set_volume(0.8)
        await asyncio.sleep(0.05)  # second flush is waiting for the first
        release.set()
        await _flushed(sl)

        assert [c.kwargs for c in api.send_control_command.await_args_list] == [
            {"volume": 0.3},
            {"volume": 0.8},
        ]
        assert sl.state.volume == (0.2 if second_fails else 0.8)

    async def test_two_failed_track_changes_restore_the_first_track(self) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        api.get_device_state.return_value = {"current_sound": "Ocean"}
        sl._ingest_device_state()
        release = asyncio.Event()

        async def send(_uid: str, **kwargs: Any) -> None:
            if kwargs["sound"] == "Rain":
                await release.wait()
            raise ConnectionError("unreachable")

        api.send_control_command.side_effect = send

        await sl.async_set_track("Rain")
        await asyncio.sleep(0.05)  # first batch in flight
        await sl.async_set_track("Wind")
        await asyncio.sleep(0.05)
        release.set()
        await _flushed(sl)

        assert sl.state.current_track == "Ocean"
        assert sl._last_track == "Ocean"

    async def test_failed_track_change_then_sound_off_restores_track(self) -> None:
        """The sound off waiting behind a failed track change owns the sound
        but not the track, so the track goes back right away."""
        sl = _make_sound_light()
        api = _mock_transport(sl)
        api.get_device_state.return_value = {"current_sound": "Ocean"}
        sl._ingest_device_state()
        release = asyncio.Event()

        async def send(_uid: str, **kwargs: Any) -> None:
            if kwargs["sound"] == "Rain":
                await release.wait()
                raise ConnectionError("dropped")

        api.send_control_command.side_effect = send

        await sl.async_set_track("Rain")
        await asyncio.sleep(0.05)  # first batch in flight
        await sl.async_set_sound_on(False)
        await asyncio.sleep(0.05)
        release.set()
        await _flushed(sl)

        assert sl.state.sound_on is False
        assert sl.state.current_track == "Ocean"
        await sl.async_set_sound_on(True)
        await _flushed(sl)
        assert api.send_control_command.await_args.kwargs == {"sound": "Ocean"}

    async def test_stop_does_not_hang_on_queued_flushes(self) -> None:
        """Stopping with one send in flight and one waiting for the lock
        cancels both and still closes the transport."""
        sl = _make_sound_light()
        api = _mock_transport(sl)

        async def send(_uid: str, **_kwargs: Any) -> None:
            await asyncio.Event().wait()

        api.send_control_command.side_effect = send

        await sl.async_set_volume(0.3)
        await asyncio.sleep(0.05)
        await sl.async_set_volume(0.8)
        await asyncio.sleep(0.05)
        assert len(sl._flush_tasks) == 2

        await asyncio.wait_for(sl.async_stop(), timeout=1)

        api.close.assert_awaited_once()
        assert not sl._flush_tasks


class TestDiagnostics:
    async def test_diagnostics_map_onto_model(self) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        api.get_device_state.return_value = {
            "battery_percent": 75,
            "battery_charging": True,
            "wifi_rssi": -52,
            "wifi_ssid": "HomeWifi",
            "wifi_bssid": "aa:bb:cc:dd:ee:ff",
            "wifi_channel": 11,
            "firmware_version": "1.3.1",
        }
        sl._ingest_device_state()

        s = sl.state
        assert s.battery_percent == 75
        assert s.battery_charging is True
        assert s.wifi_rssi == -52
        assert s.wifi_ssid == "HomeWifi"
        assert s.wifi_bssid == "aa:bb:cc:dd:ee:ff"
        assert s.wifi_channel == 11
        assert s.firmware_version == "1.3.1"

    async def test_charging_false_flows_through(self) -> None:
        """isCharging=False must land as False, not be dropped as falsy."""
        sl = _make_sound_light()
        api = _mock_transport(sl)
        api.get_device_state.return_value = {"battery_charging": False}
        sl._ingest_device_state()
        assert sl.state.battery_charging is False

    async def test_diagnostics_queries_fetch_firmware_only_until_known(self) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        api.send_status_request = AsyncMock()
        api.send_network_request = AsyncMock()
        api.send_firmware_request = AsyncMock()

        await sl._send_diagnostics_queries()
        assert api.send_status_request.await_count == 1
        assert api.send_network_request.await_count == 1
        assert api.send_firmware_request.await_count == 1

        api.get_device_state.return_value = {"firmware_version": "1.3.1"}
        sl._ingest_device_state()
        await sl._send_diagnostics_queries()
        # Battery + wifi refresh every cycle; firmware is static, fetched once
        assert api.send_status_request.await_count == 2
        assert api.send_network_request.await_count == 2
        assert api.send_firmware_request.await_count == 1

    async def test_poll_loop_issues_diagnostics_queries(self, monkeypatch) -> None:
        monkeypatch.setattr(sound_light_mod, "_POLL_INTERVAL", 0.01)
        monkeypatch.setattr(sound_light_mod, "_POLL_SETTLE", 0)
        sl = _make_sound_light()
        api = _mock_transport(sl)
        api.send_ping_for_state = AsyncMock()
        api.send_status_request = AsyncMock()
        api.send_network_request = AsyncMock()
        api.send_firmware_request = AsyncMock()

        task = asyncio.get_running_loop().create_task(sl._poll_loop())
        await asyncio.sleep(0.05)
        sl._stopped = True
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

        assert api.send_status_request.await_count >= 1
        assert api.send_network_request.await_count >= 1


class _SlowDiagnosticsRelay(_FakeNanit):
    """Fake relay that answers GetSettings at once but holds the diagnostics.

    The GetStatus / Network / Firmware replies wait for `release` (a slow
    relay), so the first Settings reply always lands before them.
    """

    def __init__(self) -> None:
        super().__init__()
        self.release = asyncio.Event()
        self.soc = pb2.SoC75
        self.rssi = -52
        self.requests: list[tuple[int, pb2.Request]] = []
        self._replies: set[asyncio.Task[None]] = set()

    async def _maybe_ack(self, ws, raw: bytes) -> None:
        msg = pb2.Message()
        msg.ParseFromString(raw)
        if not msg.HasField("request"):
            return
        request = msg.request
        self.requests.append((self.connections.index(ws), request))
        response = pb2.Response(requestId=request.id, statusCode=200)
        if request.HasField("getSettings"):
            response.settings.CopyFrom(pb2.Settings(isOn=True, volume=0.5, brightness=0.25))
            await ws.send(pb2.Message(response=response).SerializeToString())
            return
        if request.HasField("getStatus"):
            response.status.battery.soc = self.soc
        elif request.HasField("network"):
            ap = response.networkStatus.currentAp
            ap.ssid, ap.rssi = "HomeWifi", self.rssi
        elif request.HasField("firmware"):
            response.firmware.version = "1.3.1"
        task = asyncio.get_running_loop().create_task(self._reply_late(ws, response))
        self._replies.add(task)
        task.add_done_callback(self._replies.discard)

    async def _reply_late(self, ws, response: pb2.Response) -> None:
        await self.release.wait()
        with contextlib.suppress(websockets.ConnectionClosed):
            await ws.send(pb2.Message(response=response).SerializeToString())

    def kinds(self, connection: int) -> list[str]:
        """The request bodies the speaker got on one connection, sorted."""
        return sorted(
            field.name
            for index, request in self.requests
            if index == connection
            for field, _ in request.ListFields()
            if field.name not in ("id", "sessionId")
        )


class TestLateDiagnostics:
    """Battery, Wi-Fi and firmware replies that land after the first Settings.

    Setup stops waiting once any Settings field is known, so diagnostics from
    a slow relay arrive after it. They must still show at once, not at the
    next 30 s poll, without any extra request to the speaker.
    """

    @pytest.mark.usefixtures("socket_enabled")
    async def test_late_diagnostics_publish_without_waiting_for_the_poll(self, monkeypatch) -> None:
        relay = _SlowDiagnosticsRelay()
        await relay.start()
        monkeypatch.setattr(
            transport_mod, "SOUND_LIGHT_WS_BASE_URL", f"ws://127.0.0.1:{relay.port}"
        )
        monkeypatch.setattr(sound_light_mod, "_INITIAL_STATE_INTERVAL", 0.01)

        async def no_local(_uid: str) -> None:
            return None

        sl = _make_sound_light()
        sl._api.set_local_host_resolver(no_local)
        try:
            # Setup returns on the first Settings, without waiting on diagnostics.
            await asyncio.wait_for(sl.async_start(), 2.0)
            assert sl.state.volume == 0.5
            assert sl.state.firmware_version is None

            relay.release.set()
            await _wait_until(lambda: sl.state.firmware_version == "1.3.1")
            await _wait_until(lambda: sl.state.battery_percent == 75)
            await _wait_until(lambda: sl.state.wifi_rssi == -52)
            assert sl.state.wifi_ssid == "HomeWifi"
            await asyncio.sleep(0.1)
            assert relay.kinds(0) == [
                "firmware",
                "getSettings",
                "getSettings",
                "getStatus",
                "network",
            ]

            # After a socket drop the next poll's replies show at once too.
            relay.soc, relay.rssi = pb2.SoC25, -70
            await relay.connections[0].close()
            await _wait_until(lambda: len(relay.connections) == 2 and sl.connected)
            await sl._send_diagnostics_queries()
            await _wait_until(lambda: sl.state.battery_percent == 25)
            await _wait_until(lambda: sl.state.wifi_rssi == -70)
            await asyncio.sleep(0.1)
            assert relay.kinds(0) == [
                "firmware",
                "getSettings",
                "getSettings",
                "getStatus",
                "network",
            ]
            assert relay.kinds(1) == ["getStatus", "network"]
        finally:
            await sl.async_stop()
            await relay.stop()


class _HoldSettingsAck(_SlowDiagnosticsRelay):
    """Also holds the ack of a Settings write, and reports an older volume."""

    def __init__(self) -> None:
        super().__init__()
        self.ack_release = asyncio.Event()

    async def _maybe_ack(self, ws, raw: bytes) -> None:
        msg = pb2.Message()
        msg.ParseFromString(raw)
        if msg.HasField("request") and msg.request.HasField("settings"):
            self.requests.append((self.connections.index(ws), msg.request))
            response = pb2.Response(requestId=msg.request.id, statusCode=200)
            task = asyncio.get_running_loop().create_task(self._ack_late(ws, response))
            self._replies.add(task)
            task.add_done_callback(self._replies.discard)
            return
        await super()._maybe_ack(ws, raw)

    async def _ack_late(self, ws, response: pb2.Response) -> None:
        await self.ack_release.wait()
        with contextlib.suppress(websockets.ConnectionClosed):
            await ws.send(pb2.Message(response=response).SerializeToString())


@pytest.mark.usefixtures("socket_enabled")
async def test_diagnostics_during_a_write_keep_the_optimistic_volume(monkeypatch) -> None:
    """Diagnostics landing while a write waits for its ack don't undo the write."""
    relay = _HoldSettingsAck()
    await relay.start()
    monkeypatch.setattr(transport_mod, "SOUND_LIGHT_WS_BASE_URL", f"ws://127.0.0.1:{relay.port}")
    monkeypatch.setattr(sound_light_mod, "_INITIAL_STATE_INTERVAL", 0.01)

    async def no_local(_uid: str) -> None:
        return None

    sl = _make_sound_light()
    sl._api.set_local_host_resolver(no_local)
    try:
        await asyncio.wait_for(sl.async_start(), 2.0)
        await sl.async_set_volume(0.8)
        assert sl.state.volume == 0.8
        await _wait_until(lambda: any(r.HasField("settings") for _, r in relay.requests))
        # The diagnostics land while the write waits for its ack. Publishing
        # them ingests the stored state, which still has the old volume.
        relay.release.set()
        await _wait_until(lambda: sl.state.firmware_version == "1.3.1")
        await asyncio.sleep(0.1)
        assert sl.state.volume == 0.8
        assert sl.state.battery_percent == 75
        relay.ack_release.set()
        await asyncio.sleep(0.1)
        assert sl.state.volume == 0.8
        assert len([r for _, r in relay.requests if r.HasField("settings")]) == 1
    finally:
        await sl.async_stop()
        await relay.stop()


class TestClock:
    async def test_clock_scene_coalesces_without_touching_light_or_sound(self) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        api.get_device_state.return_value = {"clock_enabled": True, "clock_brightness": 1}
        sl._ingest_device_state()
        await sl.async_set_clock_enabled(False)
        await sl.async_set_clock_brightness(0)
        await _flushed(sl)
        api.send_control_command.assert_awaited_once_with(
            "L101TEST", clock_enabled=False, clock_brightness=0
        )
        assert sl.state.clock_enabled is False
        assert sl.state.clock_brightness == 0
        assert sl.state.light_enabled is None
        api.get_device_state.return_value = {"clock_enabled": True, "clock_brightness": 1}
        sl._ingest_device_state()
        assert sl.state.clock_enabled is False
        assert sl.state.clock_brightness == 0
        api.get_device_state.return_value = {"clock_enabled": False, "clock_brightness": 0}
        sl._ingest_device_state()
        api.get_device_state.return_value = {"clock_enabled": True, "clock_brightness": 8}
        sl._ingest_device_state()
        assert sl.state.clock_enabled is True
        assert sl.state.clock_brightness == 8

    @pytest.mark.parametrize("known", [False, True])
    async def test_failed_clock_commands_restore_known_or_unknown_state(self, known: bool) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        if known:
            api.get_device_state.return_value = {"clock_enabled": True, "clock_brightness": 1}
            sl._ingest_device_state()
        api.send_control_command.side_effect = ConnectionError("unreachable")
        await sl.async_set_clock_enabled(False)
        await sl.async_set_clock_brightness(2)
        await _flushed(sl)
        assert sl.state.clock_enabled is (True if known else None)
        assert sl.state.clock_brightness == (1 if known else None)

    @pytest.mark.parametrize("value", [-1, 9, 1.5, True, "4"])
    async def test_invalid_brightness_never_queues_a_command(
        self, value: int | float | str
    ) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        with pytest.raises(ValueError):
            await sl.async_set_clock_brightness(value)
        api.send_control_command.assert_not_called()
        assert sl.state.clock_brightness is None

    @pytest.mark.parametrize("enabled", [False, True])
    async def test_visibility_only_changes_clock_enabled(self, enabled: bool) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        api.get_device_state.return_value = {"clock_enabled": not enabled, "clock_brightness": 4}
        sl._ingest_device_state()
        await sl.async_set_clock_enabled(enabled)
        await _flushed(sl)
        api.send_control_command.assert_awaited_once_with("L101TEST", clock_enabled=enabled)
        assert sl.state.clock_enabled is enabled
        assert sl.state.clock_brightness == 4

    @pytest.mark.parametrize("brightness", [0, 8])
    async def test_brightness_does_not_enable_hidden_clock(self, brightness: int) -> None:
        sl = _make_sound_light()
        api = _mock_transport(sl)
        api.get_device_state.return_value = {"clock_enabled": False, "clock_brightness": 4}
        sl._ingest_device_state()
        await sl.async_set_clock_brightness(brightness)
        await _flushed(sl)
        api.send_control_command.assert_awaited_once_with("L101TEST", clock_brightness=brightness)
        assert sl.state.clock_enabled is False
        assert sl.state.clock_brightness == brightness
