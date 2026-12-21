"""Tests for the audio only endpoint (#178)."""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import socket
import sys
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from aiohttp.http_writer import StreamWriter
from aiohttp.web_protocol import RequestHandler
from yarl import URL

# Camera imports pull in turbojpeg; stub it like test_entities.py does.
_ = sys.modules.setdefault("turbojpeg", MagicMock(TurboJPEG=MagicMock()))

import av
from homeassistant.components.camera.const import DATA_COMPONENT
from homeassistant.components.media_player.browse_media import async_process_play_media_url
from homeassistant.core import HomeAssistant
from homeassistant.setup import async_setup_component

from aionanit.local_stream import StreamChannel, Tag
from aionanit.local_stream import channel as channel_module
from aionanit.local_stream.flv import TAG_AUDIO, TAG_VIDEO
from custom_components.nanit.audio import (
    SEND_BUFFER,
    NanitAudioView,
    _limit_send_buffer,
    adts_frame,
    adts_header,
    async_register_audio_view,
)
from custom_components.nanit.camera import NanitCameraEntity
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
    WEBSOCKET_CONNECTION_LOGGER,
    AudioUrlFilter,
    StreamTokenFilter,
    _AudioRedactingFormatter,
    async_install_stream_token_filter,
    async_remove_stream_token_filter,
)

from .test_local_stream import _camera_state, _entity, _entry, _local_entry

ASC_LC_16K_MONO = bytes.fromhex("1408")


def _channel(entity: NanitCameraEntity) -> StreamChannel:
    assert entity._local is not None
    return entity._local.channel


def _aac_tags(count: int = 20) -> tuple[Tag, list[Tag]]:
    """Encode a tone and return its FLV sequence header and raw frame tags."""
    codec = av.CodecContext.create("aac", "w")
    codec.sample_rate = 16000
    codec.layout = "mono"
    codec.format = "fltp"
    codec.open()
    packets: list[bytes] = []
    pts = 0
    while len(packets) < count:
        frame = av.AudioFrame(format="fltp", layout="mono", samples=1024)
        frame.sample_rate = 16000
        frame.pts = pts
        pts += 1024
        frame.planes[0].update(b"\x00\x00\x80\x3e" * 1024)
        packets.extend(bytes(p) for p in codec.encode(frame))
    assert codec.extradata is not None
    header = Tag(TAG_AUDIO, 0, b"\xaf\x00" + bytes(codec.extradata))
    frames = [Tag(TAG_AUDIO, 64 * i, b"\xaf\x01" + p) for i, p in enumerate(packets[:count])]
    return header, frames


def _decoded_samples(data: bytes) -> int:
    with av.open(io.BytesIO(data), format="adts") as container:
        stream = container.streams.audio[0]
        assert stream.codec_context.sample_rate == 16000
        return sum(frame.samples for frame in container.decode(stream))


def test_adts_header_fields() -> None:
    header = adts_header(ASC_LC_16K_MONO, 100)
    assert header is not None
    assert header[:2] == b"\xff\xf1"
    assert header[2] >> 6 == 1  # AAC LC
    assert (header[2] >> 2) & 0x0F == 8  # 16 kHz
    assert ((header[2] & 1) << 2) | (header[3] >> 6) == 1  # mono
    size = ((header[3] & 0x03) << 11) | (header[4] << 3) | (header[5] >> 5)
    assert size == 107


@pytest.mark.parametrize(
    "config",
    [
        b"",
        b"\x14",
        bytes.fromhex("2b08"),
        bytes.fromhex("1688"),
        bytes.fromhex("1400"),
        bytes.fromhex("140c"),
        bytes.fromhex("1409"),
    ],
    ids=[
        "empty",
        "short",
        "sbr_object",
        "explicit_rate",
        "pce_channels",
        "960_frames",
        "extension_flag",
    ],
)
def test_adts_header_rejects_what_adts_cannot_carry(config: bytes) -> None:
    assert adts_header(config, 100) is None


def test_adts_header_rejects_oversized_frames() -> None:
    assert adts_header(ASC_LC_16K_MONO, 0x1FFF) is None


def test_adts_frame_skips_headers_other_codecs_and_missing_config() -> None:
    config = Tag(TAG_AUDIO, 0, b"\xaf\x00" + ASC_LC_16K_MONO)
    assert adts_frame(None, Tag(TAG_AUDIO, 0, b"\xaf\x01\x01")) is None
    assert adts_frame(config, config) is None
    assert adts_frame(config, Tag(TAG_AUDIO, 0, b"\x2f\x01\x01")) is None  # MP3
    assert adts_frame(config, Tag(TAG_AUDIO, 0, b"\xaf\x01")) is None


def test_adts_output_decodes() -> None:
    header, frames = _aac_tags()
    data = b"".join(f for t in frames if (f := adts_frame(header, t)) is not None)
    assert _decoded_samples(data) >= 1024 * (len(frames) - 2)


@pytest.fixture
async def view_entity(hass: HomeAssistant) -> Any:
    assert await async_setup_component(hass, "http", {})
    local = _local_entry(hass, _entry(hass)).camera("cam_1")
    assert local is not None
    entity, _camera = _entity(hass, local)
    entity.entity_id = "camera.nursery"
    entity.async_update_token()
    component = MagicMock()
    component.get_entity = lambda entity_id: entity if entity_id == entity.entity_id else None
    hass.data[DATA_COMPONENT] = component
    async_register_audio_view(hass)
    async_register_audio_view(hass)  # once per run
    yield entity
    entity._cancel_stream_timers()
    entity._cancel_local_idle_stop()
    local.owner.cancel_timers()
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
        logger = logging.getLogger(name)
        for log_filter in list(logger.filters):
            if isinstance(log_filter, (StreamTokenFilter, AudioUrlFilter)):
                logger.removeFilter(log_filter)
    for handler in logging.getLogger().handlers:
        for log_filter in list(handler.filters):
            if isinstance(log_filter, AudioUrlFilter):
                handler.removeFilter(log_filter)
        if isinstance(handler.formatter, _AudioRedactingFormatter):
            handler.setFormatter(handler.formatter._wrapped)


def _publish_on_start(entity: NanitCameraEntity) -> None:
    channel = _channel(entity)

    async def start() -> bool:
        channel.publish_started(1, "192.168.1.20", lambda: None)
        return True

    channel.start_callback = start


def _feed_once_subscribed(channel: StreamChannel, tags: list[Tag]) -> asyncio.Task[None]:
    """Push ``tags`` once the view subscribed, then end the push once drained."""

    async def feed() -> None:
        while not channel.consumer_count:
            await asyncio.sleep(0)
        for tag in tags:
            channel.tag_received(1, tag)
            while any(sub._queue for sub in channel._subscribers):
                await asyncio.sleep(0)
        if tags:
            # Let the view prepare and write the last dequeued frame before closing.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        channel.close_subscribers()

    return asyncio.create_task(feed())


async def test_audio_streams_adts_from_the_local_push(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)
    _publish_on_start(view_entity)
    header, frames = _aac_tags()
    client = await hass_client()
    video = Tag(TAG_VIDEO, 0, b"\x17\x01\x00\x00\x00video")
    feed = _feed_once_subscribed(channel, [header, video, *frames])
    send_buffers: list[int] = []

    def limit(transport: Any) -> None:
        _limit_send_buffer(transport)
        assert transport.get_write_buffer_limits()[1] <= SEND_BUFFER
        sock = transport.get_extra_info("socket")
        send_buffers.append(sock.getsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF))

    with patch("custom_components.nanit.audio._limit_send_buffer", side_effect=limit):
        response = await client.get("/api/nanit/audio/camera.nursery")
    assert response.status == 200
    assert response.headers["Connection"] == "close"
    # Linux doubles the value for its bookkeeping.
    assert send_buffers
    assert send_buffers[0] <= 2 * SEND_BUFFER
    assert response.headers["Content-Type"] == "audio/aac"
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["X-Frame-Options"] == "DENY"
    data = await response.read()
    await feed

    assert b"video" not in data
    assert _decoded_samples(data) >= 1024 * (len(frames) - 2)
    await hass.async_block_till_done()
    assert channel.consumer_count == 0


async def test_audio_accepts_the_camera_token(
    hass: HomeAssistant, hass_client_no_auth: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)
    _publish_on_start(view_entity)
    client = await hass_client_no_auth()

    denied = await client.get("/api/nanit/audio/camera.nursery", params={"token": "nope"})
    assert denied.status in (401, 403)
    assert channel.publish_count == 0

    header, frames = _aac_tags(2)
    feed = _feed_once_subscribed(channel, [header, *frames])
    token = view_entity.access_tokens[-1]
    response = await client.get("/api/nanit/audio/camera.nursery", params={"token": token})
    assert response.status == 200
    assert await response.read()
    await feed


async def test_audio_refused_url_is_logged_without_its_token(
    hass: HomeAssistant,
    hass_client_no_auth: Any,
    view_entity: NanitCameraEntity,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The last entry unloading leaves the audio view, and its masking, in place.
    async_install_stream_token_filter(hass, "entry")
    async_remove_stream_token_filter(hass, "entry")
    token = view_entity.access_tokens[-1]
    client = await hass_client_no_auth()
    # A renamed camera or reload retry without Authorization gets 403, not a ban.
    stale = await client.get(f"/api/nanit/audio/camera.renamed?token={token}")
    assert stale.status == 403
    assert not [r for r in caplog.records if r.name == BAN_LOGGER]
    # A refused Bearer request is logged by http.ban, with the query masked.
    headers = {"Authorization": "Bearer invalid"}
    for url in (
        f"/api/nanit/audio/camera.renamed?x=it's&token={token}",
        f"/api/nanit/audio/camera.it's?token={token}",
        f"/api/nanit/%61udio/camera.encoded?token={token}",
    ):
        response = await client.get(URL(url, encoded=True), headers=headers)
        assert response.status == 401
    logged = " ".join(r.getMessage() for r in caplog.records if r.name == BAN_LOGGER)
    assert "/api/nanit/audio/camera.renamed?***" in logged
    assert "/api/nanit/audio/camera.it's?***" in logged
    assert "/api/nanit/%61udio/camera.encoded?***" in logged
    assert token not in logged


async def test_audio_filtered_url_is_logged_without_its_token(
    hass: HomeAssistant,
    hass_client_no_auth: Any,
    view_entity: NanitCameraEntity,
    caplog: pytest.LogCaptureFixture,
) -> None:
    token = view_entity.access_tokens[-1]
    client = await hass_client_no_auth()
    response = await client.get(
        URL(f"/api/nanit/audio/camera.nursery?x=%3Cscript%3E&token={token}", encoded=True)
    )
    assert response.status == 400
    logged = " ".join(r.getMessage() for r in caplog.records if r.name == HTTP_FILTER_LOGGER)
    assert "/api/nanit/audio/camera.nursery?***" in logged
    assert token not in logged


async def test_audio_head_does_not_start_the_camera(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)
    _publish_on_start(view_entity)
    client = await hass_client()
    response = await client.head("/api/nanit/audio/camera.nursery")
    assert response.status == 405
    assert channel.publish_count == 0


async def test_audio_is_unavailable_after_a_fallback_during_the_start(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)
    local = view_entity._local
    assert local is not None
    _publish_on_start(view_entity)
    header, frames = _aac_tags(2)

    async def feed() -> None:
        while not channel.consumer_count:
            await asyncio.sleep(0)
        local.start_cooldown("test")
        for tag in (header, *frames):
            channel.tag_received(1, tag)

    task = asyncio.create_task(feed())
    client = await hass_client()
    response = await client.get("/api/nanit/audio/camera.nursery")
    await task
    assert response.status == 503
    await hass.async_block_till_done()
    assert channel.consumer_count == 0


async def test_audio_without_usable_aac_is_unavailable(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)
    _publish_on_start(view_entity)
    client = await hass_client()
    feed = _feed_once_subscribed(channel, [])
    with patch("custom_components.nanit.audio.FIRST_FRAME_WAIT", 0.01):
        # The push ends without audio...
        response = await client.get("/api/nanit/audio/camera.nursery")
        assert response.status == 503
        await feed
        # ...or carries only video.
        channel.publish_started(2, "192.168.1.20", lambda: None)
        channel.tag_received(2, Tag(TAG_VIDEO, 0, b"\x17\x01\x00\x00\x00video"))
        response = await client.get("/api/nanit/audio/camera.nursery")
        assert response.status == 503
    await hass.async_block_till_done()
    assert channel.consumer_count == 0


async def test_audio_unknown_entity_is_not_found(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    client = await hass_client()
    response = await client.get("/api/nanit/audio/camera.other")
    assert response.status == 404


async def test_audio_needs_a_nanit_camera(
    hass: HomeAssistant,
    hass_client: Any,
    hass_client_no_auth: Any,
    view_entity: NanitCameraEntity,
) -> None:
    on_other = MagicMock(spec=["is_on", "access_tokens"], is_on=True, access_tokens=["other_tok"])
    off_other = MagicMock(spec=["is_on", "access_tokens"], is_on=False, access_tokens=["off_tok"])
    entities = {"camera.on": on_other, "camera.off": off_other}
    view = NanitAudioView(MagicMock(get_entity=entities.get))
    view.url = "/api/nanit/audio_other/{entity_id}"
    view.name = "api:nanit:audio_other"
    hass.http.register_view(view)
    client = await hass_client()
    assert (await client.get("/api/nanit/audio_other/camera.on")).status == 404
    assert (await client.get("/api/nanit/audio_other/camera.off")).status == 404
    no_auth = await hass_client_no_auth()
    assert (
        await no_auth.get("/api/nanit/audio_other/camera.off", params={"token": "off_tok"})
    ).status == 403
    assert (
        await no_auth.get(
            "/api/nanit/audio_other/camera.off",
            params={"token": "off_tok"},
            headers={"Authorization": "Bearer invalid"},
        )
    ).status == 401


async def test_audio_is_unavailable_off_the_local_route(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    local = view_entity._local
    assert local is not None
    local.start_cooldown("test")
    client = await hass_client()
    response = await client.get("/api/nanit/audio/camera.nursery")
    assert response.status == 503
    assert local.channel.consumer_count == 0


async def test_audio_is_unavailable_when_the_push_does_not_start(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)

    async def start() -> bool:
        return False

    channel.start_callback = start
    client = await hass_client()
    response = await client.get("/api/nanit/audio/camera.nursery")
    assert response.status == 503
    assert channel.consumer_count == 0


async def test_audio_stops_when_local_streaming_pauses_mid_stream(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)
    local = view_entity._local
    assert local is not None
    _publish_on_start(view_entity)
    header, frames = _aac_tags(2)
    first_sent = asyncio.Event()

    async def feed() -> None:
        while not channel.consumer_count:
            await asyncio.sleep(0)
        channel.tag_received(1, header)
        channel.tag_received(1, frames[0])
        await first_sent.wait()
        local.owner.record_strike("192.168.1.10")
        local.owner.record_strike("192.168.1.10")
        assert local.owner.paused
        # No further tags arrive: the pause itself must wake and end the listener.

    task = asyncio.create_task(feed())
    client = await hass_client()
    async with client.get("/api/nanit/audio/camera.nursery") as response:
        assert response.status == 200
        first = await response.content.readany()
        assert first == adts_frame(header, frames[0])
        first_sent.set()
        async with asyncio.timeout(2):
            rest = await response.read()
    await task
    assert rest == b""
    await hass.async_block_till_done()
    assert channel.consumer_count == 0


async def test_audio_skips_stale_gop_frames_after_aac_config_change(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)
    channel.publish_started(1, "192.168.1.20", lambda: None)
    old_header = Tag(TAG_AUDIO, 0, b"\xaf\x00" + ASC_LC_16K_MONO)
    old_frame = Tag(TAG_AUDIO, 20, b"\xaf\x01stale")
    new_header = Tag(TAG_AUDIO, 40, b"\xaf\x00" + bytes.fromhex("1190"))  # AAC-LC 48 kHz stereo
    new_frame = Tag(TAG_AUDIO, 60, b"\xaf\x01fresh")
    channel.tag_received(1, old_header)
    channel.tag_received(1, Tag(TAG_VIDEO, 0, b"\x17\x01\x00\x00\x00keyframe"))
    channel.tag_received(1, old_frame)
    channel.tag_received(1, new_header)

    feed = _feed_once_subscribed(channel, [new_frame])
    client = await hass_client()
    response = await client.get("/api/nanit/audio/camera.nursery")
    assert response.status == 200
    data = await response.read()
    await feed
    assert data == adts_frame(new_header, new_frame)
    assert b"stale" not in data


async def test_audio_keeps_playing_through_a_stream_reset(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)
    _publish_on_start(view_entity)
    header, frames = _aac_tags(4)
    first_sent = asyncio.Event()

    async def feed() -> None:
        while not channel.consumer_count:
            await asyncio.sleep(0)
        video = channel.subscribe()
        channel.tag_received(1, header)
        channel.tag_received(1, frames[0])
        await first_sent.wait()
        keepalive = view_entity._cancel_stream_keepalive_timer
        assert keepalive is not None
        await view_entity.async_reset_stream()
        # The card's reset sends video readers back, and leaves the sound.
        assert video.closed
        assert channel.consumer_count == 1
        # With only the sound left, resets keep its keepalive's deadline.
        await view_entity.async_reset_stream()
        assert channel.consumer_count == 1
        assert view_entity._cancel_stream_keepalive_timer is keepalive
        for frame in frames[1:]:
            channel.tag_received(1, frame)
        while any(sub._queue for sub in channel._subscribers):
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        channel.close_subscribers()

    task = asyncio.create_task(feed())
    client = await hass_client()
    async with client.get("/api/nanit/audio/camera.nursery") as response:
        assert response.status == 200
        first = await response.content.readany()
        assert first == adts_frame(header, frames[0])
        first_sent.set()
        async with asyncio.timeout(2):
            rest = await response.read()
    await task
    assert rest == b"".join(f for t in frames[1:] if (f := adts_frame(header, t)) is not None)
    await hass.async_block_till_done()
    assert channel.consumer_count == 0


async def test_audio_keeps_playing_across_a_new_publisher(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)
    _publish_on_start(view_entity)
    header, frames = _aac_tags(2)
    first_sent = asyncio.Event()

    async def feed() -> None:
        while not channel.consumer_count:
            await asyncio.sleep(0)
        channel.tag_received(1, header)
        channel.tag_received(1, frames[0])
        await first_sent.wait()
        # The camera reconnects its push within the grace.
        channel.publish_ended(1)
        assert channel.consumer_count == 1
        channel.publish_started(2, "192.168.1.20", lambda: None)
        # Frames ahead of the new push's own header are skipped.
        channel.tag_received(2, frames[0])
        channel.tag_received(2, header)
        channel.tag_received(2, frames[1])
        while any(sub._queue for sub in channel._subscribers):
            await asyncio.sleep(0)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        channel.close_subscribers()

    task = asyncio.create_task(feed())
    client = await hass_client()
    async with client.get("/api/nanit/audio/camera.nursery") as response:
        assert response.status == 200
        first = await response.content.readany()
        assert first == adts_frame(header, frames[0])
        first_sent.set()
        async with asyncio.timeout(2):
            rest = await response.read()
    await task
    assert rest == adts_frame(header, frames[1])


async def test_audio_listener_is_dropped_when_the_sound_stops(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)
    _publish_on_start(view_entity)
    header, frames = _aac_tags(2)
    first_sent = asyncio.Event()

    async def feed() -> None:
        while not channel.consumer_count:
            await asyncio.sleep(0)
        channel.tag_received(1, header)
        channel.tag_received(1, frames[0])
        await first_sent.wait()
        # The video keeps coming, the sound does not.
        channel.tag_received(1, Tag(TAG_VIDEO, 0, b"\x17\x01\x00\x00\x00video"))

    task = asyncio.create_task(feed())
    client = await hass_client()
    with patch("custom_components.nanit.audio.SILENCE_TIMEOUT", 0.05):
        async with client.get("/api/nanit/audio/camera.nursery") as response:
            assert response.status == 200
            first = await response.content.readany()
            assert first == adts_frame(header, frames[0])
            first_sent.set()
            async with asyncio.timeout(2):
                with contextlib.suppress(aiohttp.ClientPayloadError):
                    await response.read()
    await task
    await hass.async_block_till_done()
    assert channel.consumer_count == 0
    assert channel.publishing


async def test_audio_is_unavailable_when_the_camera_sleeps_during_the_start(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)

    async def start() -> bool:
        channel.publish_started(1, "192.168.1.20", lambda: None)
        view_entity.coordinator.data = _camera_state(sleep_mode=True)
        return True

    channel.start_callback = start
    client = await hass_client()
    with patch.object(channel, "subscribe", wraps=channel.subscribe) as subscribe:
        response = await client.get("/api/nanit/audio/camera.nursery")
    assert response.status == 503
    subscribe.assert_not_called()
    assert channel.consumer_count == 0


async def _listen_until_ended(
    hass_client: Any, entity: NanitCameraEntity, after_first: Any
) -> bytes:
    """Play one frame, run ``after_first``, and return what the listener got after it."""
    channel = _channel(entity)
    _publish_on_start(entity)
    header, frames = _aac_tags(2)
    first_sent = asyncio.Event()

    async def feed() -> None:
        while not channel.consumer_count:
            await asyncio.sleep(0)
        channel.tag_received(1, header)
        channel.tag_received(1, frames[0])
        await first_sent.wait()
        await after_first()

    task = asyncio.create_task(feed())
    client = await hass_client()
    async with client.get("/api/nanit/audio/camera.nursery") as response:
        assert response.status == 200
        first = await response.content.readany()
        assert first == adts_frame(header, frames[0])
        first_sent.set()
        async with asyncio.timeout(2):
            rest = await response.read()
    await task
    return rest


async def test_audio_stops_when_the_camera_sleeps_mid_stream(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    view_entity.async_write_ha_state = MagicMock()
    view_entity._handle_coordinator_update()  # records the current power state

    async def sleep() -> None:
        view_entity.coordinator.data = _camera_state(sleep_mode=True)
        view_entity._handle_coordinator_update()

    assert await _listen_until_ended(hass_client, view_entity, sleep) == b""
    await hass.async_block_till_done()
    assert _channel(view_entity).consumer_count == 0


async def test_audio_stops_when_the_push_stays_away_past_the_grace(
    hass: HomeAssistant,
    hass_client: Any,
    view_entity: NanitCameraEntity,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(channel_module, "PUBLISHER_GRACE", 0.05)
    channel = _channel(view_entity)

    async def push_ends() -> None:
        channel.publish_ended(1)
        # Held through the grace, in case the camera reconnects.
        assert channel.consumer_count == 1

    assert await _listen_until_ended(hass_client, view_entity, push_ends) == b""
    await hass.async_block_till_done()
    assert channel.consumer_count == 0


async def test_turning_on_a_camera_that_is_on_keeps_the_audio_and_video(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    view_entity._camera.async_set_settings = AsyncMock()
    channel = _channel(view_entity)

    async def turn_on() -> None:
        viewer = channel.subscribe()
        await view_entity.async_turn_on()
        assert not viewer.closed
        assert channel.consumer_count == 2
        channel.close_subscribers()

    assert await _listen_until_ended(hass_client, view_entity, turn_on) == b""
    view_entity._camera.async_set_settings.assert_awaited_once_with(sleep_mode=False)


async def test_audio_listener_is_dropped_when_its_socket_stalls(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)
    _publish_on_start(view_entity)
    header, frames = _aac_tags(2)

    async def feed_and_hold() -> None:
        while not channel.consumer_count:
            await asyncio.sleep(0)
        channel.tag_received(1, header)
        channel.tag_received(1, frames[0])
        # The push stays up, so only the stall can end the listener.

    feed = asyncio.create_task(feed_and_hold())

    async def stalled_drain(self: StreamWriter) -> None:
        # Only the view's side: a full socket that never takes more.
        if isinstance(self.protocol, RequestHandler):
            await asyncio.Event().wait()

    client = await hass_client()
    with (
        patch.object(StreamWriter, "drain", stalled_drain),
        patch("custom_components.nanit.audio.WRITE_TIMEOUT", 0.05),
    ):
        async with asyncio.timeout(2):
            with contextlib.suppress(aiohttp.ClientError):
                async with client.get("/api/nanit/audio/camera.nursery") as response:
                    await response.read()
            while channel.consumer_count:
                await asyncio.sleep(0.01)
    await feed


async def test_audio_listener_is_dropped_when_it_falls_behind(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)
    _publish_on_start(view_entity)
    header, frames = _aac_tags(60)
    stop = asyncio.Event()

    async def feed_faster_than_drained() -> None:
        while not channel.consumer_count:
            await asyncio.sleep(0)
        channel.tag_received(1, header)
        for frame in frames:
            if stop.is_set():
                return
            channel.tag_received(1, frame)
            await asyncio.sleep(0.001)
        # The push stays up, so only the backlog can end the listener.
        await stop.wait()

    feed = asyncio.create_task(feed_faster_than_drained())

    async def slow_drain(self: StreamWriter) -> None:
        # Each drain finishes well inside WRITE_TIMEOUT, just too slowly.
        if isinstance(self.protocol, RequestHandler):
            await asyncio.sleep(0.02)

    client = await hass_client()
    backlog = len(adts_frame(header, frames[0]) or b"") * 5
    with (
        patch.object(StreamWriter, "drain", slow_drain),
        patch("custom_components.nanit.audio.AUDIO_BACKLOG", backlog),
    ):
        async with asyncio.timeout(2):
            with contextlib.suppress(aiohttp.ClientError):
                async with client.get("/api/nanit/audio/camera.nursery") as response:
                    await response.read()
            while channel.consumer_count:
                await asyncio.sleep(0.01)
    stop.set()
    await feed
    assert channel.publishing


def test_limit_send_buffer_tolerates_missing_or_failing_sockets() -> None:
    _limit_send_buffer(None)
    no_socket = MagicMock(spec=asyncio.Transport)
    no_socket.get_extra_info.return_value = None
    _limit_send_buffer(no_socket)
    no_socket.set_write_buffer_limits.assert_called_once_with(high=SEND_BUFFER)
    closed = MagicMock(spec=asyncio.Transport)
    closed.get_extra_info.return_value.setsockopt.side_effect = OSError
    _limit_send_buffer(closed)
    closed.get_extra_info.return_value.setsockopt.assert_called_once_with(
        socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER
    )


async def test_audio_plays_from_a_signed_path(
    hass: HomeAssistant, hass_client_no_auth: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)
    _publish_on_start(view_entity)
    header, frames = _aac_tags(2)
    # What a speaker gets for play_media with the plain path.
    url = async_process_play_media_url(
        hass, "/api/nanit/audio/camera.nursery", allow_relative_url=True
    )
    assert "authSig=" in url
    client = await hass_client_no_auth()
    feed = _feed_once_subscribed(channel, [header, *frames])
    response = await client.get(URL(url, encoded=True))
    assert response.status == 200
    assert await response.read()
    await feed


async def test_audio_access_log_masks_the_token_and_signature(
    hass: HomeAssistant,
    hass_client_no_auth: Any,
    view_entity: NanitCameraEntity,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger=ACCESS_LOGGER)
    channel = _channel(view_entity)
    _publish_on_start(view_entity)
    header, frames = _aac_tags(2)
    token = view_entity.access_tokens[-1]
    signed = async_process_play_media_url(
        hass, "/api/nanit/audio/camera.nursery", allow_relative_url=True
    )
    signature = signed.partition("authSig=")[2]
    assert signature
    client = await hass_client_no_auth()
    for url in (f"/api/nanit/audio/camera.nursery?token={token}", signed):
        feed = _feed_once_subscribed(channel, [header, *frames])
        referer = f"http://ha.local:8123{url}"
        response = await client.get(URL(url, encoded=True), headers={"Referer": referer})
        assert response.status == 200
        assert await response.read()
        await feed
    async with asyncio.timeout(2):
        while len([r for r in caplog.records if r.name == ACCESS_LOGGER]) < 2:
            await asyncio.sleep(0.01)
    records = [r for r in caplog.records if r.name == ACCESS_LOGGER]
    for record in records:
        for text in (record.getMessage(), record.__dict__["first_request_line"]):
            assert "/api/nanit/audio/camera.nursery?***" in text
            assert token not in text
            assert signature not in text
        referer = record.__dict__["request_header"]["Referer"]
        assert referer == "http://ha.local:8123/api/nanit/audio/camera.nursery?***"
        assert f'"{referer}"' in record.getMessage()


async def test_audio_stops_when_entity_is_removed(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)
    _publish_on_start(view_entity)
    header, frames = _aac_tags(2)
    first_sent = asyncio.Event()

    async def feed() -> None:
        while not channel.consumer_count:
            await asyncio.sleep(0)
        channel.tag_received(1, header)
        channel.tag_received(1, frames[0])
        await first_sent.wait()
        await view_entity.async_will_remove_from_hass()

    task = asyncio.create_task(feed())
    client = await hass_client()
    async with client.get("/api/nanit/audio/camera.nursery") as response:
        assert response.status == 200
        first = await response.content.readany()
        assert first == adts_frame(header, frames[0])
        first_sent.set()
        async with asyncio.timeout(2):
            rest = await response.read()
    await task
    assert rest == b""
    await hass.async_block_till_done()
    assert channel.consumer_count == 0


async def test_audio_does_not_subscribe_when_removed_during_start(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)

    async def start() -> bool:
        channel.publish_started(1, "192.168.1.20", lambda: None)
        view_entity._removed = True
        return True

    channel.start_callback = start
    client = await hass_client()
    with patch.object(channel, "subscribe", wraps=channel.subscribe) as subscribe:
        response = await client.get("/api/nanit/audio/camera.nursery")
    assert response.status == 503
    subscribe.assert_not_called()
    assert channel.consumer_count == 0


async def test_audio_refused_while_turning_off(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)
    channel.publish_started(1, "192.168.1.20", lambda: None)
    stopping = asyncio.Event()
    finish = asyncio.Event()

    async def slow_stop() -> None:
        stopping.set()
        await finish.wait()

    view_entity._camera.async_stop_streaming = AsyncMock(side_effect=slow_stop)
    view_entity._camera.async_set_settings = AsyncMock()
    turn_off = asyncio.create_task(view_entity.async_turn_off())
    await stopping.wait()
    try:
        client = await hass_client()
        with patch.object(channel, "subscribe", wraps=channel.subscribe) as subscribe:
            response = await client.get("/api/nanit/audio/camera.nursery")
        assert response.status == 503
        subscribe.assert_not_called()
    finally:
        finish.set()
        await turn_off


async def test_audio_refused_during_shutdown(
    hass: HomeAssistant, hass_client: Any, view_entity: NanitCameraEntity
) -> None:
    channel = _channel(view_entity)
    channel.publish_started(1, "192.168.1.20", lambda: None)
    await view_entity.async_stop_pushes_on_shutdown()
    client = await hass_client()
    with patch.object(channel, "subscribe", wraps=channel.subscribe) as subscribe:
        response = await client.get("/api/nanit/audio/camera.nursery")
    assert response.status == 503
    subscribe.assert_not_called()


async def test_audio_503_returns_response_without_raising_http_exception(
    hass: HomeAssistant, view_entity: NanitCameraEntity
) -> None:
    """Expected 503 paths return a Response so error middleware does not capture the URL."""
    from aiohttp import web
    from aiohttp.test_utils import make_mocked_request
    from homeassistant.components.http import KEY_AUTHENTICATED

    view = NanitAudioView(hass.data[DATA_COMPONENT])
    token = view_entity.access_tokens[0]
    request = make_mocked_request("GET", f"/api/nanit/audio/camera.nursery?token={token}")
    request[KEY_AUTHENTICATED] = False

    # Camera off (inherited from CameraView.get)
    view_entity.coordinator.data = _camera_state(sleep_mode=True)
    response = await view.get(request, "camera.nursery")
    assert isinstance(response, web.Response)
    assert response.status == 503
    assert token not in (response.text or "")

    # Camera on, but no local audio channel (cloud fallback)
    view_entity.coordinator.data = _camera_state(sleep_mode=False)
    with patch.object(view_entity, "local_audio_channel", return_value=None):
        response = await view.get(request, "camera.nursery")
    assert isinstance(response, web.Response)
    assert response.status == 503
    assert token not in (response.text or "")
