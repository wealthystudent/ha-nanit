"""The Nanit integration."""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from aionanit.exceptions import NanitAuthError, NanitConnectionError

from .baby_code import BABY_CODE_LENGTH, baby_code
from .care_log_import import CareLogImporter
from .const import (
    CONF_BABY_NAME,
    CONF_BABY_UID,
    CONF_CAMERA_IP,
    CONF_CAMERA_IPS,
    CONF_CAMERA_UID,
    CONF_MANUAL_SPEAKERS,
    CONF_SPEAKER_IPS,
    CONF_STORE_CREDENTIALS,
    CONF_UNPAIRED_SPEAKERS,
    DOMAIN,
    LOGGER,
    PLATFORMS,
    READ_ONLY_PLATFORMS,
    is_care_log_statistics_enabled,
    is_read_only,
    unloaded_marker,
)
from .coordinator import NanitPushCoordinator, NanitSoundLightCoordinator
from .device_links import async_get_device
from .frontend import async_register_card
from .hub import CameraData, NanitHub, SpeakerData, _clean_uid
from .local_stream import LocalStreamEntry, async_setup_local_stream, async_unload_local_stream
from .log_redaction import async_install_stream_token_filter, async_remove_stream_token_filter
from .sanitize import display_name
from .services import async_setup_services

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


@dataclass
class NanitData:
    """Runtime data for a Nanit config entry."""

    hub: NanitHub
    cameras: dict[str, CameraData]
    speakers: dict[str, SpeakerData]
    # The platforms this setup forwarded. Unload must use these, not the
    # current options: turning read-only mode on or off changes the options
    # before the reload unloads the old set.
    platforms: list[Platform] = field(default_factory=lambda: list(PLATFORMS))
    # The local stream receiver's state for this entry, None when local
    # streaming is off or the receiver could not bind.
    local_stream: LocalStreamEntry | None = None
    # The care log statistics import, None when it is off or polling is.
    care_log_importer: CareLogImporter | None = None
    # Each camera entity's stop for its own pushes, run when Home Assistant
    # stops (the camera platform fills it in).
    push_stoppers: list[Callable[[], Coroutine[Any, Any, None]]] = field(default_factory=list)
    # Each added camera entity's turn_off, by camera uid. The power switch puts
    # the camera to sleep through it, so the same requests are held back (#286).
    camera_sleepers: dict[str, Callable[[], Coroutine[Any, Any, None]]] = field(
        default_factory=dict
    )
    # One lock per camera uid, held across each power command from the camera
    # entity or the power switch, so a quick off then on can't arrive out of
    # order and leave the camera asleep (#292).
    power_locks: dict[str, asyncio.Lock] = field(default_factory=dict)


type NanitConfigEntry = ConfigEntry[NanitData]


async def _async_shutdown_hub(hub: NanitHub) -> None:
    """Close the hub without letting the close mask why setup failed.

    Shielded so a cancellation arriving mid-close cannot abort the
    cleanup, and suppressed so a close-time error cannot replace the
    exception that brought us here.
    """
    with contextlib.suppress(Exception):
        await asyncio.shield(hub.async_close())


async def _async_close_hub(hass: HomeAssistant, hub: NanitHub) -> None:
    """Close the hub, also when whoever asked for the unload gives up on it.

    Closing can wait for an entry or a token renewal on its way. Home
    Assistant can't finish an unload cut short there, nor start another.
    While it stops it doesn't have to: the stop closes the hub too, without
    waiting for an entry, and the entry must not be set up again.
    """
    closing = hass.async_create_task(hub.async_close())
    while not closing.done():
        try:
            await asyncio.wait([closing])
        except asyncio.CancelledError:
            if hass.is_stopping:
                closing.cancel()
                raise
    await closing


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up what every Nanit sign-in shares: the care log actions."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: NanitConfigEntry) -> bool:
    """Set up Nanit from a config entry."""
    session = async_get_clientsession(hass)

    hub = NanitHub(hass, session, entry)
    try:
        await hub.async_setup()
    except NanitAuthError as err:
        await _async_shutdown_hub(hub)
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN,
            translation_key="auth_failed",
            translation_placeholders={"error": str(err)},
        ) from err
    except NanitConnectionError as err:
        await _async_shutdown_hub(hub)
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN,
            translation_key="connection_failed",
            translation_placeholders={"error": str(err)},
        ) from err
    except BaseException:
        # BaseException also covers CancelledError (HA cancelling setup at
        # shutdown or during a racing reload), which except Exception missed:
        # any camera or speaker the hub already started must still be
        # stopped, or its sockets and refresh loops leak past the cancelled
        # setup.
        await _async_shutdown_hub(hub)
        raise

    read_only = is_read_only(entry)
    platforms = READ_ONLY_PLATFORMS if read_only else PLATFORMS
    local_stream = await async_setup_local_stream(hass, entry)
    if local_stream is not None:
        # Runs on unload and on a setup that fails from here on.
        entry.async_on_unload(lambda: async_unload_local_stream(hass, local_stream))
    importer = (
        CareLogImporter(hass, entry, hub)
        if is_care_log_statistics_enabled(entry) and not entry.pref_disable_polling
        else None
    )
    entry.runtime_data = NanitData(
        hub=hub,
        cameras=hub.camera_data,
        speakers=hub.speaker_data,
        platforms=list(platforms),
        local_stream=local_stream,
        care_log_importer=importer,
    )

    await _async_migrate_sl_identities(hass, entry, hub)
    _async_remove_stale_devices(hass, entry, hub)
    _async_remove_deprecated_entities(hass, hub)
    if read_only:
        _async_remove_control_entities(hass, entry)
    else:
        _async_remove_read_only_entities(hass, entry, hub)

    # Home Assistant's stream and go2rtc logs would otherwise print the
    # access token that sits in the camera's stream URL.
    async_install_stream_token_filter(hass, entry.entry_id)
    entry.async_on_unload(lambda: async_remove_stream_token_filter(hass, entry.entry_id))

    _async_register_camera_devices(hass, entry, hub)

    # The card is registered in read-only mode too: skipping it would break an
    # existing card ("Custom element doesn't exist"), and its controls can't do
    # anything here (the control entities are gone and the camera refuses
    # turn_on/turn_off).
    await async_register_card(hass)
    await hass.config_entries.async_forward_entry_setups(entry, platforms)

    # update_listener fires for ANY entry mutation (data OR options).
    # Token refresh persists tokens via async_update_entry(data=...) which
    # must not trigger a reload — only genuine options changes should.
    entry.async_on_unload(
        entry.add_update_listener(_make_options_update_listener(dict(entry.options)))
    )

    # HA does not unload config entries when it stops, so without this the
    # sockets stay up and keep reconnecting until HA cancels the tasks,
    # which drags out shutdown. The push coordinators go first: they are
    # subscribed to the connections the hub is about to close, and would
    # otherwise start their 30s "still disconnected" timers.
    async def _async_close_on_stop(_event: Event) -> None:
        # First, while the camera sockets are still up: nothing else tells a
        # camera to stop pushing when Home Assistant stops, and a push left
        # running may hold one of its app slots (#279). Each stop bounds
        # itself, about 10 s at worst, and the cameras run side by side.
        stoppers = entry.runtime_data.push_stoppers
        if stoppers:
            await asyncio.shield(
                asyncio.gather(*(stop() for stop in stoppers), return_exceptions=True)
            )
        if importer is not None:
            with contextlib.suppress(Exception):
                await asyncio.shield(importer.async_stop())
        coordinators: list[NanitPushCoordinator | NanitSoundLightCoordinator] = [
            *(cam.push_coordinator for cam in entry.runtime_data.cameras.values()),
            *(speaker.coordinator for speaker in entry.runtime_data.speakers.values()),
        ]
        for coordinator in coordinators:
            with contextlib.suppress(Exception):
                await asyncio.shield(coordinator.async_shutdown())
        if local_stream is not None:
            # The receiver would otherwise keep the camera's push socket
            # open until Home Assistant cancels it.
            with contextlib.suppress(Exception):
                await asyncio.shield(async_unload_local_stream(hass, local_stream))
        await _async_shutdown_hub(hub)

    # async_listen rather than async_listen_once: the stop event only fires
    # once anyway, and a once-listener has already removed itself by then,
    # so an unload after stop would log "Unable to remove unknown job
    # listener" when it calls the remover again.
    entry.async_on_unload(hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, _async_close_on_stop))

    # Last, unlike the device clean-up above: the entities of the babies still
    # listed must be registered before another baby's are removed.
    _async_remove_stale_care_log_entities(hass, entry, hub)

    if importer is not None:
        importer.async_start()
        entry.async_on_unload(importer.async_stop)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: NanitConfigEntry) -> bool:
    """Unload a config entry."""
    # Tells the next setup in this run that it's a reload, which ends a local
    # streaming pause (#206). A restart keeps the pause.
    hass.data.setdefault(DOMAIN, {})[unloaded_marker(entry.entry_id)] = True
    unload_ok = await hass.config_entries.async_unload_platforms(
        entry, entry.runtime_data.platforms
    )
    if unload_ok:
        # Before the hub closes: a run under way ends, a database read
        # included, while the client it reads Nanit with still works.
        if (importer := entry.runtime_data.care_log_importer) is not None:
            await importer.async_stop()
        await _async_close_hub(hass, entry.runtime_data.hub)
    return unload_ok


async def async_migrate_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Migrate config entries to the current version.

    v1 stored baby/camera info in entry.data and had unique_id = camera_uid.
    v2 stores only auth info in entry.data, camera IPs in options, and uses
    unique_id = email (account-level).
    v2.2 drops password persistence: any stored password is scrubbed from
    entry.data (it was never read by anything — reauth always prompts).
    v2.3 drops the camera IP option: any saved camera IPs are removed from
    options (#176).
    """
    LOGGER.debug("Migrating Nanit config entry from version %s", config_entry.version)

    if config_entry.version > 2:
        # Future version — can't downgrade
        return False

    if config_entry.version == 1:
        new_data = {**config_entry.data}
        new_options = {**config_entry.options}

        # Move camera IP from entry.data to options["camera_ips"]
        camera_ip = new_data.pop(CONF_CAMERA_IP, None)
        camera_uid = new_data.get(CONF_CAMERA_UID)
        if camera_ip and camera_uid:
            camera_ips = new_options.get(CONF_CAMERA_IPS, {})
            camera_ips[camera_uid] = camera_ip
            new_options[CONF_CAMERA_IPS] = camera_ips

        # Remove baby/camera-specific fields (now fetched at runtime)
        new_data.pop(CONF_BABY_UID, None)
        new_data.pop(CONF_CAMERA_UID, None)
        new_data.pop(CONF_BABY_NAME, None)

        # Update unique_id to email if credentials were stored
        new_unique_id = new_data.get(CONF_EMAIL) or config_entry.unique_id

        hass.config_entries.async_update_entry(
            config_entry,
            data=new_data,
            options=new_options,
            unique_id=new_unique_id,
            version=2,
        )

        LOGGER.info("Migrated Nanit config entry to version 2 (multi-camera support)")

    if config_entry.version == 2 and config_entry.minor_version < 2:
        new_data = {**config_entry.data}
        new_data.pop(CONF_PASSWORD, None)
        new_data.pop(CONF_STORE_CREDENTIALS, None)
        hass.config_entries.async_update_entry(config_entry, data=new_data, minor_version=2)
        LOGGER.info("Migrated Nanit config entry to version 2.2 (stored password removed)")

    if config_entry.version == 2 and config_entry.minor_version < 3:
        # The camera IP option is gone (#176): current firmware rejects the
        # integration's token on the camera's local socket, so a saved IP only
        # kept a probe retrying the 403 every 5 minutes. Speaker IPs stay.
        new_options = {**config_entry.options}
        new_options.pop(CONF_CAMERA_IPS, None)
        hass.config_entries.async_update_entry(config_entry, options=new_options, minor_version=3)
        LOGGER.info("Migrated Nanit config entry to version 2.3 (camera IP option removed)")

    return True


# Unique-id suffixes owned by Sound & Light entities. Used to migrate
# exactly these from camera_uid-prefixed to speaker_uid-prefixed ids —
# camera entities share the camera_uid prefix and must not be touched.
_SL_UNIQUE_ID_SUFFIXES: tuple[str, ...] = (
    "sl_temperature",
    "sl_humidity",
    "sl_connection_mode",
    "sl_connectivity",
    "sound_machine_switch",
    "sl_sound_switch",
    "sound_machine_volume",
    "sound_machine_sound",
    "sound_light_light",
)


def _async_register_camera_devices(
    hass: HomeAssistant, entry: NanitConfigEntry, hub: NanitHub
) -> None:
    """Register each camera's device before any platform adds entities.

    A Sound & Light links to its camera by registry id (via_device_id), which
    HA rejects unless the camera device already exists. The platforms set up
    concurrently, so without this a speaker could be added before its camera.
    The fields match the camera entities' own DeviceInfo.
    """
    dev_reg = dr.async_get(hass)
    for camera_data in hub.camera_data.values():
        dev_reg.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, camera_data.camera.uid)},
            name=display_name(camera_data.baby.name, camera_data.baby.uid),
            manufacturer="Nanit",
        )


async def _async_migrate_sl_identities(
    hass: HomeAssistant, entry: NanitConfigEntry, hub: NanitHub
) -> None:
    """Move S&L registry identity from camera_uid to speaker_uid (idempotent).

    S&L entities and the S&L device were historically keyed on the camera's
    uid because setup required a camera. The speaker's own uid is the only
    identity that always exists, so unique_ids, the device registry
    identifier, and the speaker-IP option keys all move to it. Runs after
    the hub has resolved the account's camera→speaker pairing and before
    platforms register entities, so every migrated entity keeps its
    entity_id and history. Once migrated (or on a fresh install) nothing
    here matches and the function is a no-op.
    """
    # Pairings come from the hub's combined view (live babies plus the
    # legacy camera-keyed persisted map), so a pairing whose camera has
    # since left the account still migrates instead of being swept away.
    pairs: list[tuple[str, str]] = list(hub.camera_speaker_pairs.items())

    ent_reg = er.async_get(hass)
    dev_reg = dr.async_get(hass)

    for camera_uid, speaker_uid in pairs:
        old_ids = {
            f"{camera_uid}_{suffix}": f"{speaker_uid}_{suffix}" for suffix in _SL_UNIQUE_ID_SUFFIXES
        }
        collided: list[str] = []

        def _migrate_unique_id(
            entity_entry: er.RegistryEntry,
            old_ids: dict[str, str] = old_ids,
            collided: list[str] = collided,
        ) -> dict[str, Any] | None:
            new_unique_id = old_ids.get(entity_entry.unique_id)
            if new_unique_id is None:
                return None
            if ent_reg.async_get_entity_id(entity_entry.domain, DOMAIN, new_unique_id):
                collided.append(entity_entry.entity_id)
                return None
            LOGGER.info("Migrating %s unique_id to %s", entity_entry.entity_id, new_unique_id)
            return {"new_unique_id": new_unique_id}

        await er.async_migrate_entries(hass, entry.entry_id, _migrate_unique_id)

        # An old entity whose target unique_id was already taken can never
        # be served again (platforms only create speaker-keyed entities),
        # so drop it rather than leaving a dead registry row forever.
        for entity_id in collided:
            LOGGER.warning("Removing %s: its migrated unique_id is already taken", entity_id)
            ent_reg.async_remove(entity_id)

        old_device = async_get_device(
            dev_reg, (DOMAIN, f"{camera_uid}_sound_light"), entry.entry_id
        )
        if old_device is not None:
            taken = async_get_device(dev_reg, (DOMAIN, speaker_uid), entry.entry_id) is not None
            if not taken:
                # The lookup only sees this entry's devices. HA before 2026.8
                # keeps identifiers unique across entries, so another Nanit
                # entry holding the speaker's identifier surfaces here as a
                # collision instead, which gets the same warning.
                try:
                    dev_reg.async_update_device(
                        old_device.id, new_identifiers={(DOMAIN, speaker_uid)}
                    )
                except dr.DeviceIdentifierCollisionError:
                    taken = True
                else:
                    LOGGER.info(
                        "Migrated S&L device identifier %s_sound_light to %s",
                        camera_uid,
                        speaker_uid,
                    )
            if taken:
                LOGGER.warning(
                    "S&L device identifier %s already exists; leaving legacy device %s",
                    speaker_uid,
                    old_device.id,
                )

    # Re-key manual speaker IPs from camera_uid to speaker_uid. Runs before
    # the options update listener is registered, so this does not reload.
    # Legacy entries are translated first and a directly speaker-keyed
    # entry wins over a translated legacy one, deterministically.
    speaker_ips: dict[str, str] = dict(entry.options.get(CONF_SPEAKER_IPS, {}))
    if speaker_ips and pairs:
        cam_to_speaker = dict(pairs)
        migrated_ips: dict[str, str] = {}
        for key, ip in speaker_ips.items():
            if key in cam_to_speaker:
                migrated_ips.setdefault(cam_to_speaker[key], ip)
        for key, ip in speaker_ips.items():
            if key not in cam_to_speaker:
                migrated_ips[key] = ip
        if migrated_ips != speaker_ips:
            hass.config_entries.async_update_entry(
                entry,
                options={**entry.options, CONF_SPEAKER_IPS: migrated_ips},
            )
            LOGGER.info("Re-keyed speaker IP options by speaker_uid")

    # Persist the resolved speaker map only now, after the migration has
    # consumed the legacy camera-keyed shape. Persisting earlier would
    # destroy the pairing a crashed or interrupted first boot still needs.
    stored_map = entry.data.get("speaker_uid_map", {})
    new_map = dict(hub.speaker_uid_map)
    moved_to_unpaired = bool(hub.unpaired_from_map)
    if not hub.babies_complete and isinstance(stored_map, dict):
        # A baby whose /babies row could not be read is missing from the
        # resolved map but not from the account, so its saved pairing stays.
        # A speaker this setup placed, or is saving as unpaired, is not kept twice,
        # and a legacy camera key of a baby read this setup is not kept at all.
        placed = set(new_map.values())
        read_cameras = {baby.camera_uid for baby in hub.babies if baby.camera_uid}
        for key, uid in stored_map.items():
            if _clean_uid(key) is None or _clean_uid(uid) is None:
                continue
            if key in new_map or key in read_cameras or uid in placed:
                continue
            if uid in hub.unpaired_speakers:
                moved_to_unpaired = True
            else:
                new_map[key] = uid
    # An empty map is only written when this setup emptied it on purpose
    # (speakers moved to unpaired), never after a resolution collapse.
    if (new_map or moved_to_unpaired) and new_map != stored_map:
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, "speaker_uid_map": new_map},
        )
        LOGGER.debug("Persisted speaker UID map for %d speaker(s)", len(new_map))

    # Unpaired speakers are persisted for the same reason: a failed lookup
    # on a later boot falls back to this list instead of dropping them.
    # Skipped when setup returned before the lookup ran: writing its empty
    # result would erase the fallback. The lookup only ever adds to the
    # stored list, so writing after it is always safe.
    if hub.unpaired_resolved and hub.unpaired_speakers != entry.data.get(
        CONF_UNPAIRED_SPEAKERS, {}
    ):
        hass.config_entries.async_update_entry(
            entry,
            data={**entry.data, CONF_UNPAIRED_SPEAKERS: hub.unpaired_speakers},
        )


def _async_remove_stale_devices(
    hass: HomeAssistant, entry: NanitConfigEntry, hub: NanitHub
) -> None:
    """Remove HA devices for cameras/speakers no longer on the Nanit account."""
    # If the API returned no babies (transient outage, account propagation),
    # skip removal — otherwise we would wipe every device for the entry and
    # force the user to re-add them. Likewise when a row could not be read:
    # its devices are missing from the list but not from the account.
    if not hub.babies or not hub.babies_complete:
        return

    device_reg = dr.async_get(hass)
    known_camera_uids = {baby.camera_uid for baby in hub.babies if baby.camera_uid}

    # Build the set of valid device identifiers: raw camera UIDs, speaker
    # UIDs (live-resolved AND persisted, so a transient resolution failure
    # can't sweep a healthy speaker), and every legacy S&L identifier
    # ("{camera_uid}_sound_light") derivable from current cameras or known
    # pairings, so a not-yet-migrated S&L device is never treated as stale.
    valid_uids = set(known_camera_uids)
    for uid in known_camera_uids | set(hub.camera_speaker_pairs):
        valid_uids.add(f"{uid}_sound_light")
    valid_uids.update(hub.speaker_uid_map.values())
    valid_uids.update(hub.camera_speaker_pairs.values())
    stored_map = entry.data.get("speaker_uid_map", {})
    if isinstance(stored_map, dict):
        valid_uids.update(uid for uid in stored_map.values() if isinstance(uid, str))
    valid_uids.update(hub.unpaired_speakers)
    valid_uids.update(hub.manual_speakers)
    stored_unpaired = entry.data.get(CONF_UNPAIRED_SPEAKERS, {})
    if isinstance(stored_unpaired, dict):
        valid_uids.update(uid for uid in stored_unpaired if isinstance(uid, str))

    # A resolution collapse (babies present but nothing recognized) means
    # we cannot judge staleness at all this boot — don't remove anything.
    if not valid_uids:
        return

    for device in dr.async_entries_for_config_entry(device_reg, entry.entry_id):
        device_uids = {
            identifier[1] for identifier in device.identifiers if identifier[0] == DOMAIN
        }
        if device_uids and not device_uids & valid_uids:
            LOGGER.info(
                "Removing stale device %s (no longer on account)",
                device.name,
            )
            # Detach from this entry only; HA deletes the device when the
            # last config entry releases it, so a device shared with a
            # second Nanit account (hardware moved between accounts) is
            # never yanked out from under the other entry.
            device_reg.async_update_device(device.id, remove_config_entry_id=entry.entry_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: NanitConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow deleting devices for hardware the account no longer reports.

    Without this hook HA never shows the per-device Delete button, and a
    speaker that was unpaired from the Nanit account lives forever: the
    persisted speaker map deliberately re-adds speakers missing from a
    single /babies response (transient omissions are common), so removal
    needs an explicit user action. Deleting the device here also drops it
    from the persisted map so the next reload doesn't resurrect it.
    """
    device_uids = {
        identifier[1] for identifier in device_entry.identifiers if identifier[0] == DOMAIN
    }
    if not device_uids:
        return False

    data = getattr(entry, "runtime_data", None)
    live_uids: set[str] = data.hub.live_device_uids if data is not None else set()
    if device_uids & live_uids:
        # Hardware the account still reports would be recreated on the
        # next update anyway; disallow so the UI explains itself.
        return False

    stored_map = entry.data.get("speaker_uid_map", {})
    if isinstance(stored_map, dict):
        pruned = {k: v for k, v in stored_map.items() if v not in device_uids}
        if pruned != stored_map:
            hass.config_entries.async_update_entry(
                entry,
                data={**entry.data, "speaker_uid_map": pruned},
            )
            LOGGER.info(
                "Removed %s from the persisted speaker map (device deleted by user)",
                device_uids,
            )
    stored_unpaired = entry.data.get(CONF_UNPAIRED_SPEAKERS, {})
    if isinstance(stored_unpaired, dict):
        pruned_unpaired = {k: v for k, v in stored_unpaired.items() if k not in device_uids}
        if pruned_unpaired != stored_unpaired:
            hass.config_entries.async_update_entry(
                entry,
                data={**entry.data, CONF_UNPAIRED_SPEAKERS: pruned_unpaired},
            )
    manual = entry.options.get(CONF_MANUAL_SPEAKERS, {})
    speaker_ips = entry.options.get(CONF_SPEAKER_IPS, {})
    new_options: dict[str, Any] = {}
    if isinstance(manual, dict):
        pruned_manual = {k: v for k, v in manual.items() if k not in device_uids}
        if pruned_manual != manual:
            new_options[CONF_MANUAL_SPEAKERS] = pruned_manual
    # A deleted machine's IP goes too, so re-adding it starts clean and a
    # leftover address can't override discovery if the cloud reports it later.
    if isinstance(speaker_ips, dict):
        pruned_ips = {k: v for k, v in speaker_ips.items() if k not in device_uids}
        if pruned_ips != speaker_ips:
            new_options[CONF_SPEAKER_IPS] = pruned_ips
    if new_options:
        hass.config_entries.async_update_entry(entry, options={**entry.options, **new_options})
    return True


_DEPRECATED_ENTITIES: list[tuple[str, str]] = [
    ("switch", "night_light"),
    ("number", "volume"),
]


def _async_remove_deprecated_entities(hass: HomeAssistant, hub: NanitHub) -> None:
    """Remove entities that migrated to a different platform.

    When an entity moves from one platform to another (e.g. switch → light),
    the old entity becomes orphaned in the registry. This removes them so
    users don't see stale "unavailable" entities.
    """
    ent_reg = er.async_get(hass)
    camera_uids = {baby.camera_uid for baby in hub.babies if baby.camera_uid}

    for old_domain, key in _DEPRECATED_ENTITIES:
        for camera_uid in camera_uids:
            unique_id = f"{camera_uid}_{key}"
            entity_id = ent_reg.async_get_entity_id(old_domain, DOMAIN, unique_id)
            if entity_id is not None:
                LOGGER.info(
                    "Removing deprecated %s entity %s (migrated to new platform)",
                    old_domain,
                    entity_id,
                )
                ent_reg.async_remove(entity_id)


def _async_remove_control_entities(hass: HomeAssistant, entry: NanitConfigEntry) -> None:
    """Read-only mode: remove control entities left by an earlier full setup.

    Turning read-only mode on stops the control platforms from loading, but
    their entities stay in the registry as "unavailable" (and could still be
    targeted by old automations or scripts). Removing them keeps the entry
    observe-only. Turning read-only mode off creates them again.
    """
    ent_reg = er.async_get(hass)
    allowed = {platform.value for platform in READ_ONLY_PLATFORMS}
    for reg_entry in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if reg_entry.domain not in allowed:
            LOGGER.info("Read-only mode: removing control entity %s", reg_entry.entity_id)
            ent_reg.async_remove(reg_entry.entity_id)


# Entities that exist only in read-only mode, as (domain, key); unique ID f"{camera_uid}_{key}".
_READ_ONLY_ENTITIES: list[tuple[str, str]] = [
    ("binary_sensor", "camera_power"),
]


def _async_remove_read_only_entities(
    hass: HomeAssistant, entry: NanitConfigEntry, hub: NanitHub
) -> None:
    """Remove the read-only stand-in entities once read-only mode is off.

    With the mode off the power switch is back, and the camera power sensor
    would otherwise stay in the registry as "unavailable". Matches the exact
    unique ID per camera, like ``_async_remove_deprecated_entities``.
    """
    ent_reg = er.async_get(hass)
    camera_uids = {baby.camera_uid for baby in hub.babies if baby.camera_uid}

    for domain, key in _READ_ONLY_ENTITIES:
        for camera_uid in camera_uids:
            entity_id = ent_reg.async_get_entity_id(domain, DOMAIN, f"{camera_uid}_{key}")
            if entity_id is None:
                continue
            reg_entry = ent_reg.async_get(entity_id)
            if reg_entry is not None and reg_entry.config_entry_id == entry.entry_id:
                LOGGER.info("Read-only mode off: removing %s", entity_id)
                ent_reg.async_remove(entity_id)


# Care log entities have the unique ID f"{entry_id}_{baby_code}_{key}".
# By domain: a sensor only with a sensor's key, the calendar only with its own.
_CARE_LOG_ENTITY_KEYS: dict[str, frozenset[str]] = {
    "sensor": frozenset(
        {
            "last_diaper_change",
            "last_feeding",
            "last_pumping",
            "diaper_changes_today",
            "feedings_today",
            "bottle_volume_today",
            "nursing_time_today",
            "pumped_volume_today",
            "last_sleep_start",
            "last_sleep_end",
            "last_sleep_length",
            "sleep_today",
            "sleep_sessions_today",
        }
    ),
    "calendar": frozenset({"care_log_calendar"}),
}


def _async_remove_stale_care_log_entities(
    hass: HomeAssistant, entry: NanitConfigEntry, hub: NanitHub
) -> None:
    """Remove care log entities of babies the account no longer lists.

    Only after a complete, non-empty list. A domain is cleaned only when
    every listed baby has all its entities there: one still to be created
    could otherwise take an entity ID this frees, and show another baby
    under the old name. Logs a count, not entity IDs: those hold baby names.
    """
    if not hub.babies or not hub.babies_complete:
        return
    known = {baby_code(baby.uid) for baby in hub.babies if baby.uid}
    if not known:
        return

    # One snapshot of this entry's own entities answers both questions.
    ent_reg = er.async_get(hass)
    rows = [
        row
        for row in er.async_entries_for_config_entry(ent_reg, entry.entry_id)
        if row.platform == DOMAIN
    ]
    present = {(row.domain, row.unique_id) for row in rows}
    prefix = f"{entry.entry_id}_"
    ready = {
        domain
        for domain, keys in _CARE_LOG_ENTITY_KEYS.items()
        if all((domain, f"{prefix}{code}_{key}") in present for code in known for key in keys)
    }

    pattern = re.compile(rf"{re.escape(prefix)}([0-9a-f]{{{BABY_CODE_LENGTH}}})_(.+)")
    removed = 0
    for row in rows:
        if row.domain not in ready:
            continue
        match = pattern.fullmatch(row.unique_id)
        if match is None or match[1] in known or match[2] not in _CARE_LOG_ENTITY_KEYS[row.domain]:
            continue
        ent_reg.async_remove(row.entity_id)
        removed += 1
    if removed:
        LOGGER.info("Removed %d stale care log entities", removed)


def _make_options_update_listener(
    previous_options: dict[str, Any],
) -> Callable[[HomeAssistant, NanitConfigEntry], Coroutine[Any, Any, None]]:
    """Create an update listener that only reloads when options actually change.

    HA fires update_listener for any entry mutation (data or options). Token
    refresh persists new tokens via async_update_entry(data=...) — this must
    not cause a reload. By comparing against a snapshot of the previous options,
    we ensure only genuine options changes (e.g. speaker IP updates) reload.
    """

    async def _listener(hass: HomeAssistant, entry: NanitConfigEntry) -> None:
        nonlocal previous_options
        current_options = dict(entry.options)
        if current_options != previous_options:
            previous_options = current_options
            await hass.config_entries.async_reload(entry.entry_id)

    return _listener
