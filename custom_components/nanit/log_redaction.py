"""Keep the Nanit access token out of Home Assistant's stream logs.

The camera's stream source is ``rtmps://media-secured.nanit.com/nanit/<baby uid>.<access token>``,
so the token sits in the URL path. Home Assistant's ``stream`` and ``go2rtc`` components redact
only usernames, passwords and ``auth``-style query parameters before logging a source URL, so
a stream error writes the full token to the log. The ``stream`` worker logs it at ERROR, and
go2rtc's own warnings, which Home Assistant relays at WARNING, carry the URL too.

A filter masks the token and keeps the rest of the line, so the error stays useful. A filter on
a logger does not apply to records from its child loggers, so it has to sit on the exact logger
that prints the URL. For the stream worker that is a per-camera logger: Home Assistant creates
each camera's stream with ``stream_label=<entity_id>`` and logs it under
``homeassistant.components.stream.stream.<entity_id>``, so each camera entity attaches the filter
to its own stream logger. go2rtc relays its output through one fixed logger, covered globally,
and so does ha-ffmpeg, which logs its command line when a still is read from the stream.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import unquote

from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN

# Loggers that print the URL regardless of which camera it belongs to. The
# stream component's own logger is used for streams created without a label.
STREAM_LOGGERS = (
    "homeassistant.components.stream",
    "homeassistant.components.go2rtc.server",
    # ha-ffmpeg logs each ffmpeg command line, input URL included, when the
    # camera takes a still from the live stream.
    "haffmpeg.core",
)

# The baby uid has no dots, and the token is a JWT: base64url segments joined by
# dots. The host may carry a port, and the slashes may be percent-encoded.
_STREAM_TOKEN = re.compile(
    r"(media-secured\.nanit\.com(?::\d+)?(?:/|%2F)nanit(?:/|%2F)[^/.\s%]+\.)[A-Za-z0-9_\-.]+",
    re.IGNORECASE,
)
# Local streaming (#175): the loopback FLV URL carries a per-run secret in
# ``?k=``, and the push URL sent to the camera carries the stream key as its
# last path segment. The cloud host is excluded so its rule above keeps the
# baby uid readable.
# The FLV secret may sit after other query parameters, and go2rtc's REST API
# carries the whole URL percent-encoded in its src= parameter.
_LOCAL_FLV_SECRET = re.compile(
    r"((?:/|%2F)nanit(?:/|%2F)[^/?\s%]+\.flv(?:\?|%3F)(?:[^\s]{0,256}?(?:&|%26))??k(?:=|%3D))"
    r"[A-Za-z0-9_\-]+",
    re.IGNORECASE,
)
_LOCAL_PUSH_KEY = re.compile(
    r"(rtmps?://(?!media-secured\.nanit\.com)[^/\s]+/nanit/)[A-Za-z0-9_\-]+", re.IGNORECASE
)
# A URL's query, also when the URL is percent-encoded (%3F, %253F, ...). Only
# whitespace ends it, since a path or query may hold a quote. A match starts only
# at a word's start, so a long URL is scanned once.
_URL_QUERY = re.compile(r"(?<!\S)(\S*?(?:\?|%(?:25)*3[fF]))\S+")
_AUDIO_PATH = "/api/nanit/audio/"
_REDACTED = "***"
_FORMATTER = logging.Formatter()

_DATA_KEY = f"{DOMAIN}_stream_token_filter"


def _mask_audio_query(match: re.Match[str]) -> str:
    # The whole word: an audio URL can sit, encoded, inside another URL's query.
    word = decoded = match.group(0)
    for _ in range(4):
        decoded = unquote(decoded)
    if _AUDIO_PATH not in decoded:
        return word
    # Keep the quotes or brackets that the log line put after the URL.
    return f"{match.group(1)}{_REDACTED}{word[len(word.rstrip('"' + "',})")) :]}"


def redact_audio_url(text: str) -> str:
    """Mask the query of any Nanit audio URL in ``text``: a signature or access token."""
    if "?" not in text and "%" not in text:
        return text
    return _URL_QUERY.sub(_mask_audio_query, text)


def redact_stream_token(text: str) -> str:
    """Mask the access token in any Nanit stream URL in ``text``."""
    text = _STREAM_TOKEN.sub(rf"\g<1>{_REDACTED}", text)
    text = _LOCAL_FLV_SECRET.sub(rf"\g<1>{_REDACTED}", text)
    return _LOCAL_PUSH_KEY.sub(rf"\g<1>{_REDACTED}", text)


class StreamTokenFilter(logging.Filter):
    """Rewrite log records so a Nanit stream URL never carries its token."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Mask the token in the message and any traceback, and keep the record."""
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            # A malformed record is the logging call's problem, not ours to break.
            return True
        redacted = redact_stream_token(message)
        if redacted != message:
            record.msg = redacted
            record.args = None
        if record.exc_info and not record.exc_text:
            # Format the traceback now, so handlers reuse the redacted copy.
            record.exc_text = _FORMATTER.formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact_stream_token(record.exc_text)
        return True


class AudioUrlFilter(logging.Filter):
    """Rewrite log records so an audio URL never carries its signature or token."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Mask the message, and the request fields of aiohttp's access log."""
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            # A malformed record is the logging call's problem, not ours to break.
            return True
        redacted = redact_audio_url(message)
        if redacted != message:
            record.msg = redacted
            record.args = None
        line = getattr(record, "first_request_line", None)
        if isinstance(line, str):
            record.first_request_line = redact_audio_url(line)
        headers = getattr(record, "request_header", None)
        if isinstance(headers, dict):
            record.request_header = {
                name: redact_audio_url(value) if isinstance(value, str) else value
                for name, value in headers.items()
            }
        return True


# One shared instance: loggers are process-wide and addFilter() ignores a filter
# that is already attached, so installing twice can never stack copies.
_FILTER = StreamTokenFilter()
_AUDIO_FILTER = AudioUrlFilter()


@callback
def async_install_stream_token_filter(hass: HomeAssistant, entry_id: str) -> None:
    """Install the filter, and record that this entry needs it."""
    for name in STREAM_LOGGERS:
        logging.getLogger(name).addFilter(_FILTER)
    hass.data.setdefault(_DATA_KEY, set()).add(entry_id)


@callback
def async_remove_stream_token_filter(hass: HomeAssistant, entry_id: str) -> None:
    """Drop this entry's need for the filter, removing it with the last entry."""
    entries: set[str] = hass.data.get(_DATA_KEY, set())
    entries.discard(entry_id)
    if entries:
        return
    hass.data.pop(_DATA_KEY, None)
    for name in STREAM_LOGGERS:
        logging.getLogger(name).removeFilter(_FILTER)


@callback
def async_mask_audio_urls() -> None:
    """Mask audio URLs in everything Home Assistant logs (#178).

    On the root logger's handlers, so it covers any logger: a refused request, a
    player's debug log, or an automation whose speaker failed, which logs under a
    name of its own. Not tied to an entry: the audio view stays until Home
    Assistant stops, and a player may retry its URL while the entry reloads.
    A URL that shows up only inside a traceback is not masked.
    """
    for handler in logging.getLogger().handlers:
        handler.addFilter(_AUDIO_FILTER)


def camera_stream_logger(entity_id: str) -> str:
    """Return the logger Home Assistant's stream worker uses for this camera."""
    return f"homeassistant.components.stream.stream.{entity_id}"


@callback
def async_attach_to_camera_stream(entity_id: str) -> None:
    """Mask the token in this camera's stream log lines.

    The filter stays when the entity goes away: the worker of the stream it
    dropped logs its source as it stops, after the removal. A reload adds the
    same entity_id again, and the shared filter is not added twice.
    """
    logging.getLogger(camera_stream_logger(entity_id)).addFilter(_FILTER)
