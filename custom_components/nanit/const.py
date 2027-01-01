"""Constants for the Nanit integration."""

import ipaddress
import logging
from datetime import UTC, datetime
from urllib.parse import urlsplit

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant

DOMAIN = "nanit"
# Entry data key for each camera's last cloud push, kept across a restart so
# it can still be stopped by name (#206).
ENTRY_CLOUD_PUSH = "cloud_push"
LOGGER = logging.getLogger(__package__)

PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.SWITCH,
    Platform.NUMBER,
    Platform.LIGHT,
    Platform.SELECT,
    Platform.MEDIA_PLAYER,
    Platform.CAMERA,
    Platform.CALENDAR,
]

# Read-only mode: only the platforms that observe. No platform here controls
# device settings (camera power/sleep, night light, volume, Sound & Light)
# or restarts the camera.
# The care log calendar only reads, so it stays.
READ_ONLY_PLATFORMS = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.CAMERA,
    Platform.CALENDAR,
]

# Cloud event detection window (seconds)
CLOUD_EVENT_WINDOW = 300

# Cloud event poll interval (seconds)
CLOUD_POLL_INTERVAL = 30

# Network info poll interval (seconds)
NETWORK_POLL_INTERVAL = 300

# Care Logs poll interval (seconds)
CARE_LOG_POLL_INTERVAL = 300

# How many days the first Care Logs fetch looks back for each type's latest entry
CARE_LOG_SEED_DAYS = 7

# No care log is older: Nanit's care logs are younger than this.
CARE_LOG_EARLIEST = datetime(2014, 1, 1, tzinfo=UTC)

# Activity timeline (sleep state) poll interval (seconds), as for the Care
# Logs. Nanit adds each sleep event 4 to 22 minutes after it happens, so
# polling faster gains little.
ACTIVITY_POLL_INTERVAL = 300

# How many entries the first poll, and a poll after a gap, asks for, to fill
# the sleep log. Motion and sound share the timeline and Nanit cannot filter
# it; the timeline holds roughly 50 entries a day, so this reaches back a
# day or two. An entry is ~5 KB, so this is about 0.5 MB, once.
ACTIVITY_SEED_LIMIT = 100

# Each later poll reads the entries of the last hour by when they happened.
# Nanit records an event 4 to 22 minutes after it happens, so an hour keeps
# a late one in range, and a quiet hour returns nothing.
ACTIVITY_FEED_WINDOW = 3600

# The range covers what happened since the last good poll only while that
# poll is newer than this; after a longer gap the newest entries are read
# again instead.
ACTIVITY_FEED_GAP = 1800

# The newest entries are read again at least this often, so an event Nanit
# withdraws after its hour has passed stops counting while it is still among
# them (they reach back a day or two). About 0.5 MB each time, so roughly
# 4 MB a day.
ACTIVITY_RESEED_INTERVAL = 3 * 3600

# The most rows Nanit returns for a range, the newest (checked against the
# live API). A full answer may have lost rows, so it is not trusted.
ACTIVITY_FEED_MAX_ROWS = 50

# How far back the sleep log keeps events.
SLEEP_LOG_HOURS = 48

# Whether the account's plan has sleep tracking comes from each baby's /babies
# row, which the network sensors already read every NETWORK_POLL_INTERVAL.
# The sleep state reader reads /babies itself only when the newest answer is
# older than these. While the plan has none, a little over one network poll:
# the network sensors' reads keep it fresh, and without them the reader's
# own read (in place of the timeline request it no longer sends) notices a
# renewal within two polls. Otherwise an hour, so a plan that ends is still
# noticed when the network sensors are disabled or failed to start.
ACTIVITY_PLAN_RECHECK_LAPSED = NETWORK_POLL_INTERVAL + 60
ACTIVITY_PLAN_RECHECK = 3600

# A plan back with sleep tracking less than this after the last /babies
# answer that showed it with is taken for a blip (a renewal's billing gap, a
# backend hiccup): the timeline is trusted as it was. A longer lapse means the
# events from before it are a stale state, and are not counted.
ACTIVITY_LAPSE_FORGIVEN = 1800

# Config Keys
CONF_MFA_CODE = "mfa_code"
CONF_MFA_TOKEN = "mfa_token"
# Legacy (dropped in config entry v2.2): referenced only to scrub the key
# from entries created by older versions.
CONF_STORE_CREDENTIALS = "store_credentials"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_BABY_UID = "baby_uid"
CONF_CAMERA_UID = "camera_uid"
CONF_BABY_NAME = "baby_name"
CONF_CAMERA_IP = "camera_ip"
CONF_CAMERA_IPS = "camera_ips"
CONF_SPEAKER_UID = "speaker_uid"
CONF_SPEAKER_IP = "speaker_ip"
CONF_SPEAKER_IPS = "speaker_ips"
# speaker_uid → name for machines no baby is paired with (entry data).
CONF_UNPAIRED_SPEAKERS = "unpaired_speakers"
# speaker_uid → name for machines the user added by hand (options). For
# accounts set up only in the Nanit Sound + Light app, where the cloud
# reports no baby and so no speaker.
CONF_MANUAL_SPEAKERS = "manual_speakers"
CONF_MANUAL_SPEAKER_NAME = "manual_speaker_name"
CONF_READ_ONLY = "read_only"
# Local streaming (#175): the camera pushes to Home Assistant over the LAN.
CONF_LOCAL_STREAM = "local_stream"
CONF_LOCAL_STREAM_PORT = "local_stream_port"
CONF_LOCAL_STREAM_HOST = "local_stream_host"
DEFAULT_LOCAL_STREAM_PORT = 1935

# Stills from the live stream when the cloud snapshot fails (off by default).
CONF_STREAM_STILLS = "stream_stills"

# Care log privacy choice: whether the calendar shows each entry's note and
# who logged it. Not stored until the user changes it, and off until then.
CONF_SHOW_CARE_LOG_NOTES = "show_care_log_notes"

# Whether the note of every entry added from Home Assistant says so. Off unless
# switched on in the options.
CONF_CARE_LOG_SOURCE_NOTE = "care_log_source_note"

# Whether care log totals are imported into long-term statistics. Off unless
# switched on in the options. A new key: earlier test builds of this feature
# stored "import_care_log_statistics": true, which nothing reads, so no entry
# starts importing by itself.
CONF_CARE_LOG_STATISTICS = "care_log_statistics_enabled"

# Browsers get the camera's own WebRTC stream instead of go2rtc's (off by default).
CONF_NATIVE_WEBRTC = "native_webrtc"


def is_read_only(entry: ConfigEntry) -> bool:
    """Return whether the entry is in read-only mode (no device control at all)."""
    return entry.options.get(CONF_READ_ONLY, False) is True


def is_stream_stills(entry: ConfigEntry) -> bool:
    """Return whether camera stills may be taken from the live stream."""
    return entry.options.get(CONF_STREAM_STILLS, False) is True


def is_show_care_log_notes(entry: ConfigEntry) -> bool:
    """Return whether care log notes and who logged each entry may be shown.

    Off unless switched on in the options.
    """
    return entry.options.get(CONF_SHOW_CARE_LOG_NOTES, False) is True


def is_care_log_source_note(entry: ConfigEntry) -> bool:
    """Return whether an entry added from Home Assistant says so in its note.

    Off unless switched on in the options.
    """
    return entry.options.get(CONF_CARE_LOG_SOURCE_NOTE, False) is True


def is_care_log_statistics_enabled(entry: ConfigEntry) -> bool:
    """Return whether care log totals are imported into long-term statistics.

    Off unless switched on in the options, and only by a stored True.
    """
    return entry.options.get(CONF_CARE_LOG_STATISTICS, False) is True


def is_native_webrtc(entry: ConfigEntry) -> bool:
    """Return whether browsers get the camera's own WebRTC stream."""
    return entry.options.get(CONF_NATIVE_WEBRTC, False) is True


def uses_external_go2rtc(hass: HomeAssistant) -> bool:
    """Return True if Home Assistant's go2rtc URL is not on localhost.

    A server elsewhere can't reach the loopback FLV the receiver serves, so
    local streaming would only move its WebRTC viewers to HLS. The built-in
    server and one on HA's own host use a localhost URL and can. This reads
    go2rtc's runtime data, a Home Assistant internal, so anything unexpected
    counts as the built-in server.
    """
    url = getattr(hass.data.get("go2rtc"), "url", None)
    if not isinstance(url, str):
        return False
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return False
    if host is None or host == "localhost":
        return False
    try:
        return not ipaddress.ip_address(host).is_loopback
    except ValueError:
        return True


def local_stream_default(hass: HomeAssistant) -> bool:
    """Return the setting's default: on, unless go2rtc uses an external server."""
    return not uses_external_go2rtc(hass)


# Default sound list (used when API doesn't return available_sounds)
DEFAULT_SOUND_MACHINE_SOUNDS = (
    "white_noise",
    "birds",
    "waves",
    "wind",
    "rain",
    "water_stream",
    "fan",
    "heartbeat",
    "dryer",
    "vacuum",
)


def unloaded_marker(entry_id: str) -> str:
    """Return the hass.data[DOMAIN] key that says an entry was unloaded in this run."""
    return f"unloaded_{entry_id}"
