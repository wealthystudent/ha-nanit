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
from collections.abc import Sequence
from types import TracebackType
from typing import override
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
# A refused or filtered request is logged with its URL, and an audio URL may
# carry the camera's access token or a signature (#178).
BAN_LOGGER = "homeassistant.components.http.ban"
HTTP_FILTER_LOGGER = "homeassistant.components.http.security_filter"
# aiohttp's access log, off unless a user turns it on, logs every request line.
ACCESS_LOGGER = "aiohttp.access"
# Supported media players documented in README and their transport libraries
# log signed or token audio URLs at DEBUG, and core logs state_changed events
# carrying a player's media_content_id at DEBUG.
HOMEASSISTANT_CORE_LOGGER = "homeassistant.core"
WEBSOCKET_CONNECTION_LOGGER = "homeassistant.components.websocket_api.http.connection"
CAST_MEDIA_PLAYER_LOGGER = "homeassistant.components.cast.media_player"
PYCHROMECAST_SOCKET_LOGGER = "pychromecast.socket_client"
PYCHROMECAST_CONTROLLERS_LOGGER = "pychromecast.controllers"
SONOS_MEDIA_PLAYER_LOGGER = "homeassistant.components.sonos.media_player"
SOCO_SERVICES_LOGGER = "soco.services"
SOCO_EVENTS_LOGGER = "soco.events_asyncio"
SOCO_EVENTS_BASE_LOGGER = "soco.events_base"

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
# The audio endpoint's whole query: ?token= or a signed path's authSig=,
# including standalone percent-encoded URLs (%3F, %253F, ...). A path or query
# may hold a literal quote, so only whitespace ends it, and the logged path may
# keep escapes that the router decodes (%61udio). A match starts only at a
# word's start, so a long URL is scanned once.
_URL_QUERY = re.compile(r"(?<!\S)(\S*?(?:\?|%(?:25)*3[fF]))\S+")
_REDACTED = "***"
_MAX_UNQUOTE = 4
_FORMATTER = logging.Formatter()

_DATA_KEY = f"{DOMAIN}_stream_token_filter"


def _fully_unquoted(text: str) -> str:
    """Undo up to ``_MAX_UNQUOTE`` layers of percent-encoding."""
    for _ in range(_MAX_UNQUOTE):
        decoded = unquote(text)
        if decoded == text:
            return text
        text = decoded
    return text


def _mask_audio_query(match: re.Match[str]) -> str:
    # The whole span: an audio URL can also sit, encoded, inside another URL's
    # query. Require a positive match for the Nanit audio route so unrelated
    # logs are never altered.
    decoded = _fully_unquoted(match.group(0))
    if "/api/nanit/audio/" in decoded:
        # Preserve closing quotes or container delimiters from the log line
        # (aiohttp quotes Referer; Cast logs dicts; SoCo logs tuples).
        text = match.group(0)
        suffix = text[len(text.rstrip("\"',})")) :]
        return f"{match.group(1)}{_REDACTED}{suffix}"
    return match.group(0)


def redact_audio_url(text: str) -> str:
    """Mask the query string of any Nanit audio URL in ``text``."""
    if "?" not in text and "%" not in text:
        return text
    return _URL_QUERY.sub(_mask_audio_query, text)


def _exception_has_audio_url(exc: BaseException | None) -> bool:
    """Return True if ``exc`` or any chained exception carries a Nanit audio URL.

    Inspects exception messages and ``__notes__`` in memory without formatting
    stack frames, so unrelated exceptions never trigger linecache file I/O on
    the event loop.
    """
    stack: list[BaseException] = []
    if exc is not None:
        stack.append(exc)
    seen: set[int] = set()
    while stack:
        current = stack.pop()
        obj_id = id(current)
        if obj_id in seen:
            continue
        seen.add(obj_id)
        try:
            message = str(current)
        except Exception:  # noqa: BLE001
            message = ""
        if message and redact_audio_url(message) != message:
            return True
        try:
            notes = getattr(current, "__notes__", None)
        except Exception as note_err:  # noqa: BLE001
            try:
                note_err_repr = repr(note_err)
            except Exception:  # noqa: BLE001
                note_err_repr = ""
            if note_err_repr and redact_audio_url(note_err_repr) != note_err_repr:
                return True
            stack.append(note_err)
            notes = None
        if isinstance(notes, Sequence) and not isinstance(notes, (str, bytes)):
            try:
                note_items = tuple(notes)
            except Exception as iter_err:  # noqa: BLE001
                stack.append(iter_err)
                note_items = ()
            for note in note_items:
                try:
                    note_text = str(note)
                except Exception:  # noqa: BLE001
                    continue
                if redact_audio_url(note_text) != note_text:
                    return True
        elif notes is not None:
            try:
                notes_repr = repr(notes)
            except Exception:  # noqa: BLE001
                notes_repr = ""
            if notes_repr and redact_audio_url(notes_repr) != notes_repr:
                return True
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        if current.__context__ is not None:
            stack.append(current.__context__)
        if isinstance(current, BaseExceptionGroup):
            stack.extend(current.exceptions)
    return False


def redact_stream_token(text: str) -> str:
    """Mask the access token in any Nanit stream URL in ``text``."""
    text = _STREAM_TOKEN.sub(rf"\g<1>{_REDACTED}", text)
    text = _LOCAL_FLV_SECRET.sub(rf"\g<1>{_REDACTED}", text)
    text = redact_audio_url(text)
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
        # aiohttp's access log also passes the request line as a structured field.
        line = getattr(record, "first_request_line", None)
        if isinstance(line, str):
            record.first_request_line = redact_stream_token(line)
        # And logged request headers such as Referer, which may hold an audio URL.
        headers = getattr(record, "request_header", None)
        if isinstance(headers, dict):
            record.request_header = {
                name: redact_stream_token(value) if isinstance(value, str) else value
                for name, value in headers.items()
            }
        if record.exc_info and not record.exc_text:
            # Format the traceback now, so handlers reuse the redacted copy.
            record.exc_text = _FORMATTER.formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = redact_stream_token(record.exc_text)
        return True


class AudioUrlFilter(logging.Filter):
    """Rewrite log records so a Nanit audio URL never carries its query secret."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Mask audio URL query strings in the message, headers, and traceback."""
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
            redacted_line = redact_audio_url(line)
            if redacted_line != line:
                record.first_request_line = redacted_line
        headers = getattr(record, "request_header", None)
        if isinstance(headers, dict):
            redacted_headers = {
                name: redact_audio_url(value) if isinstance(value, str) else value
                for name, value in headers.items()
            }
            if redacted_headers != headers:
                record.request_header = redacted_headers
        if record.exc_info and not record.exc_text:
            if _exception_has_audio_url(record.exc_info[1]):
                exc_text = _FORMATTER.formatException(record.exc_info)
                record.exc_text = redact_audio_url(exc_text)
                record.exc_info = None
        elif record.exc_text:
            redacted_exc = redact_audio_url(record.exc_text)
            if redacted_exc != record.exc_text:
                record.exc_text = redacted_exc
                record.exc_info = None
            elif record.exc_info and _exception_has_audio_url(record.exc_info[1]):
                record.exc_info = None
        return True


class _AudioRedactingFormatter(logging.Formatter):
    """Wrap a handler's formatter so formatted output never carries an audio secret."""

    def __init__(self, wrapped: logging.Formatter | None) -> None:
        super().__init__()
        self._wrapped = wrapped

    def _delegate(self) -> logging.Formatter:
        return self._wrapped if self._wrapped is not None else _FORMATTER

    @override
    def format(self, record: logging.LogRecord) -> str:
        return redact_audio_url(self._delegate().format(record))

    @override
    def formatException(
        self,
        ei: tuple[type[BaseException], BaseException, TracebackType | None]
        | tuple[None, None, None],
    ) -> str:
        return redact_audio_url(self._delegate().formatException(ei))

    @override
    def formatStack(self, stack_info: str) -> str:
        return redact_audio_url(self._delegate().formatStack(stack_info))


def _wrap_handler(handler: logging.Handler) -> None:
    """Attach the audio filter and redacting formatter to ``handler`` once."""
    handler.addFilter(_AUDIO_FILTER)
    if not isinstance(handler.formatter, _AudioRedactingFormatter):
        handler.setFormatter(_AudioRedactingFormatter(handler.formatter))


# One shared instance per filter type: loggers and handlers ignore a filter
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
def async_mask_audio_urls_in_ban_log() -> None:
    """Mask audio URLs in the HTTP, player, and root log handlers.

    Not tied to an entry: the view stays until Home Assistant stops, and a
    player retrying its URL while the entry reloads is refused and logged.
    Attaching to the root logger's handlers also covers dynamic child loggers
    such as ``homeassistant.components.automation.<id>`` and
    ``homeassistant.components.script.<id>`` when a player action fails.
    """
    for handler in logging.getLogger().handlers:
        _wrap_handler(handler)
        listener = getattr(handler, "listener", None)
        listener_handlers = getattr(listener, "handlers", None)
        if isinstance(listener_handlers, (list, tuple)):
            for migrated in listener_handlers:
                if isinstance(migrated, logging.Handler):
                    _wrap_handler(migrated)
    for name in (
        BAN_LOGGER,
        HTTP_FILTER_LOGGER,
        ACCESS_LOGGER,
        HOMEASSISTANT_CORE_LOGGER,
        WEBSOCKET_CONNECTION_LOGGER,
        CAST_MEDIA_PLAYER_LOGGER,
        PYCHROMECAST_SOCKET_LOGGER,
        PYCHROMECAST_CONTROLLERS_LOGGER,
        SONOS_MEDIA_PLAYER_LOGGER,
        SOCO_SERVICES_LOGGER,
        SOCO_EVENTS_LOGGER,
        SOCO_EVENTS_BASE_LOGGER,
    ):
        logging.getLogger(name).addFilter(_AUDIO_FILTER)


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
