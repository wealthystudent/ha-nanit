"""What the cloud WebRTC code relies on, against Home Assistant's real go2rtc provider.

It is the provider of the Home Assistant version the tests run on. Cloud WebRTC
needs 2026.12.1, whose provider opens a session earlier.

The server is a fake that does what go2rtc 1.10.0 was seen doing: a viewer's
connection outlives the websocket it was set up over, adding a stream again
leaves its earlier viewers out of the list, and a connected cloud source is
reported without its key.
"""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientSession, WSMsgType, web
from aiohttp.test_utils import TestServer

# Camera imports pull in turbojpeg; stub it like test_entities.py does.
_ = sys.modules.setdefault("turbojpeg", MagicMock(TurboJPEG=MagicMock()))

from homeassistant.components.camera.const import DATA_CAMERA_PREFS
from homeassistant.components.camera.webrtc import WebRTCClientConfiguration, WebRTCError
from homeassistant.components.stream import Orientation
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.nanit import go2rtc as go2rtc_module
from custom_components.nanit.go2rtc import LocalOnlyProvider

from .test_cloud_webrtc import (  # noqa: F401  (fixtures used by name)
    CLOUD_URL,
    MOVED,
    NEW_URL,
    _expire,
    _modern_ha,
    _move,
    _renew_to,
    _Rig,
    _rotate,
    _set_preload,
    _Viewer,
    rig_patches,
)
from .test_local_stream import (  # noqa: F401  (fixtures used by name)
    FLV_URL,
    _cancel_entity_timers,
    _cancel_pause_timers,
)

STREAM = "nanit_cam_1_camera"


@dataclass
class _Stream:
    source: str
    # Who plays it. Only leaves when the browser closes its connection.
    peers: list[str] = field(default_factory=list)


class _FakeGo2rtc:
    """go2rtc's API, as far as Home Assistant and the integration use it."""

    def __init__(self) -> None:
        self.streams: dict[str, _Stream] = {}
        # Every stream a peer was ever attached to, replaced ones included.
        self.playing: list[_Stream] = []
        # The stream each Preload reads, which stays the one it began on.
        self.preloads: dict[str, _Stream] = {}
        self.preload_gate = asyncio.Event()
        self.preload_gate.set()
        self.sockets = 0
        self.answers: list[asyncio.Future[None]] = []
        self.candidates: list[str] = []
        # What an offer gets instead of an answer.
        self.error: str | None = None
        self.answer_gate = asyncio.Event()
        self.answer_gate.set()
        self.app = web.Application()
        self.app.add_routes(
            [
                web.get("/api", self._info),
                web.get("/api/schemes", self._schemes),
                web.get("/api/streams", self._get_streams),
                web.put("/api/streams", self._put_stream),
                web.get("/api/preload", self._get_preloads),
                web.put("/api/preload", self._put_preload),
                web.delete("/api/preload", self._delete_preload),
                web.get("/api/ws", self._ws),
            ]
        )

    @property
    def peers(self) -> list[tuple[str, str]]:
        """Return who plays what, listed by go2rtc or not."""
        return [(peer, stream.source) for stream in self.playing for peer in stream.peers]

    async def _info(self, _request: web.Request) -> web.Response:
        return web.json_response({"version": "1.10.0"})

    async def _schemes(self, _request: web.Request) -> web.Response:
        return web.json_response(["rtmps", "http", "ffmpeg"])

    def _describe(self, stream: _Stream) -> dict[str, Any]:
        url = stream.source
        readers = len(stream.peers) + sum(held is stream for held in self.preloads.values())
        if readers and url.startswith("rtmps:"):
            # Connected: the key at the end is gone.
            url = url.rpartition("/")[0]
        return {"producers": [{"url": url}], "consumers": [{"id": 1}] * readers}

    async def _get_streams(self, request: web.Request) -> web.Response:
        if (name := request.query.get("src")) is None:
            return web.json_response({n: self._describe(s) for n, s in self.streams.items()})
        if name not in self.streams:
            raise web.HTTPNotFound
        return web.json_response(self._describe(self.streams[name]))

    async def _put_stream(self, request: web.Request) -> web.Response:
        self.streams[request.query["name"]] = _Stream(request.query["src"])
        return web.Response()

    async def _get_preloads(self, _request: web.Request) -> web.Response:
        await self.preload_gate.wait()
        return web.json_response({name: {"query": ""} for name in self.preloads})

    async def _put_preload(self, request: web.Request) -> web.Response:
        name = request.query["src"]
        if name not in self.streams:
            raise web.HTTPInternalServerError
        self.preloads[name] = self.streams[name]
        return web.Response()

    async def _delete_preload(self, request: web.Request) -> web.Response:
        self.preloads.pop(request.query["src"], None)
        return web.Response()

    async def _ws(self, request: web.Request) -> web.WebSocketResponse:
        socket = web.WebSocketResponse()
        await socket.prepare(request)
        self.sockets += 1
        try:
            async for message in socket:
                if message.type is not WSMsgType.TEXT:
                    continue
                data = message.json()
                if data["type"] != "webrtc":
                    continue
                stream = self.streams[request.query["src"]]
                stream.peers.append(data["value"]["sdp"])
                if stream not in self.playing:
                    self.playing.append(stream)
                # Not waited for here, so a close is seen meanwhile.
                self.answers.append(asyncio.ensure_future(self._answer(socket, stream.source)))
        finally:
            # The peer isn't closed with it.
            self.sockets -= 1
        return socket

    async def _answer(self, socket: web.WebSocketResponse, source: str) -> None:
        await self.answer_gate.wait()
        if self.error is not None:
            await socket.send_json({"type": "error", "value": self.error})
            return
        if not socket.closed:
            await socket.send_json({"type": "webrtc", "value": {"type": "answer", "sdp": source}})
        # go2rtc sends these after the answer, as it finds them.
        for candidate in self.candidates:
            if not socket.closed:
                await socket.send_json({"type": "webrtc/candidate", "value": candidate})


@dataclass
class _World:
    rig: _Rig
    go2rtc: _FakeGo2rtc
    provider: Any

    async def offer(self, name: str) -> _Viewer:
        """Offer like a browser. The answer comes by itself, later."""
        viewer = _Viewer(name)
        await self.rig.entity.async_handle_async_webrtc_offer(name, name, viewer.messages.append)
        return viewer

    async def view(self, name: str) -> _Viewer:
        """Offer, and wait for what Home Assistant sends back."""
        viewer = await self.offer(name)
        async with asyncio.timeout(5):
            while not viewer.messages:
                await asyncio.sleep(0.005)
        return viewer

    async def settle(self) -> None:
        await self.rig.hass.async_block_till_done()
        async with asyncio.timeout(5):
            while self.go2rtc.sockets != len(self.provider._sessions):
                await asyncio.sleep(0.005)


@pytest.fixture
async def world(
    hass: HomeAssistant,
    rig_patches: Any,  # noqa: F811
    socket_enabled: None,
) -> AsyncIterator[_World]:
    """A camera on the local route, with the real provider and the fake server."""
    from go2rtc_client import Go2RtcRestClient
    from homeassistant.components import go2rtc

    server = _FakeGo2rtc()
    async with TestServer(server.app) as http, ClientSession() as session:
        # Home Assistant's own is reached over a socket file, which the test
        # setup blocks, so where it is found is all that is patched.
        url = str(http.make_url("/"))
        provider = go2rtc.WebRTCProvider(hass, url, session, Go2RtcRestClient(session, url))
        await provider.initialize()
        rig = rig_patches["rig"] = _Rig(hass, route="local")
        rig.provider = provider
        # The web_rtc integration, which has the ICE servers, isn't set up.
        rig.entity.async_get_webrtc_client_configuration = WebRTCClientConfiguration
        _set_preload(rig, False)
        with patch.object(go2rtc_module, "_managed_go2rtc", return_value=(url, session)):
            await rig.entity.async_refresh_providers()
            yield _World(rig, server, provider)
            await provider.teardown()


async def test_unregistering_tells_the_browser_nothing(world: _World) -> None:
    """Why the integration tells viewers itself."""
    viewer = _Viewer("one")
    # Core's own provider, without ours around it.
    entity = world.rig.entity
    await world.provider.async_handle_async_webrtc_offer(
        entity, "one", "one", viewer.messages.append
    )
    async with asyncio.timeout(5):
        while not viewer.messages:
            await asyncio.sleep(0.005)
    assert viewer.sources == [FLV_URL]
    assert world.go2rtc.sockets == 1
    await world.provider.async_unregister_camera(entity)
    await world.settle()
    assert world.go2rtc.sockets == 0
    assert world.go2rtc.peers == [("one", FLV_URL)]
    assert viewer.errors == []
    assert len(viewer.messages) == 1


async def test_what_ffmpeg_printed_is_shown_without_the_token(world: _World) -> None:
    # A rotated camera is played through ffmpeg. That gets only the local URL,
    # and this is in case it ever has the cloud one.
    url = "rtmps://media-secured.nanit.com/nanit/baby1."
    world.go2rtc.error = f"webrtc: streams: ffmpeg:{url}eyJhbGci.TOKEN: I/O error"
    viewer = await world.view("one")
    assert viewer.messages == [
        WebRTCError("go2rtc_webrtc_offer_failed", f"webrtc: streams: ffmpeg:{url}***: I/O error")
    ]


async def test_a_move_tells_each_viewer_exactly_once(world: _World) -> None:
    viewers = [await world.view(name) for name in ("one", "two")]
    assert [viewer.sources for viewer in viewers] == [[FLV_URL], [FLV_URL]]
    _move(world.rig, "cloud")
    await world.settle()
    assert [viewer.errors for viewer in viewers] == [MOVED, MOVED]
    # The players close the old session and offer again.
    for viewer in viewers:
        world.rig.entity.close_webrtc_session(viewer.session_id)
    assert (await world.view("again")).sources == [CLOUD_URL]
    _move(world.rig, "local")
    await world.settle()
    assert [len(viewer.messages) for viewer in viewers] == [2, 2]


async def test_a_viewer_go2rtc_leaves_out_is_kept_and_moved(world: _World) -> None:
    rig, go2rtc = world.rig, world.go2rtc
    _move(rig, "cloud")
    await world.settle()
    first = await world.view("first")
    second = await world.view("second")
    # The source without its key looked new, so the stream was added again.
    assert go2rtc.streams[STREAM].peers == ["second"]
    assert go2rtc.peers == [("first", CLOUD_URL), ("second", CLOUD_URL)]
    rig.entity.close_webrtc_session("second")
    go2rtc.streams[STREAM].peers.clear()
    rig.events.clear()
    rig.entity._handle_stream_keepalive()
    await world.settle()
    assert rig.puts == [("put", CLOUD_URL)]
    # Reset: the same URL again, so its picture goes on.
    await rig.entity.async_reset_stream()
    await world.settle()
    assert first.errors == []
    assert rig.entity._cached_stream_source == CLOUD_URL
    assert rig.entity._cancel_stream_keepalive_timer is not None
    _renew_to(rig, NEW_URL)
    _expire(rig)
    await world.settle()
    assert (first.errors, second.errors) == (MOVED, [])
    assert (await world.view("again")).sources == [NEW_URL]


async def test_a_preload_go2rtc_leaves_out_is_kept_and_moved(world: _World) -> None:
    rig, go2rtc = world.rig, world.go2rtc
    _set_preload(rig, True)
    _move(rig, "cloud")
    await world.settle()
    await world.view("one")
    # The offer added the stream again, and the Preload stays on the old one.
    assert go2rtc.streams[STREAM] is not go2rtc.preloads[STREAM]
    rig.entity.close_webrtc_session("one")
    go2rtc.streams[STREAM].peers.clear()
    rig.events.clear()
    rig.entity._handle_stream_keepalive()
    await world.settle()
    assert rig.puts == [("put", CLOUD_URL)]
    _renew_to(rig, NEW_URL)
    _expire(rig)
    await world.settle()
    assert rig.entity._cached_stream_source == NEW_URL
    assert go2rtc.preloads[STREAM].source == NEW_URL


async def test_a_view_cut_off_before_its_answer_is_told(world: _World) -> None:
    rig, go2rtc = world.rig, world.go2rtc
    _set_preload(rig, True)
    _move(rig, "cloud")
    await world.settle()
    answered = await world.view("answered")
    go2rtc.answer_gate.clear()
    waiting = await world.offer("waiting")
    # It has the source a new offer would get too.
    assert rig.entity._tracked_provider.sessions["waiting"].source == CLOUD_URL
    await rig.entity.async_reset_stream()
    await world.settle()
    # The unregister closed its websocket, so go2rtc's answer has nowhere to go.
    assert go2rtc.sockets == 0
    go2rtc.answer_gate.set()
    await asyncio.gather(*go2rtc.answers)
    assert rig.entity._cached_stream_source == CLOUD_URL
    assert waiting.errors == MOVED
    assert len(waiting.messages) == 1
    assert answered.errors == []


async def test_without_a_preload_a_reset_cuts_nobody_off(world: _World) -> None:
    rig, go2rtc = world.rig, world.go2rtc
    _move(rig, "cloud")
    await world.settle()
    go2rtc.answer_gate.clear()
    go2rtc.candidates = ["one", "two"]
    waiting = await world.offer("waiting")
    await rig.entity.async_reset_stream()
    await world.settle()
    assert go2rtc.sockets == 1
    go2rtc.answer_gate.set()
    await asyncio.gather(*go2rtc.answers)
    async with asyncio.timeout(5):
        while len(waiting.messages) < 3:
            await asyncio.sleep(0.005)
    assert waiting.sources == [CLOUD_URL]
    assert [message.candidate.candidate for message in waiting.messages[1:]] == ["one", "two"]


async def test_an_offer_overtaking_a_move_is_told_if_it_is_cut_off(world: _World) -> None:
    rig, go2rtc = world.rig, world.go2rtc
    _set_preload(rig, True)
    go2rtc.answer_gate.clear()
    async with rig.entity._provider_lock:
        # The move waits for the lock, and the offer reads the new source.
        _move(rig, "cloud")
        viewer = await world.offer("early")
        assert rig.entity._tracked_provider.sessions["early"].source == CLOUD_URL
        assert viewer.messages == []
    await world.settle()
    go2rtc.answer_gate.set()
    await asyncio.gather(*go2rtc.answers)
    assert viewer.errors == MOVED
    assert len(viewer.messages) == 1
    assert (await world.view("again")).sources == [CLOUD_URL]


async def test_a_preload_switched_off_during_its_register_goes_at_the_next_move(
    world: _World,
) -> None:
    rig, go2rtc = world.rig, world.go2rtc
    _set_preload(rig, True)
    release, start = asyncio.Event(), rig.camera.async_start_streaming

    async def slow(**_kwargs: Any) -> None:
        await release.wait()

    rig.camera.async_start_streaming = AsyncMock(side_effect=slow)
    _move(rig, "cloud")
    async with asyncio.timeout(5):
        while not rig.camera.async_start_streaming.await_count:
            await asyncio.sleep(0.005)
    # Switched off as core does it, which finds nothing to turn off yet.
    _set_preload(rig, False)
    await rig.entity.webrtc_provider.async_on_camera_prefs_update(rig.entity)
    rig.camera.async_start_streaming = start
    release.set()
    await world.settle()
    assert set(go2rtc.preloads) == {STREAM}
    viewer = await world.view("one")
    rig.events.clear()
    # The same source again, so the view stays, its session too.
    await rig.entity.async_reset_stream()
    await world.settle()
    assert go2rtc.preloads == {}
    assert viewer.errors == []
    assert go2rtc.sockets == 1


async def test_a_preload_switched_on_during_a_fallback_never_reads_the_cloud(
    world: _World,
) -> None:
    rig, go2rtc = world.rig, world.go2rtc
    # A go2rtc that may not have the cloud URL.
    rig.hass.data[go2rtc_module._PLAYS_CLOUD] = False
    await rig.entity.async_refresh_providers()
    assert isinstance(rig.entity._webrtc_provider, LocalOnlyProvider)
    go2rtc.preload_gate.clear()
    _set_preload(rig, True)
    update = rig.hass.async_create_task(
        rig.entity._webrtc_provider.async_on_camera_prefs_update(rig.entity)
    )
    await asyncio.sleep(0.05)
    _move(rig, "cloud")
    go2rtc.preload_gate.set()
    with pytest.raises(HomeAssistantError, match="no stream source"):
        await update
    await world.settle()
    assert go2rtc.streams == {}
    assert rig.puts == []


async def test_a_view_told_before_its_offer_went_out_leaves_nothing_open(world: _World) -> None:
    rig = world.rig
    _set_preload(rig, True)
    _move(rig, "cloud")
    await world.settle()
    release = asyncio.Event()
    start = rig.camera.async_start_streaming

    async def slow(**_kwargs: Any) -> None:
        await release.wait()

    rig.camera.async_start_streaming = AsyncMock(side_effect=slow)
    viewer = _Viewer("one")
    offer = rig.hass.async_create_task(
        rig.entity.async_handle_async_webrtc_offer("one", "one", viewer.messages.append)
    )
    await asyncio.sleep(0)
    rig.entity._request_rebind()
    async with asyncio.timeout(5):
        while not viewer.messages:
            await asyncio.sleep(0.005)
    assert viewer.errors == MOVED
    rig.camera.async_start_streaming = start
    release.set()
    await offer
    await world.settle()
    assert world.provider._sessions == {}
    assert world.go2rtc.sockets == 0
    assert len(viewer.messages) == 1


async def _rotate_in_core(world: _World, orientation: Orientation) -> None:
    """Rotate the camera. Core's provider then plays it through ffmpeg."""
    _rotate(world.rig, orientation)
    prefs: Any = world.rig.hass.data[DATA_CAMERA_PREFS]
    (await prefs.get_dynamic_stream_settings()).orientation = orientation


@pytest.mark.parametrize("call", ["offer", "preload"])
async def test_a_rotation_during_a_call_keeps_the_cloud_url_from_ffmpeg(
    world: _World, call: str
) -> None:
    rig, go2rtc = world.rig, world.go2rtc
    _move(rig, "cloud")
    await world.settle()
    release = asyncio.Event()

    async def slow(**_kwargs: Any) -> None:
        await release.wait()

    rig.camera.async_start_streaming = AsyncMock(side_effect=slow)
    viewer = _Viewer("one")
    if call == "preload":
        # Switched on right before the rotation, as core does it.
        _set_preload(rig, True)
        task = rig.entity.webrtc_provider.async_on_camera_prefs_update(rig.entity)
    else:
        task = rig.entity.async_handle_async_webrtc_offer("one", "one", viewer.messages.append)
    running = rig.hass.async_create_task(task)
    async with asyncio.timeout(5):
        while not rig.camera.async_start_streaming.await_count:
            await asyncio.sleep(0.005)
    await _rotate_in_core(world, Orientation.ROTATE_180)
    release.set()
    if call == "preload":
        with pytest.raises(HomeAssistantError, match="no stream source"):
            await running
    else:
        await running
        assert viewer.errors == ["go2rtc_webrtc_offer_failed"]
    await world.settle()
    assert go2rtc.streams == {}
    assert go2rtc.preloads == {}


async def test_a_rotated_camera_uses_go2rtc_on_the_local_stream_only(world: _World) -> None:
    rig, go2rtc = world.rig, world.go2rtc
    await _rotate_in_core(world, Orientation.ROTATE_180)
    _set_preload(rig, True, Orientation.ROTATE_180)
    _move(rig, "cloud")
    await world.settle()
    assert rig.entity._webrtc_provider is None
    assert go2rtc.streams == {}
    _move(rig, "local")
    await world.settle()
    rotated = f"ffmpeg:{FLV_URL}#video=h264#audio=copy#rotate=180"
    assert go2rtc.preloads[STREAM].source == rotated
    viewer = await world.view("one")
    assert viewer.sources == [rotated]
    # A fall back tells the view, whose player then gets HLS.
    _move(rig, "cloud")
    assert viewer.errors == MOVED
    await world.settle()
    assert go2rtc.preloads == {}
    assert CLOUD_URL not in go2rtc.streams[STREAM].source
    await _rotate_in_core(world, Orientation.NO_TRANSFORM)
    await world.settle()
    assert go2rtc.preloads[STREAM].source == CLOUD_URL
    assert (await world.view("two")).sources == [CLOUD_URL]
    assert viewer.errors == MOVED


async def test_core_rotating_by_a_setting_the_registry_lacks_gets_no_cloud(world: _World) -> None:
    """Core reads its own setting, which a camera being removed no longer hears of."""
    rig, go2rtc = world.rig, world.go2rtc
    _move(rig, "cloud")
    await world.settle()
    _set_preload(rig, False, Orientation.ROTATE_180)
    assert (await world.view("one")).errors == ["go2rtc_webrtc_offer_failed"]
    assert go2rtc.streams == {}
    # HLS still gets it.
    assert await rig.entity.stream_source() == CLOUD_URL
