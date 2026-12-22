"""Switch platform for Nanit."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import Any

from homeassistant.components.switch import SwitchDeviceClass, SwitchEntity, SwitchEntityDescription
from homeassistant.const import STATE_OFF, STATE_ON, EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from aionanit import NanitCamera
from aionanit.models import CameraState

from . import NanitConfigEntry
from .aionanit_sl.exceptions import NanitTransportError
from .const import DOMAIN
from .coordinator import NanitPushCoordinator, NanitSoundLightCoordinator
from .entity import NanitEntity, NanitSoundLightEntity, camera_power_on

PARALLEL_UPDATES = 0

_LOGGER = logging.getLogger(__name__)

# After the last command has run, ignore contradicting push updates for this many
# seconds, unless the camera already reported it.
# The Nanit camera may echo the *old* state before processing the command;
# empirical data shows the stale-then-confirmed cycle completes within ~12 s.
_COMMAND_GRACE_PERIOD: float = 15.0


@dataclass(frozen=True, kw_only=True)
class NanitSwitchEntityDescription(SwitchEntityDescription):
    """Describe a Nanit switch."""

    value_fn: Callable[[CameraState], bool | None]
    turn_on_fn: Callable[[NanitCamera], Coroutine[Any, Any, Any]]
    turn_off_fn: Callable[[NanitCamera], Coroutine[Any, Any, Any]]
    # Turn off through the camera entity's turn_off when it is added (#286).
    sleeps_camera: bool = False


SWITCHES: tuple[NanitSwitchEntityDescription, ...] = (
    NanitSwitchEntityDescription(
        key="camera_power",
        translation_key="camera_power",
        icon="mdi:power",
        entity_registry_enabled_default=True,
        device_class=SwitchDeviceClass.SWITCH,
        value_fn=camera_power_on,
        turn_on_fn=lambda cam: cam.async_set_settings(sleep_mode=False),
        turn_off_fn=lambda cam: cam.async_set_settings(sleep_mode=True),
        sleeps_camera=True,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NanitConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Nanit switches for all devices on the account."""
    entities: list[SwitchEntity] = []
    for cam_data in entry.runtime_data.cameras.values():
        for description in SWITCHES:
            entities.append(
                NanitSwitch(
                    cam_data.push_coordinator,
                    cam_data.camera,
                    description,
                    camera_sleepers=entry.runtime_data.camera_sleepers,
                    power_locks=entry.runtime_data.power_locks,
                )
            )

    # Sound & Light Machine switches
    for speaker_data in entry.runtime_data.speakers.values():
        entities.append(NanitSLPowerSwitch(speaker_data.coordinator))
        entities.append(NanitSLSoundSwitch(speaker_data.coordinator))
        entities.append(NanitSLClockDisplaySwitch(speaker_data.coordinator))

    async_add_entities(entities)


class NanitSwitch(NanitEntity, RestoreEntity, SwitchEntity):
    """Nanit switch entity."""

    entity_description: NanitSwitchEntityDescription

    def __init__(
        self,
        coordinator: NanitPushCoordinator,
        camera: NanitCamera,
        description: NanitSwitchEntityDescription,
        *,
        camera_sleepers: dict[str, Callable[[], Coroutine[Any, Any, None]]] | None = None,
        power_locks: dict[str, asyncio.Lock] | None = None,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self.entity_description = description
        self._camera = camera
        # The camera entities' turn_off by uid. Turning the camera off through
        # it cancels a stream start in flight and holds back stream requests
        # until the camera reports itself asleep (#286).
        self._camera_sleepers = camera_sleepers
        # The camera entity holds the same lock, so power commands from either
        # run one at a time (#292). Only the power switch takes it.
        self._power_lock: asyncio.Lock | None = None
        if description.sleeps_camera:
            self._power_lock = (
                asyncio.Lock()
                if power_locks is None
                else power_locks.setdefault(camera.uid, asyncio.Lock())
            )
        self._attr_is_on: bool | None = None
        # Track the last command so stale push events are suppressed.
        self._command_state: bool | None = None
        self._command_ts: float = 0.0
        # Commands queued or in flight.
        self._pending_commands = 0
        self._attr_unique_id = f"{camera.uid}_{description.key}"
        if coordinator.data is not None:
            self._attr_is_on = self.entity_description.value_fn(coordinator.data)

    async def async_added_to_hass(self) -> None:
        """Restore last known state on startup.

        Only restore from concrete on/off states; treat unavailable/unknown
        as "no info" so a disconnect at shutdown doesn't pin the entity to
        off until the next coordinator update.
        """
        await super().async_added_to_hass()
        if (
            self._attr_is_on is None
            and (last_state := await self.async_get_last_state()) is not None
            and last_state.state in (STATE_ON, STATE_OFF)
        ):
            self._attr_is_on = last_state.state == STATE_ON

    @property
    def is_on(self) -> bool | None:
        """Return true if the switch is on.

        Returns None (unknown) when no live or restored data is available,
        so that the HA frontend does not misleadingly show 'off'.
        """
        return self._attr_is_on

    def _handle_coordinator_update(self) -> None:
        """Handle updated data from the coordinator.

        While a command is queued or in flight the newest one is shown,
        whatever the camera reports, and ``_settle`` catches up after it.

        If the camera hasn't reported it by then, push events that
        contradict the expected state are suppressed for
        ``_COMMAND_GRACE_PERIOD`` seconds to prevent the camera's stale
        echo from bouncing the HA state.  Once the push
        state matches the command (confirming it was applied) or the grace
        period expires, normal push handling resumes.
        """
        if self.coordinator.data is not None and not self._pending_commands:
            new_value = self.entity_description.value_fn(self.coordinator.data)
            if new_value is not None:
                if self._command_state is not None:
                    elapsed = time.monotonic() - self._command_ts
                    if elapsed < _COMMAND_GRACE_PERIOD:
                        if new_value == self._command_state:
                            # Push confirms the command — accept and clear.
                            self._command_state = None
                            self._attr_is_on = new_value
                        else:
                            # Stale push contradicts the command — skip.
                            _LOGGER.debug(
                                "Ignoring stale push for %s (got %s, expected %s, %.1fs after command)",
                                self.entity_description.key,
                                new_value,
                                self._command_state,
                                elapsed,
                            )
                    else:
                        # Grace period expired — accept whatever the camera says.
                        self._command_state = None
                        self._attr_is_on = new_value
                else:
                    self._attr_is_on = new_value
            # If new_value is None, keep the previous _attr_is_on (last-known).
        self.async_write_ha_state()

    def _camera_sleeper(self) -> Callable[[], Coroutine[Any, Any, None]] | None:
        """Return the camera entity's turn_off to sleep through, if it is added."""
        if not self.entity_description.sleeps_camera or self._camera_sleepers is None:
            return None
        return self._camera_sleepers.get(self._camera.uid)

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the switch."""
        await self._async_command(True, self._async_send(self.entity_description.turn_on_fn))

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the switch."""
        # The camera entity's turn_off takes the power lock itself.
        sleep = self._camera_sleeper()
        await self._async_command(
            False,
            sleep() if sleep else self._async_send(self.entity_description.turn_off_fn),
        )

    async def _async_send(self, send: Callable[[NanitCamera], Awaitable[Any]]) -> None:
        """Send a command, after any power command ahead of it."""
        async with self._power_lock or contextlib.nullcontext():
            await send(self._camera)

    async def _async_command(self, state: bool, command: Coroutine[Any, Any, None]) -> None:
        """Run a command, showing the newest one until none is left to run."""
        previous = self._attr_is_on
        self._attr_is_on = state
        self._command_state = state
        self._pending_commands += 1
        done: bool | None = None
        try:
            self.async_write_ha_state()
            await command
            done = state
        except Exception:
            _LOGGER.warning(
                "Failed to turn %s %s", "on" if state else "off", self.entity_description.key
            )
            raise
        finally:
            self._pending_commands -= 1
            if not self._pending_commands:
                self._settle(done, previous)

    def _settle(self, done: bool | None, previous: bool | None) -> None:
        """Go back to what the camera reports, now that no command is left to run.

        ``done`` is the state the last command to end set, None if it failed or
        was cancelled.
        """
        data = self.coordinator.data
        reported = self.entity_description.value_fn(data) if data is not None else None
        if done != self._command_state:
            # The command shown isn't known to have gone through.
            self._attr_is_on = previous if reported is None else reported
            self._command_state = None
            self.async_write_ha_state()
        elif reported == self._command_state:
            self._command_state = None
        else:
            # Not reported yet, so hold back stale pushes for a while.
            self._command_ts = time.monotonic()


# --- Sound & Light Machine switches ---


class NanitSLPowerSwitch(NanitSoundLightEntity, SwitchEntity):
    """Power switch for the Nanit Sound & Light Machine."""

    _attr_translation_key = "sound_machine_switch"
    _attr_icon = "mdi:power"
    _attr_device_class = SwitchDeviceClass.SWITCH

    def __init__(
        self,
        coordinator: NanitSoundLightCoordinator,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.sound_light.speaker_uid}_sound_machine_switch"

    @property
    def is_on(self) -> bool | None:
        """Return True if the device is powered on."""
        if self.coordinator.data is None:
            return None
        result: bool | None = self.coordinator.data.power_on
        return result

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn the device on."""
        try:
            await self.coordinator.sound_light.async_set_power(True)
        except NanitTransportError as err:
            _LOGGER.error("Failed to turn on S&L device: %s", err)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="sl_power_on_failed",
            ) from err

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn the device off."""
        try:
            await self.coordinator.sound_light.async_set_power(False)
        except NanitTransportError as err:
            _LOGGER.error("Failed to turn off S&L device: %s", err)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="sl_power_off_failed",
            ) from err


class NanitSLSoundSwitch(NanitSoundLightEntity, SwitchEntity):
    """Sound on/off switch for the Nanit Sound & Light Machine."""

    _attr_translation_key = "sl_sound_switch"
    _attr_icon = "mdi:music-note"
    _attr_device_class = SwitchDeviceClass.SWITCH

    def __init__(
        self,
        coordinator: NanitSoundLightCoordinator,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.sound_light.speaker_uid}_sl_sound_switch"

    @property
    def is_on(self) -> bool | None:
        """Return True if sound is on."""
        if self.coordinator.data is None:
            return None
        result: bool | None = self.coordinator.data.sound_on
        return result

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn sound on."""
        try:
            await self.coordinator.sound_light.async_set_sound_on(True)
        except NanitTransportError as err:
            _LOGGER.error("Failed to turn on S&L sound: %s", err)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="sl_sound_on_failed",
            ) from err

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn sound off."""
        try:
            await self.coordinator.sound_light.async_set_sound_on(False)
        except NanitTransportError as err:
            _LOGGER.error("Failed to turn off S&L sound: %s", err)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="sl_sound_off_failed",
            ) from err


class NanitSLClockDisplaySwitch(NanitSoundLightEntity, SwitchEntity):
    """Show or hide the speaker clock independently of its brightness."""

    _attr_translation_key = "sl_clock_display"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: NanitSoundLightCoordinator) -> None:
        """Initialize the clock display switch."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.sound_light.speaker_uid}_sl_clock_display"

    @property
    def is_on(self) -> bool | None:
        """Return the reported clock display setting."""
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.clock_enabled

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Show the clock."""
        await self._async_set_enabled(True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Hide the clock."""
        await self._async_set_enabled(False)

    async def _async_set_enabled(self, enabled: bool) -> None:
        """Send a visibility-only command."""
        try:
            await self.coordinator.sound_light.async_set_clock_enabled(enabled)
        except NanitTransportError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="sl_clock_display_failed"
            ) from err
