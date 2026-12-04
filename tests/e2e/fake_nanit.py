"""A simulated Nanit cloud: the REST API, the camera relay and the speaker relay.

One aiohttp test server on 127.0.0.1 plays api.nanit.com over TLS. The
REST side answers the requests setup and polling make, in the shapes the
real API uses. The relay side (``/focus/cameras/{uid}/user_connect``)
speaks the camera's protobuf protocol: it answers each request from the
camera's state, applies PUT_SETTINGS and PUT_CONTROL to it and echoes the
result (or not, with ``FakeCamera.echo`` off, as some firmware does), and
tests push frames from the camera with ``push_*``.

A second server plays remote.nanit.com, the relay the Sound & Light
Machine's transport reaches at ``/speakers/{uid}/user_connect/`` with the
``websockets`` library, on its own TLS and outside the aiohttp session. Each
speaker there is a ``FakeSpeaker`` (``fake_speaker.py``) that speaks
``sound_light.proto``.

Nothing in the integration or aionanit points at either. ``client_session()``
returns an aiohttp session whose resolver sends api.nanit.com to the server
and which trusts the server's test certificate; the tests hand that session
to the integration in place of Home Assistant's shared one.
``connect_speaker_relay`` stands in for ``websockets.connect``: it takes the
transport's own URL and verifying TLS context, and connects to the speaker
server with a context that verifies against the test CA instead. So every
URL, header, status and frame goes through the production code unchanged.

The REST routes refuse what the real API refuses: a request without a token
the fake issued (401), a main API request without ``nanit-api-version: 1``
or the mobile app's User-Agent (400), a baby not on the account (404) and a
calendar range that is not whole seconds (422). A missing header, and
anything the fake does not serve, lands in ``unhandled``, which the tests
require to be empty: a new endpoint or request type is noticed, not
silently answered.
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import itertools
import json
import re
import socket
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from aiohttp.abc import AbstractResolver, ResolveResult
from aiohttp.test_utils import TestServer
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from websockets.asyncio.client import connect as websockets_connect

from aionanit.proto import (
    Control,
    Message,
    Playback,
    Request,
    RequestType,
    Response,
    SensorData,
    SensorType,
    Settings,
    Soundtrack,
    Status,
)
from custom_components.nanit.aionanit_sl import sound_light_pb2 as sl

from .fake_speaker import FakeSpeaker, request_kind

API_HOST = "api.nanit.com"
SPEAKER_RELAY_HOST = "remote.nanit.com"
EMAIL = "parent@example.com"
PASSWORD = "correct horse battery staple"
MFA_CODE = "123456"
# What the main API requires of every request: its version header, and the
# iOS app's User-Agent (the API may refuse other clients).
API_VERSION = "1"
MOBILE_USER_AGENT_PREFIX = "Nanit/"
# A /calendar bound the API accepts: whole Unix seconds.
_WHOLE_SECONDS = re.compile(r"[0-9]+")


@dataclass
class FakeCamera:
    """One camera behind the relay, with the state it reports."""

    uid: str
    baby_uid: str
    baby_name: str
    status: Status = field(
        default_factory=lambda: Status(
            connection_to_server=Status.CONNECTED,
            current_version="1.92.4",
            hardware_version="N301",
            mode=0,
        )
    )
    settings: Settings = field(
        default_factory=lambda: Settings(
            night_vision=True,
            volume=40,
            sleep_mode=False,
            status_light_on=True,
            mic_mute_on=False,
            wifi_band=Settings.ANY,
            mounting_mode=0,
            night_light_brightness=30,
        )
    )
    control: Control = field(default_factory=lambda: Control(night_light=Control.LIGHT_OFF))
    sensors: dict[int, SensorData] = field(
        default_factory=lambda: {
            SensorType.TEMPERATURE: SensorData(
                sensor_type=SensorType.TEMPERATURE, value_milli=21500
            ),
            SensorType.HUMIDITY: SensorData(sensor_type=SensorType.HUMIDITY, value_milli=45000),
            SensorType.LIGHT: SensorData(sensor_type=SensorType.LIGHT, value=12),
            SensorType.NIGHT: SensorData(sensor_type=SensorType.NIGHT, value=1),
        }
    )
    playback: Playback = field(default_factory=lambda: Playback(status=Playback.STOPPED))
    soundtracks: tuple[str, ...] = ("White Noise.wav", "Waves.wav")
    # Requests the client sent, in order (keepalives left out).
    received: list[Request] = field(default_factory=list)
    # Whether the relay accepts a connection for this camera.
    online: bool = True
    # Whether PUT_SETTINGS and PUT_CONTROL answers carry the new state back.
    echo: bool = True
    connects: int = 0
    # Connections the relay turned away while the camera was offline.
    refused: int = 0
    sockets: set[web.WebSocketResponse] = field(default_factory=set)

    def requests(self, kind: int) -> list[Request]:
        """Return the requests of one RequestType the client sent."""
        return [req for req in self.received if req.type == kind]

    async def session_init(self) -> list[str]:
        """Return the request names the client sent, without the breathing status.

        The integration asks for the breathing status in the background after
        a connect, so its place among the others varies. Wait for it, check it
        came once, and return the rest in order.
        """
        await wait_until(
            lambda: bool(self.requests(RequestType.GET_STING_STATUS)), "breathing status request"
        )
        names = [RequestType.Name(r.type) for r in self.received]
        assert names.count("GET_STING_STATUS") == 1
        return [name for name in names if name != "GET_STING_STATUS"]

    def answer(self, req: Request) -> Response | None:
        """Return the camera's response to a request, or None for one it does not know."""
        resp = Response(request_id=req.id, request_type=req.type, status_code=200)
        if req.type == RequestType.GET_STATUS:
            resp.status.CopyFrom(self.status)
        elif req.type == RequestType.GET_SETTINGS:
            resp.settings.CopyFrom(self.settings)
        elif req.type == RequestType.PUT_SETTINGS:
            self.settings.MergeFrom(req.settings)
            if self.echo:
                resp.settings.CopyFrom(self.settings)
        elif req.type == RequestType.GET_CONTROL:
            resp.control.CopyFrom(self.control)
        elif req.type == RequestType.PUT_CONTROL:
            self.control.MergeFrom(req.control)
            if self.echo:
                resp.control.CopyFrom(self.control)
        elif req.type == RequestType.GET_SENSOR_DATA:
            resp.sensor_data.extend(self.sensors.values())
        elif req.type == RequestType.GET_PLAYBACK:
            resp.playback.CopyFrom(self.playback)
        elif req.type == RequestType.GET_SOUNDTRACKS:
            resp.soundtracks.extend(Soundtrack(type=1, filename=name) for name in self.soundtracks)
        elif req.type == RequestType.GET_STING_STATUS:
            pass  # no Breathing Wear session: an answer without a sting_status
        elif req.type != RequestType.PUT_STREAMING:
            return None
        return resp

    def baby_row(self) -> dict[str, Any]:
        """Return the camera's baby as a /babies row (FakeNanit adds a paired speaker)."""
        return {
            "uid": self.baby_uid,
            "name": self.baby_name,
            "birthdate": "2026-03-14",
            "created_at": "2026-03-15T08:30:00Z",
            "camera_uid": self.uid,
            "camera": {
                "uid": self.uid,
                "connected": self.online,
                "last_seen": 1780000000,
                "network": {"ssid": "Home", "freq": 5180, "level": -52},
            },
        }


class FakeNanit:
    """The simulated account, its cameras and the server that plays api.nanit.com."""

    def __init__(self, cert_dir: Path, *, mfa: bool = True) -> None:
        self.mfa = mfa
        self.cameras: dict[str, FakeCamera] = {}
        self.speakers: dict[str, FakeSpeaker] = {}
        # Requests the fake did not serve: an unknown "METHOD path" or
        # "WS <request type>", or one the real API refuses, with why.
        self.unhandled: list[str] = []
        self.logins = 0
        # The pairing view (/babies/{baby}/candidates/speakers) fails with a 500.
        self.candidates_down = False
        # Times the client listed the account's machines (GET /speakers).
        self.speaker_lists = 0
        self._access_tokens: set[str] = set()
        self._refresh_tokens: set[str] = set()
        self._token_ids = itertools.count(1)
        self._push_ids = itertools.count(1)
        self._server_ssl, self._client_ssl = _tls_contexts(cert_dir)
        self._server: TestServer | None = None
        self._speaker_server: TestServer | None = None

    def add_camera(self, uid: str, baby_uid: str, baby_name: str) -> FakeCamera:
        """Put a camera, and the baby it watches, on the account."""
        camera = FakeCamera(uid=uid, baby_uid=baby_uid, baby_name=baby_name)
        self.cameras[uid] = camera
        return camera

    def add_speaker(self, uid: str, baby_uid: str) -> FakeSpeaker:
        """Put a Sound & Light Machine on the account, paired with a camera's baby."""
        assert any(cam.baby_uid == baby_uid for cam in self.cameras.values())
        speaker = FakeSpeaker(uid=uid, baby_uid=baby_uid)
        self.speakers[uid] = speaker
        return speaker

    # ------------------------------------------------------------------
    # Server lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start serving api.nanit.com on a free local port."""
        app = web.Application()
        app.router.add_post("/login", self._login)
        app.router.add_post("/tokens/refresh", self._refresh)
        app.router.add_get("/babies", self._babies)
        app.router.add_get("/babies/{baby}/messages", self._messages)
        app.router.add_get("/babies/{baby}/calendar", self._calendar)
        app.router.add_get("/babies/{baby}/candidates/speakers", self._speaker_candidates)
        app.router.add_get("/speakers", self._speakers)
        app.router.add_get("/focus/cameras/{camera}/user_connect", self._relay)
        app.router.add_route("*", "/{tail:.*}", self._unknown)
        self._server = TestServer(app, host="127.0.0.1")
        await self._server.start_server(ssl=self._server_ssl)

        speaker_app = web.Application()
        speaker_app.router.add_get("/speakers/{speaker}/user_connect/", self._speaker_relay)
        speaker_app.router.add_route("*", "/{tail:.*}", self._unknown)
        self._speaker_server = TestServer(speaker_app, host="127.0.0.1")
        await self._speaker_server.start_server(ssl=self._server_ssl)

    async def close(self) -> None:
        """Close every relay socket and stop the servers."""
        for camera in self.cameras.values():
            await self.drop_relay(camera.uid)
        for speaker in self.speakers.values():
            await self.drop_speaker_relay(speaker.uid)
        for server in (self._server, self._speaker_server):
            if server is not None:
                await server.close()

    def client_session(self) -> aiohttp.ClientSession:
        """Return a session that reaches this server as https://api.nanit.com."""
        assert self._server is not None and self._server.port is not None
        connector = aiohttp.TCPConnector(
            resolver=_OneHostResolver(self._server.port), ssl=self._client_ssl
        )
        return aiohttp.ClientSession(connector=connector)

    def connect_speaker_relay(self, uri: str, **kwargs: Any) -> websockets_connect:
        """Stand in for ``websockets.connect``: reach remote.nanit.com on the speaker server.

        Only the relay's ``wss://`` URL with a verifying TLS context is let
        through (anything else, such as the speaker's LAN socket, is noted in
        ``unhandled`` and fails like an unreachable host). The connection then
        goes to the local server, still verified, with the test CA in place of
        the system roots and the relay's name for SNI and the Host header.
        """
        url = urlsplit(uri)
        if url.scheme != "wss" or url.hostname != SPEAKER_RELAY_HOST:
            self.unhandled.append(f"WS connect {url.scheme}://{url.hostname}")
            raise OSError(f"the simulated Nanit only relays {SPEAKER_RELAY_HOST}, not {uri}")
        context = kwargs.pop("ssl", None)
        if (
            not isinstance(context, ssl.SSLContext)
            or context.verify_mode != ssl.CERT_REQUIRED
            or not context.check_hostname
        ):
            self.unhandled.append(f"WS connect {SPEAKER_RELAY_HOST} without verifying TLS")
            raise OSError(f"{SPEAKER_RELAY_HOST} needs verified TLS")
        assert self._speaker_server is not None and self._speaker_server.port is not None
        return websockets_connect(
            uri,
            ssl=self._client_ssl,
            host="127.0.0.1",
            port=self._speaker_server.port,
            **(kwargs | {"proxy": None}),
        )

    # ------------------------------------------------------------------
    # What the camera does on its own
    # ------------------------------------------------------------------

    async def push_sensors(self, camera_uid: str, *, temperature: float, humidity: float) -> None:
        """Send a PUT_SENSOR_DATA frame, as the camera does when a reading changes."""
        camera = self.cameras[camera_uid]
        readings = [
            SensorData(sensor_type=SensorType.TEMPERATURE, value_milli=round(temperature * 1000)),
            SensorData(sensor_type=SensorType.HUMIDITY, value_milli=round(humidity * 1000)),
        ]
        for reading in readings:
            camera.sensors[reading.sensor_type] = reading
        await self._push(camera, Request(type=RequestType.PUT_SENSOR_DATA, sensor_data=readings))

    async def push_settings(self, camera_uid: str, settings: Settings) -> None:
        """Send a PUT_SETTINGS frame, as the camera does when the app changes a setting."""
        camera = self.cameras[camera_uid]
        camera.settings.MergeFrom(settings)
        await self._push(camera, Request(type=RequestType.PUT_SETTINGS, settings=settings))

    async def drop_relay(self, camera_uid: str) -> None:
        """Close the camera's relay sockets, as a relay restart or a network drop does."""
        camera = self.cameras[camera_uid]
        for ws in list(camera.sockets):
            await ws.close(code=aiohttp.WSCloseCode.GOING_AWAY)

    async def push_raw(self, camera_uid: str, frame: bytes) -> None:
        """Send a BINARY frame as it is, such as one that is not a valid Message."""
        camera = self.cameras[camera_uid]
        assert camera.sockets, f"no relay socket open for {camera.uid}"
        for ws in list(camera.sockets):
            await ws.send_bytes(frame)

    async def _push(self, camera: FakeCamera, request: Request) -> None:
        request.id = next(self._push_ids)
        await self.push_raw(
            camera.uid, Message(type=Message.REQUEST, request=request).SerializeToString()
        )

    # ------------------------------------------------------------------
    # What the speaker does on its own
    # ------------------------------------------------------------------

    async def push_speaker_settings(self, speaker_uid: str, settings: sl.Settings) -> None:
        """Send a Settings frame, as the speaker does when its app or buttons change it."""
        speaker = self.speakers[speaker_uid]
        speaker.settings.MergeFrom(settings)
        request = sl.Request(id=next(self._push_ids), settings=settings)
        await self._speaker_send(speaker, sl.Message(request=request))

    async def release_speaker_acks(self, speaker_uid: str) -> None:
        """Send the acks a speaker with ``hold_acks`` kept back, and stop holding them."""
        speaker = self.speakers[speaker_uid]
        speaker.hold_acks = False
        held, speaker.held = speaker.held, []
        for response in held:
            await self._speaker_send(speaker, sl.Message(response=response))

    async def push_speaker_backend(self, speaker_uid: str, status: int | None) -> None:
        """Send a backend frame (None: a bare one), as the relay does now and then."""
        speaker = self.speakers[speaker_uid]
        assert speaker.sockets, f"no relay socket open for speaker {speaker.uid}"
        for ws in list(speaker.sockets):
            await ws.send_bytes(_backend_frame(status))

    async def attach_speaker(self, speaker_uid: str) -> None:
        """Put the device behind the relay: send the Connected frame it held back."""
        speaker = self.speakers[speaker_uid]
        speaker.attached = True
        await self.push_speaker_backend(speaker_uid, sl.Connected)

    async def drop_speaker_relay(self, speaker_uid: str) -> None:
        """Close the speaker's relay sockets, as a relay restart or a network drop does."""
        speaker = self.speakers[speaker_uid]
        for ws in list(speaker.sockets):
            await ws.close(code=aiohttp.WSCloseCode.GOING_AWAY)

    async def _speaker_send(self, speaker: FakeSpeaker, message: sl.Message) -> None:
        assert speaker.sockets, f"no relay socket open for speaker {speaker.uid}"
        for ws in list(speaker.sockets):
            await ws.send_bytes(message.SerializeToString())

    # ------------------------------------------------------------------
    # REST
    # ------------------------------------------------------------------

    def _issue_tokens(self) -> dict[str, str]:
        n = next(self._token_ids)
        tokens = {"access_token": _jwt(n), "refresh_token": f"fake-refresh-{n}"}
        self._access_tokens.add(tokens["access_token"])
        self._refresh_tokens.add(tokens["refresh_token"])
        return tokens

    def _authorized(self, request: web.Request, scheme: str = "") -> bool:
        return request.headers.get("Authorization", "").removeprefix(scheme) in self._access_tokens

    def _reject(self, request: web.Request, status: int, why: str) -> web.Response:
        """Answer as the API does to a request a correct client never makes, and note it."""
        self.unhandled.append(f"{request.method} {request.path} {why}")
        return web.json_response({"message": why}, status=status)

    def _refusal(self, request: web.Request, *, auth: bool = True) -> web.Response | None:
        """Return the main API's answer to a request it refuses, or None to serve it."""
        if request.headers.get("nanit-api-version") != API_VERSION:
            return self._reject(request, 400, "without nanit-api-version")
        if not request.headers.get("User-Agent", "").startswith(MOBILE_USER_AGENT_PREFIX):
            return self._reject(request, 400, "without the mobile User-Agent")
        if auth and not self._authorized(request):
            return web.json_response({"message": "Unauthorized"}, status=401)
        return None

    def _baby_refusal(self, request: web.Request) -> web.Response | None:
        """Return the answer to a /babies/{baby}/… request it refuses, or None to serve it."""
        if (refusal := self._refusal(request)) is not None:
            return refusal
        if all(cam.baby_uid != request.match_info["baby"] for cam in self.cameras.values()):
            return self._reject(request, 404, "for a baby not on the account")
        return None

    async def _login(self, request: web.Request) -> web.Response:
        if (refusal := self._refusal(request, auth=False)) is not None:
            return refusal
        body = await request.json()
        if body.get("email") != EMAIL or body.get("password") != PASSWORD:
            return web.json_response({"message": "Invalid email or password"}, status=401)
        if self.mfa and "mfa_code" not in body:
            # Nanit's answer when the account has two-step verification on.
            return web.json_response(
                {"mfa_token": "fake-mfa-token", "phone_suffix": "42", "channel": "sms"},
                status=482,
            )
        if self.mfa and (body.get("mfa_token") != "fake-mfa-token" or body["mfa_code"] != MFA_CODE):
            return web.json_response({"message": "Invalid code"}, status=401)
        self.logins += 1
        return web.json_response(self._issue_tokens(), status=201)

    async def _refresh(self, request: web.Request) -> web.Response:
        if (refusal := self._refusal(request)) is not None:
            return refusal
        body = await request.json()
        if body.get("refresh_token") not in self._refresh_tokens:
            return web.json_response({"message": "Not found"}, status=404)
        self._refresh_tokens.discard(body["refresh_token"])
        return web.json_response(self._issue_tokens())

    async def _babies(self, request: web.Request) -> web.Response:
        if (refusal := self._refusal(request)) is not None:
            return refusal
        rows = []
        for camera in self.cameras.values():
            row = camera.baby_row()
            for speaker in self.speakers.values():
                if speaker.baby_uid == camera.baby_uid:
                    row["speaker"] = {"speaker": {"uid": speaker.uid}}
            rows.append(row)
        return web.json_response({"babies": rows})

    async def _messages(self, request: web.Request) -> web.Response:
        if (refusal := self._baby_refusal(request)) is not None:
            return refusal
        return web.json_response(
            {
                "messages": [
                    {"type": "MOTION", "time": 1780000000},
                    {"type": "SOUND", "time": 1780000060},
                ]
            }
        )

    async def _calendar(self, request: web.Request) -> web.Response:
        if (refusal := self._baby_refusal(request)) is not None:
            return refusal
        bounds = (request.query.get("start", ""), request.query.get("end", ""))
        if not all(_WHOLE_SECONDS.fullmatch(bound) for bound in bounds):
            return self._reject(request, 422, "without whole-second start and end")
        return web.json_response({"calendar": []})

    async def _speaker_candidates(self, request: web.Request) -> web.Response:
        if (refusal := self._baby_refusal(request)) is not None:
            return refusal
        if self.candidates_down:
            return web.json_response({"message": "Internal server error"}, status=500)
        # The app's pairing view: every machine on the account, by how it
        # stands to this baby.
        baby_uid = request.match_info["baby"]
        rows = [
            {
                "uid": speaker.uid,
                "name": speaker.name,
                "status": (
                    "currently-coupled" if speaker.baby_uid == baby_uid else "already-coupled"
                ),
            }
            for speaker in self.speakers.values()
        ]
        return web.json_response({"speakers": rows})

    async def _speakers(self, request: web.Request) -> web.Response:
        if not self._authorized(request, "token "):
            return web.json_response({"message": "Unauthorized"}, status=401)
        self.speaker_lists += 1
        rows = [
            {
                "uid": speaker.uid,
                "name": speaker.name,
                "deleted_at": None,
                "baby": {"attached_to_baby": True, "baby": None},
                "subscription": None,
                "feature_flags": [],
            }
            for speaker in self.speakers.values()
        ]
        return web.json_response({"speakers": rows})

    async def _unknown(self, request: web.Request) -> web.Response:
        self.unhandled.append(f"{request.method} {request.path}")
        return web.json_response({"message": "Not found"}, status=404)

    # ------------------------------------------------------------------
    # Relay
    # ------------------------------------------------------------------

    async def _relay(self, request: web.Request) -> web.StreamResponse:
        camera = self.cameras.get(request.match_info["camera"])
        if camera is None:
            return web.json_response({"message": "Not found"}, status=404)
        if not self._authorized(request, "Bearer "):
            return web.json_response({"message": "Unauthorized"}, status=401)
        if not camera.online:
            camera.refused += 1
            return web.json_response({"message": "Camera offline"}, status=503)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        camera.connects += 1
        camera.sockets.add(ws)
        try:
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.BINARY:
                    continue
                frame = Message.FromString(msg.data)
                if frame.type != Message.REQUEST:
                    continue
                camera.received.append(frame.request)
                response = camera.answer(frame.request)
                if response is None:
                    self.unhandled.append(f"WS {RequestType.Name(frame.request.type)}")
                    response = Response(
                        request_id=frame.request.id,
                        request_type=frame.request.type,
                        status_code=501,
                    )
                await ws.send_bytes(
                    Message(type=Message.RESPONSE, response=response).SerializeToString()
                )
        finally:
            camera.sockets.discard(ws)
        return ws

    async def _speaker_relay(self, request: web.Request) -> web.StreamResponse:
        speaker = self.speakers.get(request.match_info["speaker"])
        if speaker is None or request.host != SPEAKER_RELAY_HOST:
            return await self._unknown(request)
        # The speaker sockets use the `token` scheme on the relay too.
        if not self._authorized(request, "token "):
            return web.json_response({"message": "Unauthorized"}, status=401)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        speaker.connects += 1
        speaker.sockets.add(ws)
        try:
            if speaker.attached:
                await ws.send_bytes(_backend_frame(sl.Connected))
            async for msg in ws:
                if msg.type != aiohttp.WSMsgType.BINARY:
                    continue
                frame = sl.Message.FromString(msg.data)
                req = frame.request
                if not frame.HasField("request") or not req.HasField("id"):
                    self.unhandled.append(f"SL frame without a request id: {frame}")
                    continue
                if not req.sessionId:
                    self.unhandled.append(f"SL {request_kind(req)} without a sessionId")
                speaker.received.append(req)
                if not speaker.attached:
                    # No device behind the relay to answer it.
                    self.unhandled.append(f"SL {request_kind(req)} before the device attached")
                    continue
                response = speaker.answer(req)
                if response is None:
                    self.unhandled.append(f"SL {request_kind(req)}: {req}")
                    response = sl.Response(requestId=req.id, statusCode=501)
                if speaker.hold_acks and request_kind(req) == "settings":
                    speaker.held.append(response)
                    continue
                await ws.send_bytes(sl.Message(response=response).SerializeToString())
        finally:
            speaker.sockets.discard(ws)
        return ws


def _backend_frame(status: int | None) -> bytes:
    """Return the relay's backend frame for the device behind it (None: a bare one)."""
    backend = sl.Backend() if status is None else sl.Backend(device=sl.BackendDevice(status=status))
    return sl.Message(backend=backend).SerializeToString()


def _jwt(n: int) -> str:
    """Return an access token shaped like Nanit's: a JWT whose exp is an hour out."""

    def part(data: dict[str, Any]) -> str:
        return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()

    claims = {"sub": f"fake-user-{n}", "exp": int(time.time()) + 3600}
    return f"{part({'alg': 'none', 'typ': 'JWT'})}.{part(claims)}.fake-signature"


class _OneHostResolver(AbstractResolver):
    """Resolve api.nanit.com to the fake server, and nothing else."""

    def __init__(self, port: int) -> None:
        self._port = port

    async def resolve(
        self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET
    ) -> list[ResolveResult]:
        if host != API_HOST:
            raise OSError(f"the simulated Nanit only serves {API_HOST}, not {host}")
        return [
            ResolveResult(
                hostname=host,
                host="127.0.0.1",
                port=self._port,
                family=socket.AF_INET,
                proto=0,
                flags=socket.AI_NUMERICHOST,
            )
        ]

    async def close(self) -> None:
        return None


def _tls_contexts(cert_dir: Path) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """Return a server context for both Nanit hosts and a client context that trusts only it.

    A throwaway CA signs the server certificate, so the client verifies TLS
    the way it does against the real API, just against another root.
    """
    now = datetime.datetime.now(datetime.UTC)
    validity = (now - datetime.timedelta(days=1), now + datetime.timedelta(days=1))

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Simulated Nanit test CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(validity[0])
        .not_valid_after(validity[1])
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=False,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=True,
                crl_sign=True,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )

    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, API_HOST)]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(validity[0])
        .not_valid_after(validity[1])
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(API_HOST), x509.DNSName(SPEAKER_RELAY_HOST)]),
            critical=False,
        )
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )

    cert_file, key_file = cert_dir / "server.pem", cert_dir / "server.key"
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server.load_cert_chain(cert_file, key_file)
    client = ssl.create_default_context(
        cadata=ca_cert.public_bytes(serialization.Encoding.PEM).decode()
    )
    return server, client


async def wait_until(predicate: Callable[[], bool], what: str, timeout: float = 5.0) -> None:
    """Wait until ``predicate()`` is true, for frames still on their way over the socket."""
    try:
        async with asyncio.timeout(timeout):
            while not predicate():
                await asyncio.sleep(0.01)
    except TimeoutError:
        raise AssertionError(f"timed out waiting for {what}") from None
