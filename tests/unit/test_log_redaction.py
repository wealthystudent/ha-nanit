"""Tests for masking the access token in Home Assistant's stream logs."""

from __future__ import annotations

import importlib
import logging
import logging.handlers
import sys
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import quote

import av
import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.script import Script
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from pytest_homeassistant_custom_component.common import MockConfigEntry

# camera.py imports turbojpeg, which the test environment does not install.
_ = sys.modules.setdefault("turbojpeg", MagicMock(TurboJPEG=MagicMock()))

from custom_components.nanit.camera import NanitCameraEntity
from custom_components.nanit.const import DOMAIN
from custom_components.nanit.log_redaction import (
    ACCESS_LOGGER,
    BAN_LOGGER,
    CAST_MEDIA_PLAYER_LOGGER,
    HOMEASSISTANT_CORE_LOGGER,
    HTTP_FILTER_LOGGER,
    PYCHROMECAST_CONTROLLERS_LOGGER,
    PYCHROMECAST_SOCKET_LOGGER,
    SOCO_EVENTS_BASE_LOGGER,
    SOCO_EVENTS_LOGGER,
    SOCO_SERVICES_LOGGER,
    SONOS_MEDIA_PLAYER_LOGGER,
    STREAM_LOGGERS,
    WEBSOCKET_CONNECTION_LOGGER,
    AudioUrlFilter,
    StreamTokenFilter,
    _AudioRedactingFormatter,
    async_attach_to_camera_stream,
    async_install_stream_token_filter,
    async_mask_audio_urls_in_ban_log,
    async_remove_stream_token_filter,
    redact_audio_url,
    redact_stream_token,
)

from .conftest import MOCK_EMAIL, mock_entry_data_v2
from .test_entities import _camera_state, _push_coordinator

# A made-up token with a JWT's shape (base64url segments joined by dots), like Nanit's.
TOKEN = "fakeHeaderAAAA1111.fakePayloadBBBB2222.fakeSignature-_CCCC3333"
URL = f"rtmps://media-secured.nanit.com/nanit/baby123.{TOKEN}"
MASKED = "rtmps://media-secured.nanit.com/nanit/baby123.***"


# Spelled out here rather than imported, so dropping a logger from the module's
# list fails a test instead of quietly dropping that logger's test case too.
EXPECTED_LOGGERS = (
    "homeassistant.components.stream",
    "homeassistant.components.go2rtc.server",
    "haffmpeg.core",
)
CAMERA = "camera.nursery"
CAMERA_STREAM_LOGGER = f"homeassistant.components.stream.stream.{CAMERA}"


def _filters_on(name: str) -> list[logging.Filter]:
    return [
        f
        for f in logging.getLogger(name).filters
        if isinstance(f, (StreamTokenFilter, AudioUrlFilter))
    ]


@pytest.fixture(autouse=True)
def _clean_loggers():
    """Loggers outlive each test's hass, so start and end every test without the filter."""

    def strip() -> None:
        for name in (
            *EXPECTED_LOGGERS,
            CAMERA_STREAM_LOGGER,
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
            for f in _filters_on(name):
                logging.getLogger(name).removeFilter(f)
        for handler in logging.getLogger().handlers:
            for f in list(handler.filters):
                if isinstance(f, AudioUrlFilter):
                    handler.removeFilter(f)
            if isinstance(handler.formatter, _AudioRedactingFormatter):
                handler.setFormatter(handler.formatter._wrapped)

    strip()
    yield
    strip()


def test_every_global_logger_is_covered() -> None:
    assert set(STREAM_LOGGERS) == set(EXPECTED_LOGGERS)


def test_go2rtc_still_relays_through_its_module_logger() -> None:
    """A rename in Home Assistant would silently stop the go2rtc redaction.

    The source is read rather than imported because the go2rtc module needs
    go2rtc_client, which the test environment does not install. The relay logs
    through the module-level logger, whose name is the module path.
    """
    components = Path(importlib.import_module("homeassistant.components").__path__[0])
    source = (components / "go2rtc" / "server.py").read_text()

    assert "_LOGGER = logging.getLogger(__name__)" in source
    assert "_LOGGER.log(loglevel, msg)" in source


def test_haffmpeg_still_logs_its_command_line_through_the_module_logger() -> None:
    """Stream stills run ffmpeg through ha-ffmpeg, which logs the input URL.

    If ha-ffmpeg moved that line to another logger, the filter would silently
    stop covering it.
    """
    source = Path(importlib.import_module("haffmpeg.core").__file__ or "").read_text()

    assert "_LOGGER = logging.getLogger(__name__)" in source
    assert '_LOGGER.debug("Start FFmpeg with %s", str(self._argv))' in source


def test_filter_redacts_an_ffmpeg_command_line(
    hass: HomeAssistant, token_filter: None, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="haffmpeg.core")
    argv = ["ffmpeg", "-rw_timeout", "10000000", "-i", URL, "-an", "-frames:v", "1"]
    argv += ["-c:v", "mjpeg", "-f", "image2pipe", "-"]

    logging.getLogger("haffmpeg.core").debug("Start FFmpeg with %s", str(argv))

    assert TOKEN not in caplog.text
    assert MASKED in caplog.text


@pytest.fixture
def token_filter(hass: HomeAssistant):
    async_install_stream_token_filter(hass, "entry")
    yield
    async_remove_stream_token_filter(hass, "entry")


@pytest.mark.parametrize(
    "message",
    [
        # stream/__init__.py, from the worker's redact_av_error_string()
        f"Error from stream worker: Error opening stream (HTTP_UNAUTHORIZED, Server returned "
        f"401 Unauthorized (authorization failed)) {URL}",
        f"Started stream: {URL}",
        f"Restarting stream worker in 10 seconds: {URL}",
        # go2rtc's own warning, as Home Assistant relays it
        f'12:00:01.000 WRN [streams] error="read: connection reset by peer" url={URL} '
        f"caller=internal/streams/producer.go:170",
    ],
)
def test_redact_masks_only_the_token(message: str) -> None:
    redacted = redact_stream_token(message)

    assert TOKEN not in redacted
    assert MASKED in redacted
    assert redacted == message.replace(URL, MASKED)


@pytest.mark.parametrize(
    ("url", "masked"),
    [
        (
            f"rtmps://MEDIA-SECURED.NANIT.COM/nanit/baby123.{TOKEN}",
            "rtmps://MEDIA-SECURED.NANIT.COM/nanit/baby123.***",
        ),
        (
            f"rtmps://media-secured.nanit.com:443/nanit/baby123.{TOKEN}",
            "rtmps://media-secured.nanit.com:443/nanit/baby123.***",
        ),
        (
            f"rtmps%3A%2F%2Fmedia-secured.nanit.com%2Fnanit%2Fbaby123.{TOKEN}",
            "rtmps%3A%2F%2Fmedia-secured.nanit.com%2Fnanit%2Fbaby123.***",
        ),
    ],
)
def test_redact_handles_other_url_spellings(url: str, masked: str) -> None:
    assert redact_stream_token(f"Error opening input: {url}") == f"Error opening input: {masked}"


def _quoted(text: str, *, times: int) -> str:
    for _ in range(times):
        text = quote(text, safe="")
    return text


@pytest.mark.parametrize(
    "url",
    [
        f"http://ha.local/page?next=/api/nanit/audio/camera.nursery?token={TOKEN}",
        f"http://ha.local/page?next=%2Fapi%2Fnanit%2Faudio%2Fcamera.nursery%3Ftoken%3D{TOKEN}",
        f"http://ha.local/page?next=%2Fapi%2Fnanit%2F%2561udio%2Fcamera.nursery%3Ftoken%3D{TOKEN}",
        "http://ha.local/page?next="
        + _quoted(f"/api/nanit/audio/camera.nursery?token={TOKEN}", times=3),
    ],
)
def test_redact_masks_an_audio_url_inside_another_query(url: str) -> None:
    redacted = redact_stream_token(f'"GET /x HTTP/1.1" 200 5 "{url}" "speaker"')
    assert TOKEN not in redacted
    assert '"http://ha.local/page?***" "speaker"' in redacted


def test_redact_leaves_deeply_encoded_unrelated_queries_alone() -> None:
    url = "http://ha.local/page?next=" + _quoted(f"/other/path?token={TOKEN}", times=5)
    line = f'"GET /x HTTP/1.1" 200 5 "{url}" "speaker"'
    assert redact_audio_url(line) == line
    assert redact_stream_token(line) == line


@pytest.mark.parametrize(
    ("encoded", "expected_prefix"),
    [
        (
            _quoted(f"http://ha.local:8123/api/nanit/audio/{CAMERA}?authSig={TOKEN}", times=1),
            _quoted(f"http://ha.local:8123/api/nanit/audio/{CAMERA}?", times=1),
        ),
        (
            _quoted(f"/api/nanit/audio/{CAMERA}?token={TOKEN}", times=2),
            _quoted(f"/api/nanit/audio/{CAMERA}?", times=2),
        ),
    ],
)
def test_redact_masks_standalone_percent_encoded_audio_urls(
    encoded: str, expected_prefix: str
) -> None:
    redacted = redact_audio_url(f"Failed to load {encoded}")
    assert TOKEN not in redacted
    assert redacted == f"Failed to load {expected_prefix}***"


def test_redact_leaves_standalone_percent_encoded_unrelated_urls_alone() -> None:
    encoded = _quoted(f"http://example.com/other/path?token={TOKEN}", times=1)
    line = f"Failed to load {encoded}"
    assert redact_audio_url(line) == line


def test_audio_filter_skips_traceback_formatting_for_unrelated_exceptions(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async_mask_audio_urls_in_ban_log()
    with patch(
        "custom_components.nanit.log_redaction._FORMATTER.formatException",
        side_effect=AssertionError("formatException should not run for unrelated errors"),
    ):
        try:
            raise ValueError("unrelated boom")
        except ValueError:
            logging.getLogger("homeassistant.components.automation.other").exception(
                "Action failed"
            )
    assert "Action failed" in caplog.text


def test_audio_filter_handles_broken_exception_str(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async_mask_audio_urls_in_ban_log()

    class BrokenStrError(Exception):
        def __str__(self) -> str:
            raise RuntimeError("str failed")

    try:
        raise BrokenStrError
    except BrokenStrError:
        logging.getLogger("homeassistant.components.automation.other").exception(
            "Broken error logged"
        )
    assert "Broken error logged" in caplog.text


def test_audio_filter_redacts_audio_url_in_exception_notes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async_mask_audio_urls_in_ban_log()
    signed = f"http://ha.local:8123/api/nanit/audio/{CAMERA}?authSig={TOKEN}"
    try:
        err = HomeAssistantError("Playback failed")
        err.add_note(f"Target URL: {signed}")
        raise err
    except HomeAssistantError:
        logging.getLogger("homeassistant.components.automation.nursery_audio").exception(
            "Action failed"
        )
    assert TOKEN not in caplog.text
    assert f"http://ha.local:8123/api/nanit/audio/{CAMERA}?***" in caplog.text


def test_audio_filter_handles_tuple_and_raising_exception_notes(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async_mask_audio_urls_in_ban_log()
    signed = f"http://ha.local:8123/api/nanit/audio/{CAMERA}?authSig={TOKEN}"

    class TupleNotesError(Exception):
        __notes__ = (f"Tuple note: {signed}",)

    class StringNotesError(Exception):
        __notes__ = f"String note: {signed}"

    class ReprOnlyNoteError(RuntimeError):
        def __str__(self) -> str:
            return "notes failed"

        def __repr__(self) -> str:
            return f"ReprOnlyNoteError({signed!r})"

    class RaisingNotesError(Exception):
        @property
        def __notes__(self) -> list[str]:
            raise ReprOnlyNoteError(signed)

    try:
        raise TupleNotesError("Playback failed")
    except TupleNotesError:
        logging.getLogger("homeassistant.components.automation.nursery_audio").exception(
            "Tuple note failed"
        )
    assert TOKEN not in caplog.text
    assert f"http://ha.local:8123/api/nanit/audio/{CAMERA}?***" in caplog.text

    caplog.clear()
    try:
        raise StringNotesError("Playback failed")
    except StringNotesError:
        logging.getLogger("homeassistant.components.automation.nursery_audio").exception(
            "String note failed"
        )
    assert TOKEN not in caplog.text
    assert f"http://ha.local:8123/api/nanit/audio/{CAMERA}?***" in caplog.text

    caplog.clear()
    try:
        raise RaisingNotesError("Other error")
    except RaisingNotesError:
        logging.getLogger("homeassistant.components.automation.other").exception(
            "Raising notes logged"
        )
    assert "Raising notes logged" in caplog.text
    assert TOKEN not in caplog.text
    assert f"http://ha.local:8123/api/nanit/audio/{CAMERA}?***" in caplog.text


def test_audio_formatter_redacts_source_line_url_in_traceback(
    tmp_path: Path,
) -> None:
    """A URL only in a traceback's source line is still masked at format time."""
    from queue import SimpleQueue

    signed = f"http://ha.local:8123/api/nanit/audio/{CAMERA}?authSig={TOKEN}"
    script = tmp_path / "leaky_source.py"
    script.write_text(f"def boom():\n    raise ValueError('opaque')  # {signed}\n")

    queue: SimpleQueue[logging.LogRecord] = SimpleQueue()
    q_handler = logging.handlers.QueueHandler(queue)
    root = logging.getLogger()
    root.addHandler(q_handler)
    try:
        async_mask_audio_urls_in_ban_log()
        namespace: dict[str, Any] = {}
        exec(compile(script.read_text(), str(script), "exec"), namespace)
        try:
            namespace["boom"]()
        except ValueError:
            logging.getLogger("homeassistant.components.automation.source_line").exception(
                "Source line boom"
            )
    finally:
        root.removeHandler(q_handler)

    record = queue.get_nowait()
    assert TOKEN not in record.msg
    assert f"http://ha.local:8123/api/nanit/audio/{CAMERA}?***" in record.msg


def test_audio_filter_clears_exc_info_and_keeps_redacted_exc_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Clearing exc_info stops downstream handlers from reading the raw exception."""
    async_mask_audio_urls_in_ban_log()
    signed = f"http://ha.local:8123/api/nanit/audio/{CAMERA}?authSig={TOKEN}"
    try:
        raise RuntimeError(f"Failed to cast media {signed}")
    except RuntimeError:
        logging.getLogger("homeassistant.components.automation.nursery_audio").exception(
            "Unexpected playback failure"
        )

    assert TOKEN not in caplog.text
    assert f"http://ha.local:8123/api/nanit/audio/{CAMERA}?***" in caplog.text
    record = caplog.records[-1]
    assert record.exc_info is None
    assert record.exc_text is not None
    assert TOKEN not in record.exc_text
    assert f"http://ha.local:8123/api/nanit/audio/{CAMERA}?***" in record.exc_text


async def test_audio_log_redaction_covers_cast_failure_in_automation_action(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    async_mask_audio_urls_in_ban_log()
    signed = f"http://ha.local:8123/api/nanit/audio/{CAMERA}?authSig={TOKEN}"

    async def fail_cast(call: ServiceCall) -> None:
        raise HomeAssistantError(
            f"Failed to cast media {signed} from internal_url (http://ha.local:8123)."
        )

    hass.services.async_register("media_player", "play_media", fail_cast)

    for domain, logger_name in (
        ("automation", "homeassistant.components.automation.nursery_audio"),
        ("script", "homeassistant.components.script.nursery_audio"),
    ):
        caplog.clear()
        caplog.set_level(logging.ERROR, logger=logger_name)
        script = Script(
            hass,
            [
                {
                    "action": "media_player.play_media",
                    "target": {"entity_id": "media_player.bedroom_speaker"},
                    "data": {
                        "media_content_id": f"/api/nanit/audio/{CAMERA}",
                        "media_content_type": "audio/aac",
                    },
                }
            ],
            "Nursery audio",
            domain,
            logger=logging.getLogger(logger_name),
        )
        with pytest.raises(HomeAssistantError):
            await script.async_run(context=None)

        assert TOKEN not in caplog.text
        assert f"http://ha.local:8123/api/nanit/audio/{CAMERA}?***" in caplog.text
        assert all(record.exc_info is None for record in caplog.records)


def test_audio_log_redaction_covers_cast_and_sonos_players(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async_mask_audio_urls_in_ban_log()
    signed = f"http://ha.local:8123/api/nanit/audio/{CAMERA}?authSig={TOKEN}"
    for name in (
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
        caplog.set_level(logging.DEBUG, logger=name)

    logging.getLogger(HOMEASSISTANT_CORE_LOGGER).debug(
        "Bus:Handling <Event state_changed[L]: entity_id=media_player.bedroom_speaker, "
        "new_state=<state media_player.bedroom_speaker=playing; media_content_id=%s, "
        "media_content_type=audio/aac>>",
        signed,
    )
    logging.getLogger(WEBSOCKET_CONNECTION_LOGGER).debug(
        'Sending {"id":1,"type":"event","event":{"a":{"media_player.bedroom_speaker":'
        '{"+":{"a":{"media_content_id":"%s"}}}}}}',
        signed,
    )

    logging.getLogger(CAST_MEDIA_PLAYER_LOGGER).debug(
        "[%s %s] Playing %s with default_media_receiver",
        "media_player.bedroom_speaker",
        "Bedroom",
        {"media_id": signed, "media_type": "audio/aac"},
    )
    logging.getLogger(PYCHROMECAST_SOCKET_LOGGER).debug(
        'Sending: Message {"type":"LOAD","media":{"contentId":"%s","contentType":"audio/aac"}}',
        signed,
    )
    logging.getLogger(PYCHROMECAST_CONTROLLERS_LOGGER).debug(
        "Media:Updated status <MediaStatus {'content_id': '%s', 'content_type': 'audio/aac'}>",
        signed,
    )
    logging.getLogger(SONOS_MEDIA_PLAYER_LOGGER).debug(
        "_play_media media_type %s media_id %s", "music", signed
    )
    logging.getLogger(SOCO_SERVICES_LOGGER).debug(
        "Sending %s %s",
        "SetAVTransportURI",
        [("InstanceID", 0), ("CurrentURI", signed), ("CurrentURIMetaData", "")],
    )
    logging.getLogger(SOCO_SERVICES_LOGGER).debug(
        "Sending <CurrentURI>%s</CurrentURI>",
        signed,
    )
    logging.getLogger(SOCO_EVENTS_LOGGER).debug(
        "Event content: <LastChange>&lt;CurrentTrackURI val=&quot;%s&quot;/&gt;</LastChange>",
        signed,
    )

    assert TOKEN not in caplog.text
    assert f"media_content_id=http://ha.local:8123/api/nanit/audio/{CAMERA}?***," in caplog.text
    assert f'"media_content_id":"http://ha.local:8123/api/nanit/audio/{CAMERA}?***' in caplog.text
    assert f"'http://ha.local:8123/api/nanit/audio/{CAMERA}?***'," in caplog.text
    assert f"media_id http://ha.local:8123/api/nanit/audio/{CAMERA}?***" in caplog.text
    assert f"'http://ha.local:8123/api/nanit/audio/{CAMERA}?***')," in caplog.text
    assert f"<CurrentURI>http://ha.local:8123/api/nanit/audio/{CAMERA}?***" in caplog.text
    assert f"val=&quot;http://ha.local:8123/api/nanit/audio/{CAMERA}?***" in caplog.text


def test_redact_leaves_other_text_alone() -> None:
    message = "Error from stream worker: rtsp://192.168.1.10/live timed out"
    assert redact_stream_token(message) == message


@pytest.mark.parametrize("logger_name", EXPECTED_LOGGERS)
def test_filter_redacts_records_on_each_stream_logger(
    hass: HomeAssistant,
    token_filter: None,
    caplog: pytest.LogCaptureFixture,
    logger_name: str,
) -> None:
    caplog.set_level(logging.DEBUG, logger=logger_name)

    logging.getLogger(logger_name).warning("Error from stream worker: %s", URL)

    assert TOKEN not in caplog.text
    assert MASKED in caplog.text


def test_filter_redacts_the_traceback(
    hass: HomeAssistant, token_filter: None, caplog: pytest.LogCaptureFixture
) -> None:
    try:
        raise OSError(f"Error opening input: {URL}")
    except OSError:
        logging.getLogger("homeassistant.components.stream").exception("Stream failed")

    assert TOKEN not in caplog.text
    assert MASKED in caplog.text
    assert "OSError" in caplog.text


def test_filter_leaves_unrelated_records_untouched(
    hass: HomeAssistant, token_filter: None, caplog: pytest.LogCaptureFixture
) -> None:
    logger = logging.getLogger("homeassistant.components.stream")
    with caplog.at_level(logging.DEBUG, logger="homeassistant.components.stream"):
        logger.debug("Stream %s idle for %d seconds", "camera.front", 30)

    record = caplog.records[-1]
    assert record.msg == "Stream %s idle for %d seconds"
    assert record.args == ("camera.front", 30)


def test_filter_is_shared_and_removed_with_the_last_entry(hass: HomeAssistant) -> None:
    async_install_stream_token_filter(hass, "one")
    async_install_stream_token_filter(hass, "two")
    for name in EXPECTED_LOGGERS:
        assert len(_filters_on(name)) == 1

    async_remove_stream_token_filter(hass, "one")
    for name in EXPECTED_LOGGERS:
        assert len(_filters_on(name)) == 1

    async_remove_stream_token_filter(hass, "two")
    for name in EXPECTED_LOGGERS:
        assert _filters_on(name) == []


async def test_setup_installs_and_unload_removes_the_filter(
    hass: HomeAssistant, mock_nanit_client
) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN, data=mock_entry_data_v2(), version=2, unique_id=MOCK_EMAIL
    )
    entry.add_to_hass(hass)
    with patch.object(
        hass.config_entries, "async_forward_entry_setups", AsyncMock(return_value=True)
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    for name in EXPECTED_LOGGERS:
        assert len(_filters_on(name)) == 1

    with patch.object(hass.config_entries, "async_unload_platforms", AsyncMock(return_value=True)):
        assert await hass.config_entries.async_unload(entry.entry_id)

    for name in EXPECTED_LOGGERS:
        assert _filters_on(name) == []


async def _fail_a_real_stream(hass: HomeAssistant) -> None:
    """Run Home Assistant's own stream worker into a 401 on a Nanit URL."""
    from homeassistant.components.camera import DynamicStreamSettings
    from homeassistant.components.stream import create_stream
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "stream", {})
    with (
        patch("homeassistant.components.stream.KeyFrameConverter"),
        patch("homeassistant.components.stream._should_retry", return_value=False),
        patch("av.open", side_effect=av.FFmpegError(1, "Server returned 401 Unauthorized", URL)),
    ):
        stream = create_stream(hass, URL, {}, DynamicStreamSettings(), stream_label=CAMERA)
        await stream.start()
        assert stream._thread is not None
        await hass.async_add_executor_job(stream._thread.join, 10)


async def test_real_stream_error_leaks_the_token_without_the_filter(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Control: proves the next test drives the path that actually leaks."""
    await _fail_a_real_stream(hass)

    assert "Error from stream worker" in caplog.text
    assert TOKEN in caplog.text


async def test_real_stream_error_is_masked_on_the_camera_stream_logger(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    async_attach_to_camera_stream(CAMERA)

    await _fail_a_real_stream(hass)

    assert "Error from stream worker" in caplog.text
    assert TOKEN not in caplog.text
    assert MASKED in caplog.text


async def test_camera_entity_keeps_filtering_its_stream_logger_after_removal(
    hass: HomeAssistant,
) -> None:
    coordinator = _push_coordinator(_camera_state(sleep_mode=False))
    entity = NanitCameraEntity(coordinator, MagicMock(uid="cam_1"))
    entity.hass = hass
    entity.entity_id = CAMERA

    with patch.object(CoordinatorEntity, "async_added_to_hass", AsyncMock()):
        await entity.async_added_to_hass()
    assert len(_filters_on(CAMERA_STREAM_LOGGER)) == 1

    with patch.object(CoordinatorEntity, "async_will_remove_from_hass", AsyncMock()):
        await entity.async_will_remove_from_hass()
    assert len(_filters_on(CAMERA_STREAM_LOGGER)) == 1

    # A reload adds the same entity_id again.
    with patch.object(CoordinatorEntity, "async_added_to_hass", AsyncMock()):
        await entity.async_added_to_hass()
    assert len(_filters_on(CAMERA_STREAM_LOGGER)) == 1


async def test_removed_camera_masks_the_token_as_its_preloaded_stream_stops(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    """Removal ends a preloaded worker, which logs its source after the entity is gone."""
    from homeassistant.components.camera import DynamicStreamSettings
    from homeassistant.components.stream import create_stream
    from homeassistant.setup import async_setup_component

    assert await async_setup_component(hass, "stream", {})
    coordinator = _push_coordinator(_camera_state(sleep_mode=False))
    entity = NanitCameraEntity(coordinator, MagicMock(uid="cam_1"))
    entity.hass = hass
    entity.entity_id = CAMERA
    with patch.object(CoordinatorEntity, "async_added_to_hass", AsyncMock()):
        await entity.async_added_to_hass()
    caplog.set_level(logging.DEBUG, logger=CAMERA_STREAM_LOGGER)

    def healthy_worker(*args: Any) -> None:
        quit_event = args[-1]
        for _ in range(1000):
            if quit_event.is_set():
                return
            time.sleep(0.01)

    with (
        patch("homeassistant.components.stream.worker.stream_worker", healthy_worker),
        patch("homeassistant.components.stream.KeyFrameConverter"),
    ):
        stream = create_stream(
            hass, URL, {}, DynamicStreamSettings(preload_stream=True), stream_label=CAMERA
        )
        await stream.start()
        thread = stream._thread
        assert thread is not None
        entity.stream = stream
        caplog.clear()
        with patch.object(CoordinatorEntity, "async_will_remove_from_hass", AsyncMock()):
            await entity.async_will_remove_from_hass()
        await hass.async_block_till_done()
        await hass.async_add_executor_job(thread.join, 10)

    assert not thread.is_alive()
    assert TOKEN not in caplog.text
    assert MASKED in caplog.text
