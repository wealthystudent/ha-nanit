"""Hub for the Nanit integration — owns NanitClient lifecycle.

One hub per config entry (one Nanit account). The hub discovers all
devices on the account (cameras and Sound & Light Machines) and creates
coordinators for each. A baby can have a camera, a speaker, or both —
setup handles every combination, including speaker-only accounts.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
import re
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.const import CONF_ACCESS_TOKEN
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval

from aionanit.exceptions import (
    NanitAuthError,
    NanitCameraUnavailable,
    NanitConnectionError,
    NanitError,
    NanitRateLimited,
    NanitRequestRefused,
)
from aionanit.models import BabiesFetch, Baby

from .aionanit_sl.sound_light import NanitSoundLight
from .baby_code import baby_code
from .care_log_saved_sleep import SavedSleepFile
from .const import (
    CONF_MANUAL_SPEAKERS,
    CONF_REFRESH_TOKEN,
    CONF_SPEAKER_IPS,
    CONF_UNPAIRED_SPEAKERS,
    DOMAIN,
    is_save_camera_sleep,
)
from .coordinator import (
    NanitActivityCoordinator,
    NanitCareLogCoordinator,
    NanitCloudCoordinator,
    NanitNetworkCoordinator,
    NanitPushCoordinator,
    NanitSoundLightCoordinator,
    loop_time,
)
from .sanitize import display_name, speaker_display_name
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
# setup coming back online.
_FAILED_CAMERA_CHECK_INTERVAL = timedelta(minutes=5)

# Same idea for a Sound & Light Machine. Its async_start returns once the
# transports are launched (connects continue in the background), so this
# is a safety net rather than an expected wait.
_SPEAKER_SETUP_TIMEOUT: float = 60.0

# Timeout for the raw /babies fetches (matches aionanit's own request
# timeout; without it the shared HA session's 5 minute default applies).
_RAW_FETCH_TIMEOUT = aiohttp.ClientTimeout(total=15)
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
    activity_coordinator: NanitActivityCoordinator | None = None
    stream_still: StreamStillInfo = field(default_factory=StreamStillInfo)


@dataclass
class SpeakerData:
    """Runtime data for a single Sound & Light Machine within the account."""

    sound_light: NanitSoundLight
    baby: Baby
    speaker_uid: str
    coordinator: NanitSoundLightCoordinator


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
        self._saved_sleep_file: SavedSleepFile | None = None
        # Each baby's sleep window from the newest /babies answer that gave
        # one, its subscription status and level as last given, and when (on
        # the loop's monotonic clock) /babies was last read or tried.
        self._sleep_windows: dict[str, int | None] = {}
        self._subscriptions: dict[str, tuple[str | None, str | None]] = {}
        # When (on the loop's monotonic clock, ``loop_time``) a /babies answer
        # last showed each baby's plan with sleep tracking (a window above 0).
        # Failed reads don't move it.
        self._tracking_seen_at: dict[str, float] = {}
        self._babies_fetched_at: float | None = None
        self._babies_refresh_lock = asyncio.Lock()
        self._unsubscribe_tokens: Callable[[], None] | None = None
        self._unsubscribe_failed_check: Callable[[], None] | None = None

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
                # getattr: Baby objects from older aionanit wheels lack the field.
                offline = getattr(baby, "camera_connected", None) is False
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
                    # getattr: published aionanit 1.8.7 wheels predate camera_connected.
                    cloud_connected = getattr(baby, "camera_connected", None)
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
                        result,
                        cloud_status,
                    )
                    failed_cameras.append(display_name(baby.name, baby.uid))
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
                            "camera_name": display_name(baby.name, baby.uid),
                            "error": str(result),
                        },
                    )
                elif isinstance(result, BaseException):
                    raise result
            elif isinstance(result, Exception):
                # Speaker failures are non-fatal on their own: the S&L
                # transport keeps reconnecting in the background, and a
                # camera on the same account should not be blocked by it.
                name = (
                    display_name(baby.name, baby.uid)
                    if baby.uid
                    else speaker_display_name(baby.name, baby.speaker_uid or "")
                )
                _LOGGER.warning(
                    "Sound & Light Machine for %s failed to start; "
                    "sound/light entities disabled: %s",
                    name,
                    result,
                )
                failed_speakers.append(name)
            elif isinstance(result, BaseException):
                raise result

        if not self._camera_data and not self._speaker_data:
            raise NanitConnectionError(
                f"No devices could be set up: {', '.join(failed_cameras + failed_speakers)}"
            )

        # Care Logs and sleep states start once the devices are up, together,
        # so their fetches never count against a camera's setup timeout. They
        # come after the check above, so they never decide whether the entry
        # is set up.
        await self._async_setup_care_logs()
        await self._async_setup_activity()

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
            if self._failed_camera_uids - self._reload_attempted_uids():
                self._unsubscribe_failed_check = async_track_time_interval(
                    self._hass,
                    self._async_check_failed_cameras,
                    _FAILED_CAMERA_CHECK_INTERVAL,
                )
                # Also on unload, in case setup fails after the hub is up.
                self._entry.async_on_unload(self._cancel_failed_check)

    @callback
    def _cancel_failed_check(self) -> None:
        if self._unsubscribe_failed_check is not None:
            self._unsubscribe_failed_check()
            self._unsubscribe_failed_check = None

    def _reload_attempted_uids(self) -> set[str]:
        # Tracked in hass.data so the marker survives the reload itself.
        attempted: set[str] = self._hass.data.setdefault(DOMAIN, {}).setdefault(
            f"auto_reload_attempted_{self._entry.entry_id}", set()
        )
        return attempted

    async def _async_check_failed_cameras(self, _now: datetime) -> None:
        """Fetch the device list and reload if a failed camera is back."""
        try:
            babies = await self.async_get_babies_tolerant()
        except NanitAuthError as err:
            if self._unsubscribe_failed_check is None:
                return  # the hub closed during the fetch
            # Nothing else on an entry without a working camera polls the
            # cloud, so this is where an expired login has to surface.
            _LOGGER.warning("Nanit login expired while checking failed cameras: %s", err)
            self._cancel_failed_check()
            self._entry.async_start_reauth(self._hass)
            return
        except NanitError as err:
            _LOGGER.debug("Could not check failed cameras: %s", err)
            return
        if self._unsubscribe_failed_check is None:
            return  # the hub closed during the fetch
        self._async_reload_recovered_cameras(babies)

    @callback
    def _async_reload_recovered_cameras(self, babies: list[Baby]) -> None:
        """Reload the entry if Nanit reports a camera that failed setup online.

        camera_connected is the Nanit cloud's own "connected" field, so no
        extra probe is needed (getattr: older aionanit wheels lack the field).
        """
        failed = self._failed_camera_uids
        if not failed:
            return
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
            and getattr(b, "camera_connected", None) is True
        ]
        if not recovered:
            return
        attempted.update(b.camera_uid for b in recovered)
        _LOGGER.info(
            "Previously offline camera(s) now connected per Nanit cloud: %s. "
            "Reloading integration to register entities.",
            ", ".join(display_name(b.name, b.uid) for b in recovered),
        )
        self._hass.async_create_task(self._hass.config_entries.async_reload(self._entry.entry_id))

    async def async_get_babies_tolerant(self) -> list[Baby]:
        """Fetch babies, tolerating rows without a camera.

        aionanit's parser now defaults camera_uid to "" on camera-less
        rows, but published wheels up to 1.10.0 raise KeyError on them.
        Keep the raw-parse fallback until the fixed library release is
        the required minimum (camera_uid "" means "no camera" throughout
        the hub). Also used by NanitNetworkCoordinator so its polling
        survives mixed accounts on old wheels.
        """
        return list((await self._async_get_babies_fetch()).babies)

    def sleep_window_days(self, baby_uid: str) -> int | None:
        """Return the days of sleep history the baby's plan shows, as last read.

        From the newest /babies answer any fetch here got (setup, the network
        sensors' poll, the failed camera check) that gave one: 0 when the
        plan has no sleep tracking. A row that doesn't say keeps the window
        last given, so a lapse doesn't end on a row missing the block. None
        until a row has given one, or when the baby isn't known.
        """
        return self._sleep_windows.get(baby_uid)

    def tracking_seen_at(self, baby_uid: str) -> float | None:
        """Return when an answer last showed the baby's plan with sleep tracking.

        On ``loop_time``, so a wall clock step doesn't move it. None when no
        answer in this run has. The sleep state reader measures a lapse from
        here, not from when it noticed it.
        """
        return self._tracking_seen_at.get(baby_uid)

    def subscription(self, baby_uid: str) -> tuple[str | None, str | None]:
        """Return the baby's subscription status and level, as the newest /babies row gave them.

        Recorded for diagnostics only: the window decides what is read.
        """
        return self._subscriptions.get(baby_uid, (None, None))

    async def async_sleep_window_days(self, baby_uid: str, max_age: float) -> int | None:
        """Return the baby's sleep window, reading /babies first if the last read is old.

        Nothing else asks Nanit when the newest answer is under ``max_age``
        seconds old, so with the network sensors polling this sends no
        request. A read that fails keeps the window last read, and counts as
        a read for ``max_age``, so a failing /babies (a throttled one, say) is
        not asked again by every baby's reader at every poll. Only a login
        Nanit rejects is raised. The lock lets the babies of one account
        share one read.
        """
        async with self._babies_refresh_lock:
            fetched = self._babies_fetched_at
            if fetched is None or self._hass.loop.time() - fetched > max_age:
                try:
                    await self._async_get_babies_fetch()
                except NanitAuthError:
                    raise
                except NanitError as err:
                    self._babies_fetched_at = self._hass.loop.time()
                    _LOGGER.debug("Could not read the plan from /babies: %s", err)
        return self.sleep_window_days(baby_uid)

    async def _async_get_babies_fetch(self) -> BabiesFetch:
        """Fetch babies as ``async_get_babies_tolerant`` does, with the rows skipped."""
        try:
            fetch = await self._client.async_get_babies_result()
        except KeyError:
            _LOGGER.debug(
                "aionanit could not parse /babies (baby without camera?); "
                "falling back to raw parse",
                exc_info=True,
            )
            fetch = await self._async_get_babies_raw()
        # Every /babies answer carries each baby's plan, so the sleep state
        # readers learn of a plan that ended or came back without a request
        # of their own. A baby missing from the answer, or a row without the
        # window, keeps the window it had. (getattr: a Baby from an older
        # aionanit wheel lacks the fields.)
        for baby in fetch.babies:
            if not baby.uid:
                continue
            days = getattr(baby, "sleep_window_days", None)
            if days is not None or baby.uid not in self._sleep_windows:
                self._sleep_windows[baby.uid] = days
            if days:
                self._tracking_seen_at[baby.uid] = loop_time(self._hass)
            self._subscriptions[baby.uid] = (
                getattr(baby, "subscription_status", None),
                getattr(baby, "subscription_level", None),
            )
        self._babies_fetched_at = self._hass.loop.time()
        return fetch

    async def _async_get_babies_raw(self) -> BabiesFetch:
        """Parse /babies directly, allowing camera-less babies.

        Defensive on shape and content: uids are validated before they can
        reach registry identifiers, storage keys, or URLs, and a malformed
        row is skipped rather than failing the whole scan. Transport-level
        failures surface as NanitConnectionError so setup retries.
        """
        from aionanit.rest import NANIT_API_HEADERS, _parse_baby

        tm = self._client.token_manager
        if tm is None:
            raise NanitAuthError("Not authenticated — call async_login first")
        access_token = await tm.async_get_access_token()
        rest = self._client.rest_client
        try:
            async with rest.session.get(
                f"{rest.base_url}/babies",
                headers={**NANIT_API_HEADERS, "Authorization": access_token},
                timeout=_RAW_FETCH_TIMEOUT,
            ) as resp:
                if resp.status == 401:
                    raise NanitAuthError("Access token invalid")
                resp.raise_for_status()
                body = await resp.json()
        except (TimeoutError, aiohttp.ClientError) as err:
            raise NanitConnectionError(str(err)) from err

        rows = body.get("babies") if isinstance(body, dict) else None
        if not isinstance(rows, list):
            raise NanitConnectionError("Invalid babies response: no babies list")
        babies: list[Baby] = []
        for baby in rows:
            if not isinstance(baby, dict):
                continue
            uid = _clean_uid(baby.get("uid"))
            if uid is None:
                _LOGGER.debug("Skipping /babies row without a usable uid")
                continue
            # The library's own parse, so the row keeps every field it does,
            # with the device uids then checked like the baby's.
            parsed = _parse_baby({**baby, "uid": uid})
            if parsed is None:
                continue
            if parsed.camera_uid and _clean_uid(parsed.camera_uid) is None:
                _LOGGER.debug("Skipping /babies row without a usable camera uid")
                continue
            babies.append(dataclasses.replace(parsed, speaker_uid=_clean_uid(parsed.speaker_uid)))
        return BabiesFetch(babies=tuple(babies), dropped=len(rows) - len(babies))

    async def _async_resolve_speaker_uids(self, babies: list[Baby]) -> dict[str, str]:
        """Resolve each baby's speaker uid, keyed by baby uid.

        Sources, in order: the live /babies response (authoritative), the
        map persisted from an earlier run (also accepts the legacy
        camera_uid-keyed shape), then the raw /babies API as final fallback
        for an installed aionanit that predates the speaker_uid field.

        Side effects: records the live speaker uids (for the device
        removal hook) and every known camera→speaker pairing including
        legacy persisted ones (for the identity migration, which must be
        able to translate a pairing whose camera has left the account).
        """
        speaker_uid_map: dict[str, str] = {}
        self._live_speaker_uids = set()
        self._camera_speaker_pairs = {}
        for baby in babies:
            uid = _clean_uid(getattr(baby, "speaker_uid", None))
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

        if not speaker_uid_map:
            try:
                speaker_uid_map = await self._discover_speaker_uids()
            except Exception:
                _LOGGER.debug("Speaker UID discovery from raw API failed", exc_info=True)
            else:
                self._live_speaker_uids |= set(speaker_uid_map.values())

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
        stored_raw = self._entry.data.get(CONF_UNPAIRED_SPEAKERS, {})
        stored = (
            {
                uid: name
                for uid, name in stored_raw.items()
                if _clean_uid(uid) and isinstance(name, str)
            }
            if isinstance(stored_raw, dict)
            else {}
        )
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
        await push_coordinator.async_setup()

        cloud_coordinator: NanitCloudCoordinator | None = None
        try:
            cloud_coordinator = NanitCloudCoordinator(self._hass, self._entry, self, baby)
            await cloud_coordinator.async_config_entry_first_refresh()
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
            await network_coordinator.async_config_entry_first_refresh()
        except ConfigEntryAuthFailed:
            raise
        except ConfigEntryNotReady as err:
            _LOGGER.warning(
                "Network coordinator for %s failed to start; network sensors disabled (%s)",
                baby.name,
                err,
            )
            network_coordinator = None

        # Sleep state coordinator (optional — polls the activity timeline).
        # Its first fetch runs once every device is up
        # (_async_setup_activity), outside this camera's setup timeout.
        activity_coordinator = NanitActivityCoordinator(self._hass, self._entry, self, baby)

        self._camera_data[baby.camera_uid] = CameraData(
            camera=camera,
            baby=baby,
            push_coordinator=push_coordinator,
            cloud_coordinator=cloud_coordinator,
            network_coordinator=network_coordinator,
            activity_coordinator=activity_coordinator,
        )

    async def _async_setup_activity(self) -> None:
        """Run each set-up camera's first sleep state fetch, together."""
        cameras = [
            cam_data
            for cam_data in self._camera_data.values()
            if cam_data.activity_coordinator is not None
        ]
        results = await asyncio.gather(
            *(self._async_first_activity_fetch(cam_data) for cam_data in cameras),
            return_exceptions=True,
        )
        # As for the Care Logs: every first fetch has finished before an
        # authentication failure is raised.
        for result in results:
            if isinstance(result, BaseException):
                raise result

    async def _async_first_activity_fetch(self, cam_data: CameraData) -> None:
        """Run a camera's first sleep state fetch, keeping its coordinator if it fails."""
        activity = cam_data.activity_coordinator
        if activity is None:
            return
        baby = cam_data.baby
        try:
            await activity.async_config_entry_first_refresh()
        except ConfigEntryNotReady as err:
            refused = activity.last_exception
            cause = refused.__cause__ if refused is not None else None
            if isinstance(cause, NanitRequestRefused) and not isinstance(cause, NanitRateLimited):
                # An account Nanit refuses the timeline to (HTTP 403) gets no
                # sleep sensors.
                _LOGGER.warning(
                    "Nanit refused the activity timeline for baby %s; no sleep sensors (%s)",
                    baby_code(baby.uid),
                    err,
                )
                cam_data.activity_coordinator = None
            else:
                # As for the Care Logs, a fetch that fails for another reason
                # keeps the coordinator: the sensors show unavailable and fill
                # in at the next poll that succeeds.
                _LOGGER.warning(
                    "Activity fetch for baby %s failed at setup; retrying on the "
                    "normal schedule (%s)",
                    baby_code(baby.uid),
                    err,
                )

    async def _async_setup_care_logs(self) -> None:
        """Start one Care Log reader per baby, and hand each camera its baby's.

        Every baby record with a uid gets one, including a baby whose camera
        failed to connect or who has no camera: Care Logs belong to the
        baby, not the camera. Only a camera that is set up gets the sensors.
        """
        saved_sleep_file = await self._async_open_saved_sleep()
        for baby in self._babies:
            # A record without a uid has no Care Logs to read (the unpaired
            # speaker's placeholder baby is one), and a repeated uid is the
            # same baby.
            if not baby.uid or baby.uid in self._care_log_coordinators:
                continue
            self._care_log_coordinators[baby.uid] = NanitCareLogCoordinator(
                self._hass, self._entry, self, baby, saved_sleep_file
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

    async def _async_open_saved_sleep(self) -> SavedSleepFile | None:
        """Return the file camera sleep is saved in, or None when that is off or it can't be used.

        Whatever is wrong with the file, it is left as it is and the setup
        goes on without it: what it holds can't be fetched again.
        """
        if not is_save_camera_sleep(self._entry):
            return None
        saved_sleep_file = SavedSleepFile(self._hass, self._entry.entry_id)
        try:
            await saved_sleep_file.async_load()
        except Exception as err:
            _LOGGER.warning(
                "Camera sleep is not saved or shown from Home Assistant until the next "
                "reload: its file, .storage/%s, can't be used (%s) and was left as it is",
                saved_sleep_file.key,
                type(err).__name__,
            )
            return None
        # On unload and after a setup that fails from here on.
        self._entry.async_on_unload(saved_sleep_file.async_close)
        self._saved_sleep_file = saved_sleep_file
        return saved_sleep_file

    async def async_close_saved_sleep(self) -> None:
        """Save no more camera sleep, for a sign-in removed without an unload."""
        if self._saved_sleep_file is not None:
            await self._saved_sleep_file.async_close()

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
        await coordinator.async_setup()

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

    async def async_close(self) -> None:
        """Stop all devices and clean up."""
        self._cancel_failed_check()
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
        # is still persisted rather than lost to a stale refresh token.
        if self._unsubscribe_tokens is not None:
            self._unsubscribe_tokens()
            self._unsubscribe_tokens = None

    async def _discover_speaker_uids(self) -> dict[str, str]:
        """Fetch speaker UIDs from the raw /babies API response, keyed by baby uid.

        Fallback for when the installed aionanit package's Baby dataclass
        does not yet include the speaker_uid field.
        """
        tm = self._client.token_manager
        if tm is None:
            return {}
        access_token = await tm.async_get_access_token()
        rest = self._client.rest_client
        async with rest.session.get(
            f"{rest.base_url}/babies",
            headers={"Authorization": access_token},
            timeout=_RAW_FETCH_TIMEOUT,
        ) as resp:
            resp.raise_for_status()
            body = await resp.json()

        result: dict[str, str] = {}
        rows = body.get("babies", []) if isinstance(body, dict) else []
        for baby in rows if isinstance(rows, list) else []:
            if not isinstance(baby, dict):
                continue
            baby_uid = _clean_uid(baby.get("uid"))
            speaker_data = baby.get("speaker")
            speaker_obj = speaker_data.get("speaker") if isinstance(speaker_data, dict) else None
            speaker_uid = (
                _clean_uid(speaker_obj.get("uid")) if isinstance(speaker_obj, dict) else None
            )
            if baby_uid and speaker_uid:
                result[baby_uid] = speaker_uid
                _LOGGER.debug("Discovered speaker UID %s for baby %s", speaker_uid, baby_uid)
        return result
