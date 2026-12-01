"""Button platform for Nanit."""

from __future__ import annotations

import asyncio
import logging
import time

from homeassistant.components.button import ButtonDeviceClass, ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from aionanit import NanitCamera
from aionanit.exceptions import (
    NanitCameraUnavailable,
    NanitRebootRefused,
    NanitTransportError,
)

from . import NanitConfigEntry
from .const import DOMAIN
from .coordinator import NanitPushCoordinator
from .entity import NanitEntity
from .hub import async_add_device_entities

# Presses are serialized per camera by the entity's own lock, so one camera's
# restart doesn't wait for another's.
PARALLEL_UPDATES = 0

_LOGGER = logging.getLogger(__name__)

# A second press while the camera is still coming back would restart it again.
# The Nanit app waits about two minutes for it to return.
RESTART_COOLDOWN: float = 120.0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NanitConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up a restart button for each camera."""
    async_add_device_entities(
        hass,
        entry,
        async_add_entities,
        lambda devices: [
            NanitRestartButton(cam_data.push_coordinator, cam_data.camera)
            for cam_data in devices.cameras
        ],
    )


class NanitRestartButton(NanitEntity, ButtonEntity):
    """Restart the camera, as the Nanit app's "Reboot camera" does."""

    _attr_device_class = ButtonDeviceClass.RESTART
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "restart"

    def __init__(self, coordinator: NanitPushCoordinator, camera: NanitCamera) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self._camera = camera
        self._attr_unique_id = f"{camera.uid}_restart"
        self._sent_at: float | None = None
        self._press_lock = asyncio.Lock()

    async def async_press(self) -> None:
        """Send one restart, unless one was sent in the last two minutes."""
        async with self._press_lock:
            await self._async_press()

    async def _async_press(self) -> None:
        now = time.monotonic()
        if self._sent_at is not None and now - self._sent_at < RESTART_COOLDOWN:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="restart_in_progress",
            )
        try:
            await self._camera.async_reboot()
        except asyncio.CancelledError:
            # It may have gone out already, so don't let a re-press restart it again.
            self._sent_at = time.monotonic()
            raise
        except NanitCameraUnavailable as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="restart_unavailable",
            ) from err
        except NanitRebootRefused as err:
            # It went out, so a re-press could restart a camera that did restart.
            self._sent_at = time.monotonic()
            _LOGGER.warning("Camera %s refused the restart: %s", self._camera.uid, err)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="restart_refused",
            ) from err
        except NanitTransportError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="restart_failed",
            ) from err
        self._sent_at = time.monotonic()
