"""Tests for coordinator.py — NanitSoundLightCoordinator."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.core import HomeAssistant

from custom_components.nanit.aionanit_sl.models import (
    SoundLightEvent,
    SoundLightEventKind,
    SoundLightFullState,
)
from custom_components.nanit.const import DOMAIN
from custom_components.nanit.coordinator import NanitSoundLightCoordinator, _clamp_restored_value

from .conftest import MOCK_BABY_1, MOCK_EMAIL, mock_entry_data_v2
from .harness import MockConfigEntry


def _make_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=mock_entry_data_v2(),
        version=2,
        unique_id=MOCK_EMAIL,
    )
    entry.add_to_hass(hass)
    return entry


def _make_mock_sound_light(
    speaker_uid: str = "L101TEST",
    connected: bool = False,
) -> MagicMock:
    sl = MagicMock()
    sl.speaker_uid = speaker_uid
    sl.connected = connected
    sl.state = SoundLightFullState()
    sl.subscribe = MagicMock(return_value=lambda: None)
    sl.async_start = AsyncMock()
    sl.async_stop = AsyncMock()
    sl.restore_state = MagicMock()
    return sl


class TestGracePeriod:
    """Test the 30-second availability grace period."""

    @pytest.mark.asyncio
    async def test_disconnect_starts_grace_timer(self, hass: HomeAssistant) -> None:
        entry = _make_entry(hass)
        sl = _make_mock_sound_light(connected=True)
        coord = NanitSoundLightCoordinator(hass, entry, sl, MOCK_BABY_1)

        # Simulate initial setup
        coord._sl_connected = True

        # Simulate disconnect event
        sl.connected = False
        event = SoundLightEvent(
            kind=SoundLightEventKind.CONNECTION_CHANGE,
            state=SoundLightFullState(),
        )
        coord._on_sl_event(event)

        # Should still be "connected" due to grace period
        assert coord.connected is True
        assert coord._availability_timer is not None

        coord._cancel_availability_timer()

    @pytest.mark.asyncio
    async def test_reconnect_cancels_grace_timer(self, hass: HomeAssistant) -> None:
        entry = _make_entry(hass)
        sl = _make_mock_sound_light(connected=True)
        coord = NanitSoundLightCoordinator(hass, entry, sl, MOCK_BABY_1)
        coord._sl_connected = True

        # Simulate disconnect
        sl.connected = False
        disconnect_event = SoundLightEvent(
            kind=SoundLightEventKind.CONNECTION_CHANGE,
            state=SoundLightFullState(),
        )
        coord._on_sl_event(disconnect_event)
        assert coord._availability_timer is not None

        # Simulate reconnect
        sl.connected = True
        reconnect_event = SoundLightEvent(
            kind=SoundLightEventKind.CONNECTION_CHANGE,
            state=SoundLightFullState(),
        )
        coord._on_sl_event(reconnect_event)

        # Timer should be cancelled, still connected
        assert coord._availability_timer is None
        assert coord.connected is True


class TestDebouncedSave:
    """Test debounced state persistence."""

    @pytest.mark.asyncio
    async def test_state_update_schedules_save(self, hass: HomeAssistant) -> None:
        entry = _make_entry(hass)
        sl = _make_mock_sound_light()
        coord = NanitSoundLightCoordinator(hass, entry, sl, MOCK_BABY_1)

        state = SoundLightFullState(power_on=True, brightness=0.5)
        event = SoundLightEvent(
            kind=SoundLightEventKind.STATE_UPDATE,
            state=state,
        )
        coord._on_sl_event(event)

        # Save timer should be running
        assert coord._save_timer is not None
        assert coord._pending_save_state is state

        coord._save_timer()
        coord._save_timer = None

    @pytest.mark.asyncio
    async def test_rapid_updates_only_schedule_one_timer(self, hass: HomeAssistant) -> None:
        entry = _make_entry(hass)
        sl = _make_mock_sound_light()
        coord = NanitSoundLightCoordinator(hass, entry, sl, MOCK_BABY_1)

        state1 = SoundLightFullState(brightness=0.3)
        state2 = SoundLightFullState(brightness=0.6)
        state3 = SoundLightFullState(brightness=0.9)

        for state in (state1, state2, state3):
            coord._on_sl_event(
                SoundLightEvent(
                    kind=SoundLightEventKind.STATE_UPDATE,
                    state=state,
                )
            )

        # Only the latest state should be pending
        assert coord._pending_save_state is state3
        # Timer should be set only once (not reset on each update)
        assert coord._save_timer is not None

        coord._save_timer()
        coord._save_timer = None

    @pytest.mark.asyncio
    async def test_connection_change_does_not_schedule_save(self, hass: HomeAssistant) -> None:
        entry = _make_entry(hass)
        sl = _make_mock_sound_light()
        coord = NanitSoundLightCoordinator(hass, entry, sl, MOCK_BABY_1)

        event = SoundLightEvent(
            kind=SoundLightEventKind.CONNECTION_CHANGE,
            state=SoundLightFullState(),
        )
        coord._on_sl_event(event)

        assert coord._save_timer is None
        assert coord._pending_save_state is None

    @pytest.mark.asyncio
    async def test_shutdown_cancels_save_timer(self, hass: HomeAssistant) -> None:
        entry = _make_entry(hass)
        sl = _make_mock_sound_light()
        coord = NanitSoundLightCoordinator(hass, entry, sl, MOCK_BABY_1)

        # Schedule a save
        state = SoundLightFullState(power_on=True)
        coord._on_sl_event(
            SoundLightEvent(
                kind=SoundLightEventKind.STATE_UPDATE,
                state=state,
            )
        )
        assert coord._save_timer is not None

        # Shutdown should cancel timer and clear pending state
        await coord.async_shutdown()
        assert coord._save_timer is None
        assert coord._pending_save_state is None


class TestRestoreState:
    """Test state restoration using public restore_state() method."""

    @pytest.mark.asyncio
    async def test_setup_calls_restore_state_when_no_initial_state(
        self, hass: HomeAssistant
    ) -> None:
        entry = _make_entry(hass)
        sl = _make_mock_sound_light()
        # power_on=None means no initial state received yet
        sl.state = SoundLightFullState(power_on=None)
        coord = NanitSoundLightCoordinator(hass, entry, sl, MOCK_BABY_1)

        restored = SoundLightFullState(power_on=True, brightness=0.7)
        with patch.object(
            coord, "_async_restore_state", new_callable=AsyncMock, return_value=restored
        ):
            await coord.async_setup()

        # Should call restore_state (public method) not _state directly
        sl.restore_state.assert_called_once_with(restored)

    @pytest.mark.asyncio
    async def test_setup_skips_restore_when_state_exists(self, hass: HomeAssistant) -> None:
        entry = _make_entry(hass)
        sl = _make_mock_sound_light()
        sl.state = SoundLightFullState(power_on=True)  # already has state
        coord = NanitSoundLightCoordinator(hass, entry, sl, MOCK_BABY_1)

        with patch.object(coord, "_async_restore_state", new_callable=AsyncMock) as mock_restore:
            await coord.async_setup()

        # Should NOT attempt to restore
        mock_restore.assert_not_called()
        sl.restore_state.assert_not_called()


@pytest.mark.asyncio
async def test_manual_refresh_returns_the_machine_state(hass: HomeAssistant) -> None:
    """update_entity refreshes the push coordinator without failing it."""
    entry = _make_entry(hass)
    sl = _make_mock_sound_light(connected=True)
    coord = NanitSoundLightCoordinator(hass, entry, sl, MOCK_BABY_1)
    coord.async_set_updated_data(SoundLightFullState(power_on=False))
    sl.state = SoundLightFullState(power_on=True)

    await coord.async_refresh()

    assert coord.last_update_success is True
    assert coord.data is sl.state


class TestClampRestoredValue:
    """Tests for _clamp_restored_value validation/clamping."""

    @pytest.mark.parametrize("field", ["brightness", "color_r", "color_g", "volume"])
    def test_unit_float_clamps_to_0_1(self, field: str) -> None:
        assert _clamp_restored_value(field, 1.5) == 1.0
        assert _clamp_restored_value(field, -0.3) == 0.0

    @pytest.mark.parametrize("field", ["brightness", "color_r", "color_g", "volume"])
    def test_unit_float_passes_valid(self, field: str) -> None:
        assert _clamp_restored_value(field, 0.5) == 0.5
        assert _clamp_restored_value(field, 0) == 0.0
        assert _clamp_restored_value(field, 1) == 1.0

    @pytest.mark.parametrize("field", ["brightness", "color_r", "color_g", "volume"])
    def test_unit_float_rejects_non_numeric(self, field: str) -> None:
        assert _clamp_restored_value(field, "high") is None
        assert _clamp_restored_value(field, None) is None

    @pytest.mark.parametrize("field", ["brightness", "color_r", "color_g", "volume"])
    def test_unit_float_rejects_nan_inf(self, field: str) -> None:
        assert _clamp_restored_value(field, float("nan")) is None
        assert _clamp_restored_value(field, float("inf")) is None
        assert _clamp_restored_value(field, float("-inf")) is None

    @pytest.mark.parametrize("field", ["light_enabled", "sound_on", "power_on"])
    def test_bool_passes_valid(self, field: str) -> None:
        assert _clamp_restored_value(field, True) is True
        assert _clamp_restored_value(field, False) is False

    @pytest.mark.parametrize("field", ["light_enabled", "sound_on", "power_on"])
    def test_bool_rejects_non_bool(self, field: str) -> None:
        assert _clamp_restored_value(field, 1) is None
        assert _clamp_restored_value(field, "true") is None

    def test_current_track_passes_string(self) -> None:
        assert _clamp_restored_value("current_track", "rain") == "rain"

    def test_current_track_rejects_non_string(self) -> None:
        assert _clamp_restored_value("current_track", 42) is None

    @pytest.mark.parametrize("field", ["temperature_c", "humidity_pct"])
    def test_finite_float_passes_valid(self, field: str) -> None:
        assert _clamp_restored_value(field, 22.5) == 22.5
        assert _clamp_restored_value(field, -10) == -10.0

    @pytest.mark.parametrize("field", ["temperature_c", "humidity_pct"])
    def test_finite_float_rejects_nan_inf(self, field: str) -> None:
        assert _clamp_restored_value(field, float("nan")) is None
        assert _clamp_restored_value(field, float("inf")) is None

    @pytest.mark.parametrize("field", ["temperature_c", "humidity_pct"])
    def test_finite_float_rejects_non_numeric(self, field: str) -> None:
        assert _clamp_restored_value(field, "warm") is None

    def test_unknown_field_returns_none(self) -> None:
        assert _clamp_restored_value("unknown_field", 42) is None


@pytest.mark.parametrize("value", [0, 1, 8])
def test_restore_clock_brightness_native_integer(value: int) -> None:
    assert _clamp_restored_value("clock_brightness", value) == value


@pytest.mark.parametrize("value", [True, False, -1, 9, 1.0, "1", None])
def test_restore_clock_brightness_rejects_invalid_values(value: object) -> None:
    assert _clamp_restored_value("clock_brightness", value) is None


async def test_clock_settings_persist_and_restore_false_and_zero(hass: HomeAssistant) -> None:
    entry = _make_entry(hass)
    coord = NanitSoundLightCoordinator(hass, entry, _make_mock_sound_light(), MOCK_BABY_1)
    state = SoundLightFullState(clock_enabled=False, clock_brightness=0)
    with patch.object(coord._store, "async_save", new_callable=AsyncMock) as save:
        await coord._async_save_state(state)
    saved = save.call_args.args[0]
    assert saved["clock_enabled"] is False
    assert saved["clock_brightness"] == 0
    with patch.object(coord._store, "async_load", new_callable=AsyncMock, return_value=saved):
        restored = await coord._async_restore_state()
    assert restored == state
