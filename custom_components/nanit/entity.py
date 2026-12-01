"""Base entities for Nanit."""

from __future__ import annotations

from typing import Any, cast

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from aionanit.exceptions import NanitCameraUnavailable, NanitError
from aionanit.models import CameraState

from .const import DOMAIN
from .coordinator import (
    NanitCareLogCoordinator,
    NanitCloudCoordinator,
    NanitNetworkCoordinator,
    NanitPushCoordinator,
    NanitSoundLightCoordinator,
)
from .device_links import HAS_DEVICE_ID_LINKS, async_get_device
from .sanitize import display_name, speaker_display_name


def camera_power_on(state: CameraState) -> bool | None:
    """Return whether the camera is on (not in sleep mode), or None if unknown.

    The camera power switch and the read-only camera power sensor both use
    this, so the two always mean the same thing.
    """
    sleep_mode = state.settings.sleep_mode
    return None if sleep_mode is None else not sleep_mode


def camera_command_error(err: NanitError) -> HomeAssistantError:
    """Return the error to raise when a command to the camera failed."""
    key = (
        "camera_unavailable" if isinstance(err, NanitCameraUnavailable) else "camera_command_failed"
    )
    return HomeAssistantError(translation_domain=DOMAIN, translation_key=key)


class NanitEntity(CoordinatorEntity[NanitPushCoordinator]):
    """Base entity for Nanit — backed by the push coordinator."""

    _attr_has_entity_name = True

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.camera.uid)},
            name=display_name(self.coordinator.baby.name, self.coordinator.baby.uid),
            manufacturer="Nanit",
        )

    @property
    def available(self) -> bool:
        """Return True when the coordinator has data and camera is connected.

        Follows the Shelly pattern: both last_update_success and the WS
        connection flag must be True.
        """
        return (
            self.coordinator.last_update_success
            and self.coordinator.data is not None
            and self.coordinator.connected
        )


class NanitBreathingEntity(NanitEntity):
    """Base for the breathing entities (Nanit Breathing Wear), read only.

    Available only while a session runs and its status is current, so a
    value is never left showing after the session or the link stops. The
    coordinator clears ``breathing_current`` once no status came for a while.
    """

    @property
    def available(self) -> bool:
        """Return True when connected, a session runs, and its status is current."""
        if not super().available or self.coordinator.data is None:
            return False
        return (
            self.coordinator.breathing_current
            and self.coordinator.data.breathing.session_state == "running"
        )


class NanitCloudEntity(CoordinatorEntity[NanitCloudCoordinator]):
    """Base entity for Nanit cloud-polled data."""

    _attr_has_entity_name = True

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.baby.camera_uid)},
            name=display_name(self.coordinator.baby.name, self.coordinator.baby.uid),
            manufacturer="Nanit",
        )


class NanitSoundLightEntity(CoordinatorEntity[NanitSoundLightCoordinator]):
    """Base entity for the Nanit Sound & Light Machine — backed by the push coordinator."""

    _attr_has_entity_name = True

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info — its own device, keyed by the speaker's uid.

        Linked to the baby's camera via via_device only when a camera
        exists on the account (standalone speakers have none).
        """
        baby = self.coordinator.baby
        speaker_uid = self.coordinator.sound_light.speaker_uid
        if baby.uid:
            name = f"{display_name(baby.name, baby.uid)} Sound & Light"
        else:
            # Unpaired speaker: the placeholder baby carries the machine's
            # own name from the Nanit app.
            name = speaker_display_name(baby.name, speaker_uid)
        info = DeviceInfo(
            identifiers={(DOMAIN, speaker_uid)},
            name=name,
            manufacturer="Nanit",
            model="Sound & Light Machine",
        )
        camera_uid = self.coordinator.via_camera_uid
        if not camera_uid:
            return info
        if not HAS_DEVICE_ID_LINKS:
            # HA before 2026.8 only knows the identifier form (see device_links).
            cast(dict[str, Any], info)["via_device"] = (DOMAIN, camera_uid)
            return info
        # via_device_id must name a registered device, or HA refuses the
        # entity. async_setup_entry registers every camera device before the
        # platforms run, so the lookup only misses if the camera is gone.
        if self.hass is None:
            return info
        camera_device = async_get_device(
            dr.async_get(self.hass),
            (DOMAIN, camera_uid),
            self.coordinator.config_entry.entry_id,
        )
        if camera_device is None:
            return info
        # DeviceInfo is a dataclass from HA 2026.11 on, and writing to it like
        # a dict is deprecated, so the link is passed when it is built.
        return DeviceInfo(
            identifiers={(DOMAIN, speaker_uid)},
            name=name,
            manufacturer="Nanit",
            model="Sound & Light Machine",
            via_device_id=camera_device.id,
        )

    @property
    def available(self) -> bool:
        """Return True when the coordinator has data and the device is reachable.

        Mirrors the camera entities (and HA quality-scale guidance): when we
        can't talk to the device, entities go unavailable rather than showing
        stale values as live. The coordinator's `connected` flag is debounced
        by a grace period, so brief reconnects don't flash "Unavailable". The
        connectivity binary sensor and connection-mode sensor override this
        so they can keep reporting the disconnected state.
        """
        return (
            self.coordinator.last_update_success
            and self.coordinator.data is not None
            and self.coordinator.connected
        )


class NanitNetworkEntity(CoordinatorEntity[NanitNetworkCoordinator]):
    """Base entity for network diagnostic sensors — backed by the network coordinator."""

    _attr_has_entity_name = True

    @property
    def device_info(self) -> DeviceInfo:
        """Return device info."""
        return DeviceInfo(
            identifiers={(DOMAIN, self.coordinator.baby.camera_uid)},
            name=display_name(self.coordinator.baby.name, self.coordinator.baby.uid),
            manufacturer="Nanit",
        )


class NanitCareLogEntity(CoordinatorEntity[NanitCareLogCoordinator]):
    """Base entity for Care Log sensors — backed by the baby's care log reader.

    Care logs belong to the baby, so the entity does too: it is on the
    baby's camera device only when that camera registered one this run
    (``camera_uid``), and has no device otherwise.
    """

    _attr_has_entity_name = True

    def __init__(self, coordinator: NanitCareLogCoordinator, *, camera_uid: str | None) -> None:
        """Initialize, on the camera's device when ``camera_uid`` is given."""
        super().__init__(coordinator)
        self._camera_uid = camera_uid

    @property
    def device_info(self) -> DeviceInfo | None:
        """Return the camera's device when the baby has a camera that was set up."""
        if not self._camera_uid:
            return None
        return DeviceInfo(
            identifiers={(DOMAIN, self._camera_uid)},
            name=display_name(self.coordinator.baby.name, self.coordinator.baby.uid),
            manufacturer="Nanit",
        )
