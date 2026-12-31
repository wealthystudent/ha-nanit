"""Select platform for Nanit cameras and Sound & Light Machines."""

from __future__ import annotations

import logging
from collections import Counter

from homeassistant.components.select import SelectEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from . import NanitConfigEntry
from .aionanit_sl.exceptions import NanitTransportError
from .aionanit_sl.models import SoundLightFavorite
from .const import DEFAULT_SOUND_MACHINE_SOUNDS, DOMAIN
from .coordinator import NanitPushCoordinator, NanitSoundLightCoordinator
from .entity import NanitEntity, NanitSoundLightEntity
from .sanitize import sanitize_name

PARALLEL_UPDATES = 0

_LOGGER = logging.getLogger(__name__)

_DURATIONS = {
    "30_minutes": 1800,
    "1_hour": 3600,
    "2_hours": 7200,
    "4_hours": 14400,
    "8_hours": 28800,
    "12_hours": 43200,
    "24_hours": 86400,
    "continuous": -1,  # Nanit app timer "None". Zero plays the track once.
}
_DEFAULT_DURATION = "24_hours"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NanitConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Nanit select entities for all devices on the account."""
    entities: list[SelectEntity] = []
    for camera_data in entry.runtime_data.cameras.values():
        entities.append(NanitDurationSelect(camera_data.push_coordinator))
    for speaker_data in entry.runtime_data.speakers.values():
        entities.append(NanitSoundSelect(speaker_data.coordinator))
        entities.append(NanitFavoriteSelect(speaker_data.coordinator))
    async_add_entities(entities)


class NanitDurationSelect(NanitEntity, RestoreEntity, SelectEntity):
    """Choose the duration for the next camera sound machine start."""

    _attr_translation_key = "sound_machine_duration"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_current_option = _DEFAULT_DURATION

    def __init__(self, coordinator: NanitPushCoordinator) -> None:
        """Attach the preference to one camera."""
        super().__init__(coordinator)
        self._attr_options = list(_DURATIONS)
        self._attr_unique_id = f"{coordinator.camera.uid}_sound_machine_duration"

    @property
    def available(self) -> bool:
        """Keep the preference available across camera disconnections."""
        return True

    async def async_added_to_hass(self) -> None:
        """Restore the last valid selection without issuing a playback command."""
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        self._set_duration(last.state if last and last.state in _DURATIONS else _DEFAULT_DURATION)

    def _set_duration(self, option: str) -> None:
        self.coordinator.playback_duration = _DURATIONS[option]
        self._attr_current_option = option

    async def async_select_option(self, option: str) -> None:
        """Apply the selection on the next Play or track selection."""
        self._set_duration(option)
        self.async_write_ha_state()


class NanitSoundSelect(NanitSoundLightEntity, SelectEntity):
    """Select entity to choose which sound the Sound & Light Machine plays."""

    _attr_translation_key = "sound_machine_sound"
    _attr_icon = "mdi:playlist-music"

    def __init__(
        self,
        coordinator: NanitSoundLightCoordinator,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.sound_light.speaker_uid}_sound_machine_sound"

    @property
    def options(self) -> list[str]:
        """Return available sound options from device state."""
        if self.coordinator.data is not None and self.coordinator.data.available_tracks:
            return list(self.coordinator.data.available_tracks)
        return [s.replace("_", " ").title() for s in DEFAULT_SOUND_MACHINE_SOUNDS]

    @property
    def current_option(self) -> str | None:
        """Return the currently selected sound track."""
        if self.coordinator.data is None:
            return None
        result: str | None = self.coordinator.data.current_track
        return result

    async def async_select_option(self, option: str) -> None:
        """Change the selected sound track via local WebSocket."""
        try:
            await self.coordinator.sound_light.async_set_track(option)
        except NanitTransportError as err:
            _LOGGER.error("Failed to set sound to %s: %s", option, err)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="sl_track_failed",
                translation_placeholders={"option": option},
            ) from err


def favorite_option_labels(favorites: tuple[SoundLightFavorite, ...]) -> dict[str, int]:
    """Map each favourite to the label shown in the select, keyed label -> id.

    Labels are the favourite names, in the order the machine stores them.
    Names are sanitized first. A name shared by more than one favourite gets
    its id appended so every option stays unique, and a favourite with no
    usable name falls back to "Favorite <id>". A label is also changed when
    it would collide with one already assigned, so a disambiguated
    "Name (1)" cannot hide another favourite literally named "Name (1)".
    """
    names = [sanitize_name(favorite.name) or f"Favorite {favorite.id}" for favorite in favorites]
    counts = Counter(names)
    labels: dict[str, int] = {}
    for favorite, name in zip(favorites, names, strict=True):
        if counts[name] == 1 and name not in labels:
            labels[name] = favorite.id
            continue
        label = f"{name} ({favorite.id})"
        extra = 2
        while label in labels:
            label = f"{name} ({favorite.id}) ({extra})"
            extra += 1
        labels[label] = favorite.id
    return labels


class NanitFavoriteSelect(NanitSoundLightEntity, SelectEntity):
    """Select entity to play one of the favourites stored on the machine."""

    _attr_translation_key = "sound_machine_favorite"
    _attr_icon = "mdi:star-outline"

    def __init__(
        self,
        coordinator: NanitSoundLightCoordinator,
    ) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.sound_light.speaker_uid}_sound_machine_favorite"

    def _labels(self) -> dict[str, int]:
        if self.coordinator.data is None:
            return {}
        return favorite_option_labels(self.coordinator.data.favorites)

    @property
    def available(self) -> bool:
        """Unavailable until the machine has reported at least one favourite."""
        return super().available and bool(self._labels())

    @property
    def options(self) -> list[str]:
        """Return the favourite names, in the order stored on the machine."""
        return list(self._labels())

    @property
    def current_option(self) -> str | None:
        """Return the active favourite's label, or None if none matches."""
        if self.coordinator.data is None:
            return None
        active = self.coordinator.data.current_favorite_id
        if active is None:
            return None
        for label, favorite_id in self._labels().items():
            if favorite_id == active:
                return label
        return None

    async def async_select_option(self, option: str) -> None:
        """Play the favourite with this name."""
        favorite_id = self._labels().get(option)
        if favorite_id is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="sl_favorite_unknown",
                translation_placeholders={"option": sanitize_name(option)},
            )
        try:
            await self.coordinator.sound_light.async_set_favorite(favorite_id)
        except NanitTransportError as err:
            _LOGGER.error("Failed to play favorite %s: %s", favorite_id, err)
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="sl_favorite_failed",
                translation_placeholders={"option": sanitize_name(option)},
            ) from err
