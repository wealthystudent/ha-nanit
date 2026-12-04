"""Event platform for Nanit."""

from __future__ import annotations

import logging
import math
import re
import time as time_mod
from collections import deque
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from homeassistant.components.event import EventEntity
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later

from aionanit.models import CloudEvent

from . import NanitConfigEntry
from .const import CLOUD_EVENT_WINDOW
from .coordinator import NanitCloudCoordinator
from .entity import NanitCloudEntity
from .hub import async_add_device_entities

PARALLEL_UPDATES = 0

_LOGGER = logging.getLogger(__name__)

# Nanit message types with an event type of their own. MOTION and SOUND are
# what the Motion and Sound sensors already read. TEMPERATURE and HUMIDITY
# are named as Nanit alert types by two projects: scgreenhalgh/home_assistant_nanit
# for this list (pkg/notification/types.go) and eyalmichon/nanit-bridge for
# Nanit's push notifications. The other types scgreenhalgh lists are not
# confirmed anywhere else, so they fire as "other", like any type not named
# here, with the type Nanit gave in the nanit_type attribute.
NOTIFICATION_EVENT_TYPES: dict[str, str] = {
    "MOTION": "motion",
    "SOUND": "sound",
    "TEMPERATURE": "temperature",
    "HUMIDITY": "humidity",
}
EVENT_TYPE_OTHER = "other"
ATTR_NANIT_TYPE = "nanit_type"

# Only a short uppercase token is passed on from a type Nanit sent.
_NANIT_TYPE_RE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")

# Before 2026.8, HA stamps each event with plain utcnow() to the millisecond,
# so events fired in one go share a state and state triggers see only the
# first. There, the events of one poll fire this many seconds apart. From
# 2026.8, HA steps each timestamp itself and they all fire at once.
EVENT_GAP = 0.01 if (MAJOR_VERSION, MINOR_VERSION) < (2026, 8) else 0.0


def _event_for(raw_type: Any) -> tuple[str, dict[str, str]]:
    """Return the event type and attributes for a Nanit message type."""
    nanit_type = raw_type.upper() if isinstance(raw_type, str) else ""
    if (event_type := NOTIFICATION_EVENT_TYPES.get(nanit_type)) is not None:
        return event_type, {}
    if not _NANIT_TYPE_RE.fullmatch(nanit_type):
        return EVENT_TYPE_OTHER, {}
    return EVENT_TYPE_OTHER, {ATTR_NANIT_TYPE: nanit_type}


def _newest_id(events: Iterable[CloudEvent]) -> int | None:
    """Return the highest message id in ``events``, or None when none has one."""
    return max((e.message_id for e in events if e.message_id is not None), default=None)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: NanitConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Nanit notification events for all cameras on the account."""
    async_add_device_entities(
        hass,
        entry,
        async_add_entities,
        lambda devices: [
            NanitNotificationEvent(cam_data.cloud_coordinator)
            for cam_data in devices.cameras
            if cam_data.cloud_coordinator is not None
        ],
    )


class NanitNotificationEvent(NanitCloudEntity, EventEntity):
    """Fires once for each new message in the baby's Nanit notification list.

    Messages are told apart by their id, which Nanit raises for each new
    one. The list the entity first sees after setup is what was already there:
    nothing fires for it, so a restart or reload never fires a message
    again. A message older than CLOUD_EVENT_WINDOW fires nothing either, and
    several of the same kind in one poll fire one event.
    """

    _attr_translation_key = "notification"

    def __init__(self, coordinator: NanitCloudCoordinator) -> None:
        """Initialize."""
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.baby.camera_uid}_cloud_notification"
        self._attr_event_types = [*NOTIFICATION_EVENT_TYPES.values(), EVENT_TYPE_OTHER]
        # The newest message id seen; None until one with an id is seen.
        self._last_id: int | None = None
        self._seen_first_list = False
        # Events waiting for EVENT_GAP to pass, and the timer for the next one.
        self._queued: deque[tuple[str, dict[str, str] | None]] = deque()
        self._cancel_next: CALLBACK_TYPE | None = None

    async def async_added_to_hass(self) -> None:
        """Take the list already fetched as the messages that came before."""
        await super().async_added_to_hass()
        self.async_on_remove(self._drop_queued)
        if self.coordinator.data is not None:
            self._take_first_list(self.coordinator.data)

    def _take_first_list(self, events: list[CloudEvent]) -> None:
        self._seen_first_list = True
        self._last_id = _newest_id(events)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Write the state, then fire an event for each new message."""
        # Back from unavailable first: state triggers ignore a change out of
        # unavailable, so an event fired from there would reach no automation.
        self.async_write_ha_state()
        events = self.coordinator.data
        if events is not None:
            if self._seen_first_list:
                self._fire_new(events)
            else:
                self._take_first_list(events)

    def _fire_new(self, events: list[CloudEvent]) -> None:
        last_id = self._last_id
        new = sorted(
            (
                e
                for e in events
                if e.message_id is not None and (last_id is None or e.message_id > last_id)
            ),
            key=lambda e: e.message_id or 0,
        )
        if not new:
            return
        self._last_id = new[-1].message_id
        # Nanit's clock against Home Assistant's, as the Motion and Sound
        # sensors compare them.
        cutoff = time_mod.time() - CLOUD_EVENT_WINDOW
        fired: set[tuple[str, str | None]] = set()
        for event in new:
            timestamp = event.timestamp
            if (
                isinstance(timestamp, bool)
                or not isinstance(timestamp, int | float)
                or not math.isfinite(timestamp)
                or timestamp < cutoff
            ):
                continue
            event_type, attributes = _event_for(event.event_type)
            key = (event_type, attributes.get(ATTR_NANIT_TYPE))
            if key in fired:
                continue
            fired.add(key)
            if event_type == EVENT_TYPE_OTHER:
                _LOGGER.debug(
                    "Nanit notification of type %s fired as other",
                    attributes.get(ATTR_NANIT_TYPE, "(unreadable)"),
                )
            self._queued.append((event_type, attributes or None))
        if self._cancel_next is None:
            self._fire_queued()

    @callback
    def _fire_queued(self, _now: datetime | None = None) -> None:
        """Fire the queued events, EVENT_GAP apart."""
        self._cancel_next = None
        if not self.available:
            # The poll failed since: drop what is left rather than fire from
            # unavailable, where no state trigger would see it.
            self._queued.clear()
            return
        while self._queued:
            self._trigger_event(*self._queued.popleft())
            self.async_write_ha_state()
            if EVENT_GAP and self._queued:
                self._cancel_next = async_call_later(self.hass, EVENT_GAP, self._fire_queued)
                return

    @callback
    def _drop_queued(self) -> None:
        if self._cancel_next is not None:
            self._cancel_next()
            self._cancel_next = None
        self._queued.clear()
