"""Hub for the Nanit integration — owns NanitClient lifecycle.

One hub per config entry (one Nanit account). The hub discovers all
devices on the account (cameras and Sound & Light Machines) and creates
coordinators for each. A baby can have a camera, a speaker, or both —
setup handles every combination, including speaker-only accounts.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Callable, Coroutine, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_ACCESS_TOKEN
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect, async_dispatcher_send
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from aionanit.exceptions import (
    NanitAuthError,
    NanitCameraUnavailable,
    NanitConnectionError,
    NanitError,
)
from aionanit.models import BabiesFetch, Baby

from .aionanit_sl.sound_light import NanitSoundLight
from .baby_code import baby_code
from .const import (
    CONF_MANUAL_SPEAKERS,
    CONF_REFRESH_TOKEN,
    CONF_SPEAKER_IPS,
    CONF_UNPAIRED_SPEAKERS,
    DOMAIN,
)
from .coordinator import (
    NanitCareLogCoordinator,
    NanitCloudCoordinator,
    NanitNetworkCoordinator,
    NanitPushCoordinator,
    NanitSoundLightCoordinator,
)
from .sanitize import display_name, markdown_text, speaker_display_name
from .sl_discovery import make_local_host_resolver

if TYPE_CHECKING:
    from aionanit import NanitCamera, NanitClient

    from . import NanitConfigEntry

_LOGGER = logging.getLogger(__name__)

# Maximum seconds to wait for a single camera to connect and initialise
# during hub setup.  Prevents an unreachable camera (e.g. a travel camera
# that is powered off) from blocking the entire integration indefinitely.
_CAMERA_SETUP_TIMEOUT: float = 60.0

# Shorter wait for a camera Nanit's device list reports offline. Setup
# waits for every device, so a long timeout on a camera that is almost
# certainly unreachable only holds up the rest of the account (#170). It
# still gets a chance, in case the cloud status is stale.
_OFFLINE_CAMERA_SETUP_TIMEOUT: float = 10.0

# How often the hub checks Nanit's device list for a camera that failed
# setup coming back online, and for devices added to the account.
_FAILED_CAMERA_CHECK_INTERVAL = timedelta(minutes=5)

# The check skips its own fetch while a camera's network poll (every 5
# minutes) has handed the hub the device list this recently.
_RECENT_DEVICE_LIST = _FAILED_CAMERA_CHECK_INTERVAL.total_seconds() + 60

# A Sound & Light Machine paired to no baby is in no /babies row, so the
# device check also asks GET /speakers, at a slower pace: every account
# pays for it, few have such a machine, and a reload finds one at once.
_UNPAIRED_SPEAKER_CHECK_INTERVAL = timedelta(minutes=60)
_UNPAIRED_SPEAKER_CHECK_EVERY = int(
    _UNPAIRED_SPEAKER_CHECK_INTERVAL / _FAILED_CAMERA_CHECK_INTERVAL
)

# Same idea for a Sound & Light Machine. Its async_start returns once the
# transports are launched (connects continue in the background), so this
# is a safety net rather than an expected wait.
_SPEAKER_SETUP_TIMEOUT: float = 60.0
# Pairing status of a speaker no baby is paired with (the app's
# AVAILABLE_FOR_COUPLING).
_UNPAIRED_STATUS = "available"

# Device uids are used as registry identifiers, storage keys, and URL
# components, so values from the API (or persisted from it) must look like
# uids before they're trusted. Real ones are short alphanumerics.
_UID_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _clean_uid(value: Any) -> str | None:
    """Return the value when it looks like a device uid, else None."""
    if isinstance(value, str) and _UID_RE.fullmatch(value):
        return value
    return None


@dataclass
class StreamStillInfo:
    """When the camera entity last took a still from the live stream (diagnostics)."""

    last_taken: datetime | None = None


@dataclass
class CameraData:
    """Runtime data for a single camera within the account."""

    camera: NanitCamera
    baby: Baby
    push_coordinator: NanitPushCoordinator
    cloud_coordinator: NanitCloudCoordinator | None
    network_coordinator: NanitNetworkCoordinator | None = None
    care_log_coordinator: NanitCareLogCoordinator | None = None
    stream_still: StreamStillInfo = field(default_factory=StreamStillInfo)


@dataclass
class SpeakerData:
    """Runtime data for a single Sound & Light Machine within the account."""

    sound_light: NanitSoundLight
    baby: Baby
    speaker_uid: str
    coordinator: NanitSoundLightCoordinator


@dataclass
class NanitDevices:
    """Devices a platform adds entities for: all of them at setup, or the new ones."""

    cameras: list[CameraData] = field(default_factory=list)
    speakers: list[SpeakerData] = field(default_factory=list)
    care_logs: list[NanitCareLogCoordinator] = field(default_factory=list)

    def __bool__(self) -> bool:
        """Return True when there is anything to add."""
        return bool(self.cameras or self.speakers or self.care_logs)


def new_devices_signal(entry_id: str) -> str:
    """Return the dispatcher signal the hub sends with devices added after setup."""
    return f"{DOMAIN}_new_devices_{entry_id}"


@callback
def async_add_device_entities(
    hass: HomeAssistant,
    entry: NanitConfigEntry,
    async_add_entities: AddEntitiesCallback,
    build: Callable[[NanitDevices], Iterable[Entity]],
) -> None:
    """Add a platform's entities for every device now, and for each one added later."""
    data = entry.runtime_data
    async_add_entities(
        list(
            build(
                NanitDevices(
                    cameras=list(data.cameras.values()),
                    speakers=list(data.speakers.values()),
                    care_logs=list(data.hub.care_log_coordinators.values()),
                )
            )
        )
    )

    @callback
    def _add_new(devices: NanitDevices) -> None:
        # A platform that started unloading must not take entities it can't remove.
        if entry.state is not ConfigEntryState.LOADED:
            return
        if entities := list(build(devices)):
            async_add_entities(entities)

    entry.async_on_unload(
        async_dispatcher_connect(hass, new_devices_signal(entry.entry_id), _add_new)
    )


@callback
def async_register_camera_device(
    hass: HomeAssistant, entry: NanitConfigEntry, camera_data: CameraData
) -> None:
    """Register a camera's device before any platform adds entities.

    A Sound & Light links to its camera by registry id (via_device_id), which
    HA rejects unless the camera device already exists. The platforms add
    entities concurrently, so without this a speaker could be added before
    its camera. The fields match the camera entities' own DeviceInfo. The
    versions the camera reported while it started are added here, as the
    device did not exist yet on a first setup.
    """
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, camera_data.camera.uid)},
        name=display_name(camera_data.baby.name, camera_data.baby.uid),
        manufacturer="Nanit",
    )
    camera_data.push_coordinator.async_update_device_versions()


class NanitHub:
    """Manages the NanitClient, token persistence, and all device instances.

    One hub per config entry (one Nanit account). Discovers all
    babies on the account and creates coordinators for each camera
    and each Sound & Light Machine.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        session: aiohttp.ClientSession,
        entry: NanitConfigEntry,
    ) -> None:
        """Initialize the hub with an existing session and config entry."""
        from aionanit.client import NanitClient

        self._hass = hass
        self._entry = entry
        self._client = NanitClient(session)
        self._camera_data: dict[str, CameraData] = {}
        self._speaker_data: dict[str, SpeakerData] = {}
        self._babies: list[Baby] = []
        self._babies_complete = True
        self._failed_camera_uids: set[str] = set()
        self._speaker_uid_map: dict[str, str] = {}
        self._camera_speaker_pairs: dict[str, str] = {}
        self._live_speaker_uids: set[str] = set()
        self._unpaired_speakers: dict[str, str] = {}
        self._live_unpaired_uids: set[str] = set()
        self._unpaired_from_map: set[str] = set()
        self._unpaired_resolved = False
        self._unpaired_lookup_failed = False
        self._manual_speakers: dict[str, str] = {}
        self._sound_lights: dict[str, NanitSoundLight] = {}
        self._care_log_coordinators: dict[str, NanitCareLogCoordinator] = {}
        self._unsubscribe_tokens: Callable[[], None] | None = None
        self._unsubscribe_device_check: Callable[[], None] | None = None
        # Devices are added after setup only once the platforms are set up.
        self._watching = False
        self._closed = False
        self._reload_pending = False
        self._add_task: asyncio.Task[None] | None = None
        self._device_list_seen_at: float | None = None
        # Every camera and speaker uid (speakers upper-cased) setup or a later
        # check tried, so a device is tried once per run, failed or not.
        self._known_camera_uids: set[str] = set()
        self._known_speaker_uids: set[str] = set()
        # Cameras that failed when added after setup. They are retried in
        # place, once per run, instead of reloading the entry.
        self._add_failed_camera_uids: set[str] = set()
        self._add_retried_camera_uids: set[str] = set()
        # Device checks since GET /speakers was last asked for unpaired machines.
        self._checks_since_speakers = 0

    @property
    def client(self) -> NanitClient:
        """Return the underlying NanitClient."""
        return self._client

    @property
    def camera_data(self) -> dict[str, CameraData]:
        """Return per-camera runtime data, keyed by camera_uid."""
        return self._camera_data

    @property
    def speaker_data(self) -> dict[str, SpeakerData]:
        """Return per-speaker runtime data, keyed by speaker_uid."""
        return self._speaker_data

    @property
    def care_log_coordinators(self) -> dict[str, NanitCareLogCoordinator]:
        """Return the Care Log reader of each baby, keyed by baby uid.

        One per baby record with a uid, whether or not its camera connected.
        A reader whose first fetch failed is here too (``data`` is None
        until a fetch succeeds), so a missing key means the baby is not on
        the account, or setup has not reached the Care Logs yet. Like any
        coordinator, a reader polls on its schedule only while something
        listens to it: the baby's care sensors or its care log calendar.
        """
        return self._care_log_coordinators

    @property
    def babies(self) -> list[Baby]:
        """Return all discovered babies (including ones that failed to connect)."""
        return self._babies

    @property
    def babies_complete(self) -> bool:
        """Return False when setup skipped an unreadable /babies row.

        The babies then are not the whole account, so a device missing from
        them may still be on it.
        """
        return self._babies_complete

    @property
    def failed_camera_uids(self) -> set[str]:
        """Return UIDs of cameras that failed to connect during setup."""
        return self._failed_camera_uids

    @property
    def speaker_uid_map(self) -> dict[str, str]:
        """Return the resolved baby_uid → speaker_uid map."""
        return self._speaker_uid_map

    @property
    def camera_speaker_pairs(self) -> dict[str, str]:
        """Return every known camera_uid → speaker_uid pairing.

        Sourced from live babies that carry both devices AND from the
        legacy camera-keyed persisted map, so the identity migration can
        still translate a pairing whose camera has since left the account.
        """
        return self._camera_speaker_pairs

    @property
    def unpaired_speakers(self) -> dict[str, str]:
        """Return speakers no baby is paired with, speaker_uid → name."""
        return self._unpaired_speakers

    @property
    def manual_speakers(self) -> dict[str, str]:
        """Return speakers the user added by hand, speaker_uid → name."""
        return self._manual_speakers

    @property
    def unpaired_resolved(self) -> bool:
        """Return whether this setup ran the unpaired-machine lookup."""
        return self._unpaired_resolved

    @property
    def unpaired_from_map(self) -> set[str]:
        """Return speakers this setup moved out of the speaker map as unpaired."""
        return self._unpaired_from_map

    @property
    def live_device_uids(self) -> set[str]:
        """Return uids of devices the account currently reports.

        Camera uids plus speaker uids taken from the live /babies rows
        and the live pairing view only (not the persisted fallbacks), for
        deciding whether a registry device may be deleted by the user.
        """
        live = {baby.camera_uid for baby in self._babies if baby.camera_uid}
        live |= self._live_speaker_uids
        live |= self._live_unpaired_uids
        return live

    async def async_setup(self) -> None:
        """Restore tokens, discover devices, create coordinators for each.

        Sets up whatever devices exist on the account: camera only,
        Sound & Light only, or both per baby.

        Raises:
            NanitAuthError: If tokens are invalid (triggers reauth).
            NanitConnectionError: If no device on the account could be set up.

        """
        # Restore tokens from persisted config entry data
        access_token = self._entry.data[CONF_ACCESS_TOKEN]
        refresh_token = self._entry.data[CONF_REFRESH_TOKEN]
        self._client.restore_tokens(access_token, refresh_token)

        # Register callback to persist refreshed tokens
        tm = self._client.token_manager
        if tm is not None:
            self._unsubscribe_tokens = tm.on_tokens_refreshed(self._on_tokens_refreshed)

        # Fetch babies (also validates tokens)
        fetch = await self._async_get_babies_fetch()
        babies = list(fetch.babies)

        self._babies = list(babies)
        self._babies_complete = fetch.dropped == 0
        if not self._babies_complete:
            _LOGGER.warning(
                "Part of Nanit's list of babies could not be read (unreadable entries: %d), "
                "so this setup will not remove devices that are no longer on the account",
                fetch.dropped,
            )

        manual_raw = self._entry.options.get(CONF_MANUAL_SPEAKERS, {})
        self._manual_speakers = (
            {
                uid: name
                for uid, name in manual_raw.items()
                if _clean_uid(uid) and isinstance(name, str)
            }
            if isinstance(manual_raw, dict)
            else {}
        )

        speaker_uid_map = await self._async_resolve_speaker_uids(babies)
        self._speaker_uid_map = speaker_uid_map
        self._unpaired_speakers = await self._async_resolve_unpaired_speakers(
            babies, speaker_uid_map
        )
        self._known_camera_uids = {baby.camera_uid for baby in babies if baby.camera_uid}
        self._known_speaker_uids = {
            uid.upper()
            for uid in [
                *speaker_uid_map.values(),
                *self._unpaired_speakers,
                *self._manual_speakers,
                *self._live_speaker_uids,
            ]
        }

        if not babies and not self._unpaired_speakers and not self._manual_speakers:
            if self._unpaired_lookup_failed:
                # Nothing stored to fall back on: retry instead of loading empty.
                raise NanitConnectionError("Could not look up Sound & Light Machines")
            _LOGGER.warning("No babies or Sound & Light Machines found on Nanit account")
            return
        # NOTE: the resolved map is persisted by the identity migration in
        # __init__.py, not here — persisting it early would overwrite the
        # legacy camera-keyed map before the migration has used it.

        # Per-device IP configuration from options. Only Sound & Light
        # Machines have a usable local socket: the camera's rejects the
        # integration's token on current firmware (#176), so cameras always
        # use the relay.
        speaker_ips: dict[str, str] = self._entry.options.get(CONF_SPEAKER_IPS, {})

        # Create coordinators for every device on the account
        tasks: list[Coroutine[Any, Any, None]] = []
        owners: list[tuple[str, Baby]] = []
        for baby in babies:
            if baby.camera_uid:
                offline = baby.camera_connected is False
                tasks.append(
                    asyncio.wait_for(
                        self._setup_camera(baby),
                        timeout=_OFFLINE_CAMERA_SETUP_TIMEOUT if offline else _CAMERA_SETUP_TIMEOUT,
                    )
                )
                owners.append(("camera", baby))
            speaker_uid = speaker_uid_map.get(baby.uid)
            if speaker_uid:
                # Manual speaker IP, keyed by speaker_uid (legacy entries were
                # keyed by camera_uid; the setup-time migration re-keys them,
                # this fallback covers the first boot after upgrade).
                speaker_ip = speaker_ips.get(speaker_uid)
                if speaker_ip is None and baby.camera_uid:
                    speaker_ip = speaker_ips.get(baby.camera_uid)
                tasks.append(
                    asyncio.wait_for(
                        self._setup_speaker(baby, speaker_uid, speaker_ip),
                        timeout=_SPEAKER_SETUP_TIMEOUT,
                    )
                )
                owners.append(("speaker", baby))

        # A machine no baby is paired with has no /babies row to hang off.
        # Its placeholder baby has no uid, which the S&L device name and
        # the setup-failure log fall back on below.
        for speaker_uid, name in self._unpaired_speakers.items():
            placeholder = Baby(uid="", name=name, camera_uid="", speaker_uid=speaker_uid)
            tasks.append(
                asyncio.wait_for(
                    self._setup_speaker(placeholder, speaker_uid, speaker_ips.get(speaker_uid)),
                    timeout=_SPEAKER_SETUP_TIMEOUT,
                )
            )
            owners.append(("speaker", placeholder))

        # Machines added by hand, for accounts where the cloud reports none
        # (e.g. set up only in the Nanit Sound + Light app). Skipped when
        # the cloud already reports the uid, so nothing is set up twice.
        # Compared case-insensitively: a uid typed by hand may differ in case.
        handled = {uid.upper() for uid in [*speaker_uid_map.values(), *self._unpaired_speakers]}
        for speaker_uid, name in self._manual_speakers.items():
            if speaker_uid.upper() in handled:
                continue
            placeholder = Baby(uid="", name=name, camera_uid="", speaker_uid=speaker_uid)
            tasks.append(
                asyncio.wait_for(
                    self._setup_speaker(placeholder, speaker_uid, speaker_ips.get(speaker_uid)),
                    timeout=_SPEAKER_SETUP_TIMEOUT,
                )
            )
            owners.append(("speaker", placeholder))

        if not tasks:
            # Babies exist but nothing could even be attempted (no cameras
            # and speaker resolution came up empty). Raise so HA retries —
            # returning here would leave a loaded entry with zero devices
            # and no recovery path short of a manual reload.
            raise NanitConnectionError(
                "No cameras or Sound & Light Machines found on Nanit account"
            )

        results = await asyncio.gather(*tasks, return_exceptions=True)

        failed_cameras: list[str] = []
        failed_speakers: list[str] = []
        for (kind, baby), result in zip(owners, results, strict=True):
            if isinstance(result, NanitAuthError):
                raise result
            if kind == "camera":
                if isinstance(result, NanitConnectionError | NanitCameraUnavailable | TimeoutError):
                    failed_cameras.append(self._async_camera_failed(baby, result))
                elif isinstance(result, BaseException):
                    raise result
            elif isinstance(result, Exception):
                # Speaker failures are non-fatal on their own: a camera on
                # the same account should not be blocked by it.
                # _setup_speaker already stopped the speaker, so a reload is
                # what tries it again.
                name = (
                    display_name(baby.name, baby.uid)
                    if baby.uid
                    else speaker_display_name(baby.name, baby.speaker_uid or "")
                )
                _LOGGER.warning(
                    "Sound & Light Machine for %s failed to start; "
                    "sound/light entities disabled until the integration is reloaded: %s",
                    name,
                    type(result).__name__,
                )
                failed_speakers.append(name)
            elif isinstance(result, BaseException):
                raise result

        if not self._camera_data and not self._speaker_data:
            raise NanitConnectionError(
                f"No devices could be set up: {', '.join(failed_cameras + failed_speakers)}"
            )

        # Care Logs start once the devices are up, together, so their fetches
        # never count against a camera's setup timeout. They come after the
        # check above, so they never decide whether the entry is set up.
        await self._async_setup_care_logs()

        # via_device must point at a camera device that actually registered
        # this run. The speaker tasks ran concurrently with the camera
        # tasks, so the link is settled only now.
        for speaker_data in self._speaker_data.values():
            coordinator = speaker_data.coordinator
            if coordinator.via_camera_uid and coordinator.via_camera_uid not in self._camera_data:
                coordinator.via_camera_uid = None

        if failed_cameras:
            _LOGGER.warning(
                "Some cameras failed to connect: %s. They are retried the first time Nanit "
                "reports them online, and on any reload.",
                ", ".join(failed_cameras),
            )
            # Poll Nanit's device list for a failed camera coming back, unless
            # every failed camera has already had its one reload this run.
            if self._pending_camera_retries():
                self._async_start_device_check()

    @callback
    def _async_camera_failed(self, baby: Baby, err: BaseException) -> str:
        """Record a camera that failed to set up, for the recovery check; return its name."""
        cloud_connected = baby.camera_connected
        cloud_status = (
            "cloud reports connected=True (transient failure?)"
            if cloud_connected is True
            else "cloud reports connected=False (camera offline)"
            if cloud_connected is False
            else "cloud connected status unknown"
        )
        _LOGGER.warning(
            "Camera %s (%s) failed to connect: %s — %s",
            baby.name,
            baby.camera_uid,
            err,
            cloud_status,
        )
        name = display_name(baby.name, baby.uid)
        self._failed_camera_uids.add(baby.camera_uid)
        ir.async_create_issue(
            self._hass,
            DOMAIN,
            f"camera_connection_failed_{baby.camera_uid}",
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="camera_connection_failed",
            translation_placeholders={
                "camera_name": markdown_text(name),
                "error": str(err),
            },
        )
        return name

    @callback
    def _async_start_device_check(self) -> None:
        if self._unsubscribe_device_check is not None or self._closed:
            return
        self._unsubscribe_device_check = async_track_time_interval(
            self._hass,
            self._async_check_devices,
            _FAILED_CAMERA_CHECK_INTERVAL,
        )
        # Also on unload, in case setup fails after the hub is up.
        self._entry.async_on_unload(self._cancel_device_check)

    @callback
    def async_watch_devices(self) -> None:
        """Start adding devices that join the account, once the platforms are set up.

        New devices are found in the device list each camera's network poll
        fetches anyway. The hub's own check fetches it only when no such poll
        has run lately, such as on an account without a working camera, and
        not at all with polling turned off for the entry. Machines paired to
        no baby are looked up every hour, starting an hour after setup, which
        has just looked them up.
        """
        self._watching = True
        self._checks_since_speakers = 0
        if not self._entry.pref_disable_polling:
            self._async_start_device_check()

    @callback
    def _cancel_device_check(self) -> None:
        if self._unsubscribe_device_check is not None:
            self._unsubscribe_device_check()
            self._unsubscribe_device_check = None

    def _reload_attempted_uids(self) -> set[str]:
        # Tracked in hass.data so the marker survives the reload itself.
        attempted: set[str] = self._hass.data.setdefault(DOMAIN, {}).setdefault(
            f"auto_reload_attempted_{self._entry.entry_id}", set()
        )
        return attempted

    def _pending_camera_retries(self) -> set[str]:
        """Return failed cameras that still get a retry this run.

        A camera that failed at setup gets one entry reload, one that failed
        when added after setup one retry in place.
        """
        at_setup = self._failed_camera_uids - self._add_failed_camera_uids
        return (at_setup - self._reload_attempted_uids()) | (
            self._add_failed_camera_uids - self._add_retried_camera_uids
        )

    async def _async_check_devices(self, _now: datetime) -> None:
        """Fetch the device list for a failed camera that is back, or a new device.

        Skipped while a camera's network poll hands the hub the list. Every
        hour it also looks up machines paired to no baby.
        """
        watch = self._watching and not self._entry.pref_disable_polling
        if watch:
            self._checks_since_speakers += 1
            if self._checks_since_speakers >= _UNPAIRED_SPEAKER_CHECK_EVERY:
                await self._async_check_unpaired_speakers()
                if self._unsubscribe_device_check is None:
                    return  # the hub closed during the lookup
        seen_at = self._device_list_seen_at
        if seen_at is not None and time.monotonic() - seen_at < _RECENT_DEVICE_LIST:
            return
        if not watch and not self._pending_camera_retries():
            return
        try:
            babies = await self.async_get_babies_tolerant()
        except NanitAuthError as err:
            if self._unsubscribe_device_check is None:
                return  # the hub closed during the fetch
            # Nothing else on an entry without a working camera polls the
            # cloud, so this is where an expired login has to surface.
            _LOGGER.warning("Nanit login expired while checking the device list: %s", err)
            self._cancel_device_check()
            self._entry.async_start_reauth(self._hass)
            return
        except NanitError as err:
            _LOGGER.debug("Could not check the device list: %s", err)
            return
        if self._unsubscribe_device_check is None:
            return  # the hub closed during the fetch
        self._async_handle_device_list(babies)

    @callback
    def async_device_list_seen(self, babies: list[Baby]) -> None:
        """Take the device list a camera's network poll fetched."""
        # Also during setup: the list was fetched either way.
        self._device_list_seen_at = time.monotonic()
        if not self._watching or self._closed:
            return
        self._async_handle_device_list(babies)

    @callback
    def _async_handle_device_list(self, babies: list[Baby]) -> None:
        self._async_release_recovered_new_cameras(babies)
        if self._async_reload_recovered_cameras(babies):
            # The reload sets up every device, the new ones included.
            self._reload_pending = True
        if (
            not self._watching
            or self._closed
            or self._reload_pending
            or self._add_task is not None
            or not any(self._new_devices_of(baby) != (None, None, False) for baby in babies)
        ):
            return
        # Not eagerly: a run that never suspends would clear _add_task before
        # it is set here, and the guard above would then hold for good.
        self._add_task = self._entry.async_create_background_task(
            self._hass,
            self._async_add_new_devices(babies),
            "nanit add new devices",
            eager_start=False,
        )

    async def _async_check_unpaired_speakers(self) -> None:
        """Look up machines paired to no baby, and add one this run hasn't tried.

        A failed lookup is logged at debug and tried again at the next hourly
        check. One that lands while devices are being added waits for the
        next device check.
        """
        if self._closed or self._reload_pending or self._add_task is not None:
            return
        self._checks_since_speakers = 0
        found = await self._async_lookup_account_speakers()
        if found is None or self._unsubscribe_device_check is None:
            return
        new = self._async_merge_unpaired_speakers(found)
        if not new or self._closed or self._reload_pending:
            return
        if self._add_task is not None:
            self._checks_since_speakers = _UNPAIRED_SPEAKER_CHECK_EVERY - 1
            return
        self._add_task = self._entry.async_create_background_task(
            self._hass,
            self._async_add_new_devices([], new),
            "nanit add new devices",
            eager_start=False,
        )

    @callback
    def _async_merge_unpaired_speakers(self, found: dict[str, str]) -> dict[str, str]:
        """Save the unpaired machines GET /speakers reports, as setup does; return the new ones.

        Merged into the saved list, never replacing it, minus any machine a
        baby is paired with. A machine this run already set up, paired or
        not, is not new: one that was unpaired and is paired now stays the
        device it is until the next reload sorts it under its baby.
        """
        self._live_unpaired_uids = set(found)
        paired = {uid.upper() for uid in self._speaker_uid_map.values()}
        merged = {**self._stored_unpaired_speakers(), **found}
        self._unpaired_speakers = {
            uid: name for uid, name in merged.items() if uid.upper() not in paired
        }
        if self._unpaired_speakers != self._entry.data.get(CONF_UNPAIRED_SPEAKERS, {}):
            self._hass.config_entries.async_update_entry(
                self._entry,
                data={**self._entry.data, CONF_UNPAIRED_SPEAKERS: self._unpaired_speakers},
            )
        return {
            uid: name
            for uid, name in self._unpaired_speakers.items()
            if uid in found and uid.upper() not in self._known_speaker_uids
        }

    def _stored_unpaired_speakers(self) -> dict[str, str]:
        """Return the unpaired machines saved in entry.data, speaker_uid → name."""
        stored_raw = self._entry.data.get(CONF_UNPAIRED_SPEAKERS, {})
        if not isinstance(stored_raw, dict):
            return {}
        return {
            uid: name
            for uid, name in stored_raw.items()
            if _clean_uid(uid) and isinstance(name, str)
        }

    @callback
    def _async_release_recovered_new_cameras(self, babies: list[Baby]) -> None:
        """Let the add path retry, once per run, a camera that failed in it and is back.

        It stays out of the entry reload, which would reconnect every other device.
        """
        if not self._watching or self._closed:
            return
        for baby in babies:
            uid = baby.camera_uid
            if (
                uid in self._add_failed_camera_uids
                and uid not in self._add_retried_camera_uids
                and baby.camera_connected is True
            ):
                _LOGGER.info("New camera %s is now connected per Nanit cloud, trying it again", uid)
                self._add_retried_camera_uids.add(uid)
                self._add_failed_camera_uids.discard(uid)
                self._failed_camera_uids.discard(uid)
                self._known_camera_uids.discard(uid)

    def _new_devices_of(self, baby: Baby) -> tuple[str | None, str | None, bool]:
        """Return a baby's camera and speaker this run hasn't tried, and if its Care Logs are new."""
        if _clean_uid(baby.uid) is None:
            # Its uid keys a care log reader and the pairing saved in entry.data.
            return None, None, False
        camera_uid = _clean_uid(baby.camera_uid) if baby.camera_uid else None
        if camera_uid in self._known_camera_uids:
            camera_uid = None
        speaker_uid = _clean_uid(baby.speaker_uid)
        if speaker_uid and speaker_uid.upper() in self._known_speaker_uids:
            speaker_uid = None
        care_log = baby.uid not in self._care_log_coordinators
        return camera_uid, speaker_uid, care_log

    async def _async_add_new_devices(
        self, babies: list[Baby], unpaired: dict[str, str] | None = None
    ) -> None:
        """Set up the devices that joined the account, then hand them to the platforms."""
        added = NanitDevices()
        try:
            for baby in babies:
                camera_uid, speaker_uid, care_log = self._new_devices_of(baby)
                if camera_uid is None and speaker_uid is None and not care_log:
                    continue
                self._babies = [b for b in self._babies if b.uid != baby.uid] + [baby]
                try:
                    await self._async_add_baby_devices(
                        baby, camera_uid, speaker_uid, care_log, added
                    )
                except NanitAuthError:
                    raise
                except Exception:
                    # Its uids are marked tried, so the next poll doesn't
                    # repeat it; the other babies' devices still go ahead.
                    _LOGGER.exception(
                        "Could not add the new devices of baby %s", baby_code(baby.uid)
                    )
            # A machine paired to no baby hangs off a placeholder baby without
            # a uid, as at setup.
            for speaker_uid, name in (unpaired or {}).items():
                placeholder = Baby(uid="", name=name, camera_uid="", speaker_uid=speaker_uid)
                await self._async_add_speaker(placeholder, speaker_uid, added)
        except NanitAuthError as err:
            _LOGGER.warning("Nanit login expired while adding new devices: %s", err)
            self._entry.async_start_reauth(self._hass)
        finally:
            self._add_task = None
        if added and not self._closed:
            async_dispatcher_send(self._hass, new_devices_signal(self._entry.entry_id), added)

    async def _async_add_baby_devices(
        self,
        baby: Baby,
        camera_uid: str | None,
        speaker_uid: str | None,
        care_log: bool,
        added: NanitDevices,
    ) -> None:
        """Set up one baby's new devices the way setup does."""
        if camera_uid is not None:
            self._known_camera_uids.add(camera_uid)
            _LOGGER.info("New camera %s found on the Nanit account, adding it", camera_uid)
            offline = baby.camera_connected is False
            try:
                await asyncio.wait_for(
                    self._setup_camera(baby),
                    timeout=_OFFLINE_CAMERA_SETUP_TIMEOUT if offline else _CAMERA_SETUP_TIMEOUT,
                )
            except (NanitConnectionError, NanitCameraUnavailable, TimeoutError) as err:
                # Retried in place once Nanit reports it online, not with a
                # reload like a camera that failed at setup.
                self._async_camera_failed(baby, err)
                self._add_failed_camera_uids.add(camera_uid)
            except NanitAuthError:
                raise
            except Exception as err:
                if camera_uid not in self._add_retried_camera_uids:
                    raise
                # The retry took it out of the failed cameras: report it
                # failed again, so it isn't left half set up.
                _LOGGER.debug("Retry of camera %s failed", camera_uid, exc_info=True)
                self._async_camera_failed(baby, err)
                self._add_failed_camera_uids.add(camera_uid)
            else:
                async_register_camera_device(self._hass, self._entry, self._camera_data[camera_uid])
                added.cameras.append(self._camera_data[camera_uid])

        if care_log:
            coordinator = NanitCareLogCoordinator(self._hass, self._entry, self, baby)
            self._care_log_coordinators[baby.uid] = coordinator
            # A failed fetch is logged by the coordinator, and an expired
            # login starts reauth there; the reader is kept, as at setup.
            await coordinator.async_refresh()
            added.care_logs.append(coordinator)
        if camera_uid in self._camera_data:
            self._camera_data[camera_uid].care_log_coordinator = self._care_log_coordinators.get(
                baby.uid
            )

        if speaker_uid is not None:
            self._live_speaker_uids.add(speaker_uid)
            self._async_save_speaker_pairing(baby.uid, speaker_uid)
            await self._async_add_speaker(baby, speaker_uid, added)

    async def _async_add_speaker(self, baby: Baby, speaker_uid: str, added: NanitDevices) -> None:
        """Set up a new Sound & Light Machine the way setup does, once per run."""
        if speaker_uid.upper() in self._known_speaker_uids:
            return
        self._known_speaker_uids.add(speaker_uid.upper())
        _LOGGER.info("New Sound & Light Machine %s found on the Nanit account", speaker_uid)
        speaker_ips: dict[str, str] = self._entry.options.get(CONF_SPEAKER_IPS, {})
        try:
            await asyncio.wait_for(
                self._setup_speaker(baby, speaker_uid, speaker_ips.get(speaker_uid)),
                timeout=_SPEAKER_SETUP_TIMEOUT,
            )
        except NanitAuthError:
            raise
        except Exception as err:
            _LOGGER.warning(
                "Sound & Light Machine for %s failed to start; it is tried again on reload: %s",
                display_name(baby.name, baby.uid)
                if baby.uid
                else speaker_display_name(baby.name, speaker_uid),
                err,
            )
        else:
            speaker_data = self._speaker_data[speaker_uid]
            coordinator_sl = speaker_data.coordinator
            if coordinator_sl.via_camera_uid not in self._camera_data:
                coordinator_sl.via_camera_uid = None
            added.speakers.append(speaker_data)

    @callback
    def _async_save_speaker_pairing(self, baby_uid: str, speaker_uid: str) -> None:
        """Remember a new pairing, so a later setup still finds a speaker a fetch misses."""
        self._speaker_uid_map[baby_uid] = speaker_uid
        stored = self._entry.data.get("speaker_uid_map", {})
        stored = dict(stored) if isinstance(stored, dict) else {}
        if stored.get(baby_uid) != speaker_uid:
            self._hass.config_entries.async_update_entry(
                self._entry,
                data={**self._entry.data, "speaker_uid_map": {**stored, baby_uid: speaker_uid}},
            )

    @callback
    def _async_reload_recovered_cameras(self, babies: list[Baby]) -> bool:
        """Reload the entry if Nanit reports a camera that failed setup online.

        A camera that failed when added after setup is retried in place instead.
        camera_connected is the Nanit cloud's own "connected" field, so no
        extra probe is needed.
        Returns True when it scheduled the reload.
        """
        failed = self._failed_camera_uids - self._add_failed_camera_uids
        if not failed:
            return False
        # One reload attempt per camera per HA run: if setup still fails
        # after the reload, the camera lands back in failed_camera_uids
        # and retrying every poll would bounce the entry (and every
        # healthy camera's stream) forever.
        attempted = self._reload_attempted_uids()
        recovered = [
            b
            for b in babies
            if b.camera_uid in failed
            and b.camera_uid not in attempted
            and b.camera_connected is True
        ]
        if not recovered:
            return False
        attempted.update(b.camera_uid for b in recovered)
        _LOGGER.info(
            "Previously offline camera(s) now connected per Nanit cloud: %s. "
            "Reloading integration to register entities.",
            ", ".join(display_name(b.name, b.uid) for b in recovered),
        )
        self._hass.config_entries.async_schedule_reload(self._entry.entry_id)
        return True

    async def async_get_babies_tolerant(self) -> list[Baby]:
        """Fetch babies, tolerating rows without a camera.

        aionanit gives a camera-less row camera_uid "" (which means "no
        camera" throughout the hub) and skips malformed rows. Also used by
        NanitNetworkCoordinator so its polling survives mixed accounts.
        """
        return list((await self._async_get_babies_fetch()).babies)

    async def _async_get_babies_fetch(self) -> BabiesFetch:
        """Fetch babies as ``async_get_babies_tolerant`` does, with the rows skipped."""
        fetch = await self._client.async_get_babies_result()
        # The library takes any non-empty uid. Checked like the speaker uids,
        # and a skipped row counts as dropped.
        babies = tuple(
            baby
            for baby in fetch.babies
            if _clean_uid(baby.uid) and (not baby.camera_uid or _clean_uid(baby.camera_uid))
        )
        if len(babies) == len(fetch.babies):
            return fetch
        _LOGGER.debug("Skipping /babies rows without a usable uid or camera uid")
        return BabiesFetch(babies=babies, dropped=fetch.dropped + len(fetch.babies) - len(babies))

    async def _async_resolve_speaker_uids(self, babies: list[Baby]) -> dict[str, str]:
        """Resolve each baby's speaker uid, keyed by baby uid.

        Sources, in order: the live /babies response (authoritative), then the
        map persisted from an earlier run (also accepts the legacy
        camera_uid-keyed shape).

        Side effects: records the live speaker uids (for the device
        removal hook) and every known camera→speaker pairing including
        legacy persisted ones (for the identity migration, which must be
        able to translate a pairing whose camera has left the account).
        """
        speaker_uid_map: dict[str, str] = {}
        self._live_speaker_uids = set()
        self._camera_speaker_pairs = {}
        for baby in babies:
            uid = _clean_uid(baby.speaker_uid)
            if uid:
                speaker_uid_map[baby.uid] = uid
                self._live_speaker_uids.add(uid)
                if baby.camera_uid:
                    self._camera_speaker_pairs[baby.camera_uid] = uid

        stored_raw = self._entry.data.get("speaker_uid_map", {})
        stored: dict[str, str] = {}
        if isinstance(stored_raw, dict):
            for key, value in stored_raw.items():
                clean_key, clean_value = _clean_uid(key), _clean_uid(value)
                if clean_key and clean_value:
                    stored[clean_key] = clean_value
        if stored:
            baby_uids = {baby.uid for baby in babies}
            by_camera = {baby.camera_uid: baby.uid for baby in babies if baby.camera_uid}
            # A speaker belongs to one baby. Live rows were added first, so
            # a stored pairing for a speaker that has since moved to another
            # baby is skipped instead of setting the speaker up twice.
            claimed = set(speaker_uid_map.values())
            for key, uid in stored.items():
                if key in baby_uids:
                    if uid not in claimed and key not in speaker_uid_map:
                        speaker_uid_map[key] = uid
                        claimed.add(uid)
                elif key in by_camera:
                    baby_uid = by_camera[key]
                    if uid not in claimed and baby_uid not in speaker_uid_map:
                        speaker_uid_map[baby_uid] = uid
                        claimed.add(uid)
                    self._camera_speaker_pairs.setdefault(key, uid)
                else:
                    # Legacy camera-keyed entry whose camera is no longer on
                    # the account: unusable for setup, still needed by the
                    # identity migration to rename the old registry rows.
                    self._camera_speaker_pairs.setdefault(key, uid)

        return speaker_uid_map

    async def _async_resolve_unpaired_speakers(
        self, babies: list[Baby], speaker_uid_map: dict[str, str]
    ) -> dict[str, str]:
        """Find Sound & Light Machines on the account that no baby is paired with.

        /babies carries at most one speaker per baby, so an unpaired
        machine never shows up there. The app's pairing view lists every
        speaker on the account, and an ``available`` one is unpaired.

        The result is merged into the list persisted from earlier lookups,
        never replaced by it, so one transient omission cannot detach a
        device. Like the speaker map, an entry only goes away when the user
        deletes its device. A failed lookup just uses the persisted list.

        The live view also corrects the speaker map: a speaker the map only
        remembers (it is in no live /babies row) but the view reports as
        available was unpaired in the app, so it moves over here.
        Returns speaker_uid → name, minus anything a baby still claims.
        """
        stored = self._stored_unpaired_speakers()
        self._live_unpaired_uids = set()
        self._unpaired_from_map = set()
        found: dict[str, str] | None = None
        # The view is account-wide, so the first baby that answers is enough.
        for baby in babies:
            if not baby.uid:
                continue
            try:
                candidates = await self._client.async_get_speaker_candidates(baby.uid)
            except NanitError as err:
                # Including auth errors: /babies just succeeded with this
                # token, and an optional lookup must never force a reauth.
                _LOGGER.debug("Speaker candidates lookup via baby %s failed: %s", baby.uid, err)
                continue
            found = {}
            for candidate in candidates:
                uid = _clean_uid(candidate.uid)
                if uid is None:
                    continue
                if candidate.status == _UNPAIRED_STATUS:
                    found[uid] = candidate.name
                elif uid not in speaker_uid_map.values():
                    _LOGGER.debug(
                        "Speaker %s is %s but no baby on this account claims it",
                        uid,
                        candidate.status,
                    )
            break

        if found is None:
            # No baby to ask (an account set up only in the Nanit Sound + Light
            # app has none) or the view failed: GET /speakers needs no baby.
            found = await self._async_lookup_account_speakers()

        if found is None:
            if stored:
                _LOGGER.warning(
                    "Could not look up unpaired Sound & Light Machines, "
                    "using the %d from the last lookup",
                    len(stored),
                )
        else:
            self._live_unpaired_uids = set(found)
            for baby_uid, uid in list(speaker_uid_map.items()):
                if uid in found and uid not in self._live_speaker_uids:
                    del speaker_uid_map[baby_uid]
                    self._unpaired_from_map.add(uid)

        paired = set(speaker_uid_map.values())
        merged = {**stored, **(found or {})}
        self._unpaired_resolved = True
        self._unpaired_lookup_failed = found is None
        return {uid: name for uid, name in merged.items() if uid not in paired}

    async def _async_lookup_account_speakers(self) -> dict[str, str] | None:
        """Return machines no baby is attached to, from GET /speakers.

        None when the lookup fails, so the caller falls back to the
        persisted list just as it does when the pairing view fails.
        """
        try:
            speakers = await self._client.async_get_account_speakers()
        except NanitError as err:
            # Including auth errors: an optional lookup must never force a reauth.
            _LOGGER.debug("Account speakers lookup failed: %s", err)
            return None
        except Exception:
            # Nor end the device check that asks it with an unhandled error.
            _LOGGER.debug("Account speakers lookup failed", exc_info=True)
            return None
        found: dict[str, str] = {}
        for speaker in speakers:
            uid = _clean_uid(speaker.uid)
            if uid is not None and not speaker.attached_to_baby:
                found[uid] = speaker.name
        return found

    async def _setup_camera(self, baby: Baby) -> None:
        """Create a camera instance and its coordinators for a single baby."""
        camera = self._client.camera(
            uid=baby.camera_uid,
            baby_uid=baby.uid,
            prefer_local=False,
        )

        try:
            await self._async_setup_camera_coordinators(camera, baby)
        except BaseException:
            # Setup failed or was cancelled (the wait_for timeout): stop the
            # half-started camera, or its sockets and refresh loops keep
            # running for the entry's lifetime with no entities attached.
            # Shield the cleanup so the cancellation that brought us here
            # can't abort it midway.
            with contextlib.suppress(Exception):
                await asyncio.shield(camera.async_stop())
            raise

    async def _async_setup_camera_coordinators(self, camera: NanitCamera, baby: Baby) -> None:
        """Start the coordinators for a created camera and register its data."""
        push_coordinator = NanitPushCoordinator(self._hass, self._entry, camera, baby)
        try:
            await self._async_start_camera_coordinators(push_coordinator, camera, baby)
        except BaseException:
            # The client caches the camera by uid, so a later try gets this
            # instance back: leave no subscription of this attempt on it.
            push_coordinator.async_detach()
            raise

    async def _async_start_camera_coordinators(
        self, push_coordinator: NanitPushCoordinator, camera: NanitCamera, baby: Baby
    ) -> None:
        """Start a camera's push, cloud and network coordinators and register its data."""
        await push_coordinator.async_setup()

        cloud_coordinator: NanitCloudCoordinator | None = None
        try:
            cloud_coordinator = NanitCloudCoordinator(self._hass, self._entry, self, baby)
            await self._async_first_refresh(cloud_coordinator)
        except ConfigEntryAuthFailed:
            raise
        except ConfigEntryNotReady as err:
            # first_refresh surfaces every non-auth failure as
            # ConfigEntryNotReady. This coordinator is optional: degrade to
            # disabled cloud sensors instead of letting one transient cloud
            # failure retry-loop the whole entry.
            _LOGGER.warning(
                "Cloud coordinator for %s failed to start; cloud sensors disabled (%s)",
                baby.name,
                err,
            )
            cloud_coordinator = None

        ir.async_delete_issue(self._hass, DOMAIN, f"camera_connection_failed_{baby.camera_uid}")

        # Network diagnostics coordinator (optional — polls GET /babies for WiFi info)
        network_coordinator: NanitNetworkCoordinator | None = None
        try:
            network_coordinator = NanitNetworkCoordinator(self._hass, self._entry, self, baby)
            await self._async_first_refresh(network_coordinator)
        except ConfigEntryAuthFailed:
            raise
        except ConfigEntryNotReady as err:
            _LOGGER.warning(
                "Network coordinator for %s failed to start; network sensors disabled (%s)",
                baby.name,
                err,
            )
            network_coordinator = None

        self._camera_data[baby.camera_uid] = CameraData(
            camera=camera,
            baby=baby,
            push_coordinator=push_coordinator,
            cloud_coordinator=cloud_coordinator,
            network_coordinator=network_coordinator,
        )

    async def _async_first_refresh[T](self, coordinator: DataUpdateCoordinator[T]) -> None:
        """Run a coordinator's first refresh, raising ConfigEntryNotReady if it fails.

        HA allows async_config_entry_first_refresh only during entry setup. A
        device added later uses a plain refresh, which starts reauth itself on
        an expired login.
        """
        if not self._watching:
            await coordinator.async_config_entry_first_refresh()
            return
        await coordinator.async_refresh()
        if not coordinator.last_update_success:
            raise ConfigEntryNotReady(str(coordinator.last_exception))

    async def _async_setup_care_logs(self) -> None:
        """Start one Care Log reader per baby, and hand each camera its baby's.

        Every baby record with a uid gets one, including a baby whose camera
        failed to connect or who has no camera: Care Logs belong to the
        baby, not the camera. Only a camera that is set up gets the sensors.
        """
        for baby in self._babies:
            # A record without a uid has no Care Logs to read (the unpaired
            # speaker's placeholder baby is one), and a repeated uid is the
            # same baby.
            if not baby.uid or baby.uid in self._care_log_coordinators:
                continue
            self._care_log_coordinators[baby.uid] = NanitCareLogCoordinator(
                self._hass, self._entry, self, baby
            )

        results = await asyncio.gather(
            *(
                self._async_first_care_log_fetch(coordinator)
                for coordinator in self._care_log_coordinators.values()
            ),
            return_exceptions=True,
        )
        # Every first fetch has finished before an authentication failure is
        # raised, so none is left running against a hub that is closing.
        for result in results:
            if isinstance(result, BaseException):
                raise result

        for cam_data in self._camera_data.values():
            cam_data.care_log_coordinator = self._care_log_coordinators.get(cam_data.baby.uid)

    async def _async_first_care_log_fetch(self, coordinator: NanitCareLogCoordinator) -> None:
        """Run a Care Log reader's first fetch, keeping the reader if it fails."""
        try:
            await coordinator.async_config_entry_first_refresh()
        except ConfigEntryNotReady as err:
            # Optional, like the cloud and network coordinators, so one failed
            # fetch must not retry-loop the whole entry. Unlike them, the
            # reader is kept: it polls again on its normal schedule while its
            # sensors listen, and they show unavailable until a fetch
            # succeeds. ConfigEntryAuthFailed still propagates, so HA starts
            # reauth.
            # The baby by its code: its name and uid stay out of the log.
            _LOGGER.warning(
                "Care log fetch for baby %s failed at setup; retrying on the normal schedule (%s)",
                baby_code(coordinator.baby.uid),
                err,
            )

    async def _setup_speaker(
        self,
        baby: Baby,
        speaker_uid: str,
        speaker_ip: str | None,
    ) -> None:
        """Create a Sound & Light instance and its coordinator for a single baby."""
        sound_light = self.get_sound_light(speaker_uid, speaker_ip)
        coordinator = NanitSoundLightCoordinator(
            self._hass,
            self._entry,
            sound_light,
            baby,
            via_camera_uid=baby.camera_uid or None,
        )
        try:
            await coordinator.async_setup()
        except BaseException:
            # Same as _setup_camera: a start cut short by the wait_for timeout
            # would otherwise keep reconnecting, and can hold the speaker's
            # only local slot, with no entities attached. Dropped from the
            # cache because a stopped transport can't be started again.
            if self._sound_lights.get(speaker_uid) is sound_light:
                del self._sound_lights[speaker_uid]
            with contextlib.suppress(Exception):
                await asyncio.shield(sound_light.async_stop())
            raise

        self._speaker_data[speaker_uid] = SpeakerData(
            sound_light=sound_light,
            baby=baby,
            speaker_uid=speaker_uid,
            coordinator=coordinator,
        )

    @callback
    def _on_tokens_refreshed(self, new_access: str, new_refresh: str) -> None:
        """Persist refreshed tokens to the config entry."""
        self._hass.config_entries.async_update_entry(
            self._entry,
            data={
                **self._entry.data,
                CONF_ACCESS_TOKEN: new_access,
                CONF_REFRESH_TOKEN: new_refresh,
            },
        )

    def get_sound_light(
        self,
        speaker_uid: str,
        device_ip: str | None = None,
    ) -> NanitSoundLight:
        """Get or create a NanitSoundLight instance."""
        if speaker_uid in self._sound_lights:
            return self._sound_lights[speaker_uid]

        if self._client.token_manager is None:
            raise NanitAuthError("Not authenticated — call async_login first")

        sl = NanitSoundLight(
            speaker_uid=speaker_uid,
            token_manager=self._client.token_manager,
            rest_client=self._client.rest_client,
            session=self._client.session,
            device_ip=device_ip,
            # LAN discovery via HA's zeroconf. The configured speaker IP
            # (device_ip) takes precedence as a manual override; discovery
            # covers everyone else, best-effort with cloud-relay fallback.
            local_host_resolver=make_local_host_resolver(self._hass),
        )
        self._sound_lights[speaker_uid] = sl
        return sl

    async def async_stop_adding(self) -> None:
        """Stop adding devices, and end an add under way.

        Called before the platforms unload, so no new entity reaches a
        platform that is going away. The devices an add set up so far are in
        the hub's lists, and a half-started camera is stopped by its setup.
        """
        self._closed = True
        self._cancel_device_check()
        if (task := self._add_task) is not None:
            task.cancel()
            await asyncio.wait({task})

    async def async_close(self) -> None:
        """Stop all devices and clean up."""
        # Before anything stops, also when setup fails after the hub is up.
        await self.async_stop_adding()
        # The readers also shut down with the entry's unload callbacks; doing
        # it here as well covers a setup that fails after they were created.
        for coordinator in list(self._care_log_coordinators.values()):
            try:
                await coordinator.async_shutdown()
            except Exception:
                _LOGGER.debug("Error stopping a care log reader during close")
        self._care_log_coordinators.clear()
        await self._client.async_close()
        self._camera_data.clear()
        self._speaker_data.clear()
        # Also stop S&L instances
        for sl in list(self._sound_lights.values()):
            try:
                await sl.async_stop()
            except Exception:
                _LOGGER.debug("Error stopping S&L during close")
        self._sound_lights.clear()
        # Last, so a token refresh that lands while the devices are stopping
        # is still persisted rather than lost to a stale refresh token. A
        # refresh a stopped device left running still rotates the pair, so
        # wait for it before unsubscribing.
        if self._unsubscribe_tokens is not None:
            tm = self._client.token_manager
            if tm is not None:
                await tm.async_wait_for_refresh()
            self._unsubscribe_tokens()
            self._unsubscribe_tokens = None
