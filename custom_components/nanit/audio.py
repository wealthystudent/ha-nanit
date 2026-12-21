"""Audio only stream: the camera's AAC from the local receiver, served as ADTS.

``GET /api/nanit/audio/<camera entity id>`` plays in a browser's ``<audio>``
element or on a media player, without video. Authentication is the same as
Home Assistant's own camera proxy: a logged in request or signed path, or the
camera entity's current ``access_token`` as ``?token=``. Only a camera on the
local stream serves audio; the cloud stream has no audio only path here.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
from typing import Protocol, runtime_checkable

from aiohttp import hdrs, web
from homeassistant.components.camera import Camera, CameraView
from homeassistant.components.camera.const import DATA_COMPONENT
from homeassistant.components.http import KEY_AUTHENTICATED
from homeassistant.core import HomeAssistant

from aionanit.local_stream import StreamChannel, Tag

from .const import DOMAIN
from .log_redaction import async_mask_audio_urls_in_ban_log

_REGISTERED = f"{DOMAIN}_audio_view"
# A listener that stops reading is dropped after this long, once the socket's
# send buffer is full.
WRITE_TIMEOUT = 10.0
# Kept small so a paused player can't come back on minutes of old sound: at
# 128 kbit/s the kernel's and asyncio's buffers could hold several minutes.
SEND_BUFFER = 16 * 1024
# A listener this far behind is dropped, about 16 seconds at 128 kbit/s. A
# player that drains slower than the camera pushes would otherwise build up
# minutes of old sound in its queue, each drain finishing within WRITE_TIMEOUT.
AUDIO_BACKLOG = 256 * 1024
# A push without usable AAC answers 503 after this long, rather than holding
# a silent listener (and the camera's push) open.
FIRST_FRAME_WAIT = 10.0
# A listener is dropped when no usable AAC arrives for this long: the audio
# stopped while the video kept coming, or its config changed to one ADTS
# can't carry.
SILENCE_TIMEOUT = 10.0
_AAC = 10
_ADTS_MAX_FRAME = 0x1FFF


@runtime_checkable
class AudioSource(Protocol):
    """A camera entity that can hand out its local stream channel."""

    def local_audio_channel(self) -> StreamChannel | None:
        """Return the channel while the camera streams locally, else None."""


def adts_header(config: bytes, payload_size: int) -> bytes | None:
    """Return the 7 byte ADTS header for one raw AAC frame, or None.

    ``config`` is the AudioSpecificConfig from the FLV sequence header. ADTS
    can only describe AAC Main, LC, SSR and LTP with a standard sample rate
    and channel layout; anything else gives None and the frame is skipped.
    """
    if len(config) < 2:
        return None
    object_type = config[0] >> 3
    rate_index = ((config[0] & 0x07) << 1) | (config[1] >> 7)
    channels = (config[1] >> 3) & 0x0F
    size = payload_size + 7
    if not 1 <= object_type <= 4 or rate_index > 12 or not 1 <= channels <= 7:
        return None
    # 960 sample frames, a core coder dependency and the extension flag have
    # no ADTS field.
    if config[1] & 0x07:
        return None
    if size > _ADTS_MAX_FRAME:
        return None
    return bytes(
        (
            0xFF,
            0xF1,  # sync word, MPEG-4, layer 0, no CRC
            ((object_type - 1) << 6) | (rate_index << 2) | (channels >> 2),
            ((channels & 0x03) << 6) | (size >> 11),
            (size >> 3) & 0xFF,
            ((size & 0x07) << 5) | 0x1F,  # buffer fullness 0x7FF: variable rate
            0xFC,  # one raw data block
        )
    )


def _limit_send_buffer(transport: asyncio.BaseTransport | None) -> None:
    """Keep little unsent sound per listener, in the transport and the socket.

    The transport's own limit matters most with HTTPS, where asyncio would
    otherwise queue 512 KiB before it pushes back.
    """
    if not isinstance(transport, asyncio.WriteTransport):
        return
    transport.set_write_buffer_limits(high=SEND_BUFFER)
    sock = transport.get_extra_info("socket")
    if sock is None:
        return
    with contextlib.suppress(OSError):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, SEND_BUFFER)


def adts_frame(config: Tag | None, tag: Tag) -> bytes | None:
    """Return an FLV AAC audio tag as one ADTS frame, or None to skip it."""
    body = tag.body
    if config is None or len(body) < 3 or body[0] >> 4 != _AAC or body[1] != 1:
        return None
    header = adts_header(config.body[2:], len(body) - 2)
    if header is None:
        return None
    return header + body[2:]


def _service_unavailable() -> web.Response:
    """Return a plain 503 response without raising an aiohttp HTTPException.

    Returning instead of raising keeps expected unavailability (camera off,
    cloud fallback, first-frame timeout) out of error-reporting middlewares
    such as Sentry that capture raised 5xx exceptions along with the request's
    query string.
    """
    return web.Response(
        status=503,
        text="503: Service Unavailable",
        headers={
            hdrs.CACHE_CONTROL: "no-store",
            "Referrer-Policy": "no-referrer",
        },
    )


class NanitAudioView(CameraView):
    """Serve a Nanit camera's local audio as an ADTS stream.

    ``CameraView`` does the lookup, the authentication and the camera's
    on check, exactly as for Home Assistant's camera proxy.
    """

    url = "/api/nanit/audio/{entity_id}"
    name = "api:nanit:audio"

    async def get(self, request: web.Request, entity_id: str) -> web.StreamResponse:
        """Reject non-Nanit cameras before ``CameraView`` checks auth or power."""
        if not isinstance(self.component.get_entity(entity_id), AudioSource):
            if request[KEY_AUTHENTICATED]:
                raise web.HTTPNotFound
            if hdrs.AUTHORIZATION in request.headers:
                raise web.HTTPUnauthorized
            raise web.HTTPForbidden
        try:
            return await super().get(request, entity_id)
        except web.HTTPServiceUnavailable:
            return _service_unavailable()

    async def handle(self, request: web.Request, camera: Camera) -> web.StreamResponse:
        """Stream the camera's audio until the listener or the push goes away."""
        if not isinstance(camera, AudioSource):
            raise web.HTTPNotFound
        channel = camera.local_audio_channel()
        # The first reader starts the camera's push, as for the video.
        if channel is None or not await channel.ensure_publishing():
            return _service_unavailable()
        if camera.local_audio_channel() is not channel:
            return _service_unavailable()
        # Stays through a stream reset and a new publisher, and ends when the
        # camera can't supply sound any more (asleep, off the local route,
        # removed, its push gone or silent). Live frames only: replaying the
        # cached GOP would wrap pre-reconfiguration audio with the new
        # sequence header.
        sub = channel.subscribe(audio_only=True, replay_gop=False, max_bytes=AUDIO_BACKLOG)
        try:
            config = channel.aac_header

            async def next_frame() -> bytes | None:
                nonlocal config
                while not sub.closed:
                    tag = await sub.get()
                    if tag is None or sub.closed:
                        return None
                    if tag.is_aac_header:
                        config = tag
                    elif (frame := adts_frame(config, tag)) is not None:
                        return frame
                return None

            try:
                async with asyncio.timeout(FIRST_FRAME_WAIT):
                    frame = await next_frame()
            except TimeoutError:
                frame = None
            if frame is None or sub.closed:
                return _service_unavailable()
            if camera.local_audio_channel() is not channel:
                # Moved to the cloud or went to sleep while we waited.
                return _service_unavailable()
            # Home Assistant adds its security headers only after the handler
            # returns, too late for a stream, and this URL may carry a token.
            response = web.StreamResponse(
                headers={
                    hdrs.CONTENT_TYPE: "audio/aac",
                    hdrs.CACHE_CONTROL: "no-store",
                    "Referrer-Policy": "no-referrer",
                    "X-Content-Type-Options": "nosniff",
                    "X-Frame-Options": "DENY",
                }
            )
            # The small buffers would stay with a reused connection.
            response.force_close()
            _limit_send_buffer(request.transport)
            try:
                await response.prepare(request)
                while (
                    frame is not None
                    and not sub.closed
                    and (camera.local_audio_channel() is channel)
                ):
                    async with asyncio.timeout(WRITE_TIMEOUT):
                        await response.write(frame)
                        # write() itself only waits for the socket every 64 KiB.
                        await request.writer.drain()
                    async with asyncio.timeout(SILENCE_TIMEOUT):
                        frame = await next_frame()
                async with asyncio.timeout(WRITE_TIMEOUT):
                    await response.write_eof()
            except TimeoutError:
                # A stuck socket, or no sound: either way the final drain
                # could wait on a socket that never takes it.
                if request.transport is not None:
                    request.transport.abort()
            except ConnectionResetError:
                pass
        finally:
            sub.close()
        return response


def async_register_audio_view(hass: HomeAssistant) -> None:
    """Register the audio view once per Home Assistant run."""
    # http is a dependency, so it is only missing in a bare test instance.
    if hass.data.get(_REGISTERED) or hass.http is None:
        return
    hass.data[_REGISTERED] = True
    async_mask_audio_urls_in_ban_log()
    hass.http.register_view(NanitAudioView(hass.data[DATA_COMPONENT]))
