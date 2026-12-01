"""A simulated Sound & Light Machine behind the remote relay at remote.nanit.com.

The speaker speaks ``sound_light.proto``, not the camera's protocol. On a
relay connect it first sends the backend frame that says the device is
attached (``Message{backend{device{status: Connected}}}``), as the relay
does. Then it answers each ``Request`` with a ``Response`` that carries the
request's id and a status code: GetSettings from its state, a Settings write
applied to its state and acked (what the ack carries is ``ack``), GetStatus
with battery and climate, Network with the access point and Firmware with
the version. ``FakeNanit.push_speaker_settings`` sends a state change the
way the speaker does when someone uses the app or the device's buttons, and
``FakeNanit.push_speaker_backend`` the bare or Disconnected backend frames
the real speaker sends now and then while it works normally.

``attached`` off plays a relay whose device is not behind it yet: the relay
holds the Connected frame back until ``FakeNanit.attach_speaker``, and a
request that reaches it before then goes nowhere (the device never answers)
and lands in ``FakeNanit.unhandled``.

``hold_acks`` keeps the acks of Settings writes back until
``FakeNanit.release_speaker_acks``, which is how a busy speaker looks: the
write landed, the answer is slow. The transport must keep one command in
flight meanwhile and must not send it again. ``reject_next`` refuses the
next Settings write with that status code and leaves the state as it was.

Strict like the camera relay: a frame that is not a ``Request`` with an id
(an app-level keepalive, which the speaker does not have), a request without
a ``sessionId`` and a body the speaker does not answer all land in
``FakeNanit.unhandled``. The ``sessionId`` rule follows the app, which
always sends one, not the device, which tolerates a null one
(``transport.py`` says so where it builds the session id).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from aiohttp import web

from custom_components.nanit.aionanit_sl.sound_light_pb2 import (
    AccessPointInfo,
    Battery,
    Clock,
    Color,
    FirmwareInfo,
    NetworkStatus,
    Request,
    Response,
    Settings,
    Sound,
    SoundList,
    StateOfCharge,
    Status,
)

# The request bodies a speaker answers; a Request carries exactly one.
REQUEST_KINDS = ("getSettings", "settings", "getStatus", "network", "firmware")

# What the ack of a Settings write carries. Nothing pins this down: the
# integration's unit fake echoes the request's fields, and production's
# comments expect a bare ack followed by a push. So the tests run each.
#   state:   the speaker's whole state after the write
#   request: only the fields the request set
#   bare:    no settings, just the request id and the status code
AckMode = Literal["state", "request", "bare"]
ACK_MODES: tuple[AckMode, ...] = ("state", "request", "bare")


def request_kind(request: Request) -> str:
    """Return which body a Request carries, or ``"unknown"``."""
    kinds = [kind for kind in REQUEST_KINDS if request.HasField(kind)]
    return kinds[0] if len(kinds) == 1 else "unknown"


@dataclass
class FakeSpeaker:
    """One Sound & Light Machine, with the state it reports."""

    uid: str
    baby_uid: str
    name: str = "Sound + Light"
    # Powered on, playing white noise, lamp dimmed to zero (so the light
    # shows off) with a warm color stored for the next turn-on.
    settings: Settings = field(
        default_factory=lambda: Settings(
            isOn=True,
            brightness=0.0,
            volume=0.25,
            color=Color(noColor=False, hue=0.125, saturation=0.75),
            sound=Sound(noSound=False, track="White Noise"),
            clock=Clock(enabled=True, brightness=4),
        )
    )
    tracks: tuple[str, ...] = ("White Noise", "Waves", "Lullaby")
    temperature: float = 22.5
    humidity: float = 41.0
    firmware: str = "1.3.1"
    # Requests the client sent, in order.
    received: list[Request] = field(default_factory=list)
    # What the ack of a Settings write carries.
    ack: AckMode = "state"
    # Whether the device is behind the relay; off, the relay holds the
    # Connected frame back until FakeNanit.attach_speaker.
    attached: bool = True
    # Keep the acks of Settings writes until FakeNanit.release_speaker_acks.
    hold_acks: bool = False
    held: list[Response] = field(default_factory=list)
    # Refuse the next Settings write with this status code.
    reject_next: int | None = None
    connects: int = 0
    sockets: set[web.WebSocketResponse] = field(default_factory=set)

    def commands(self) -> list[Settings]:
        """Return the Settings writes the client sent, in order."""
        return [req.settings for req in self.received if request_kind(req) == "settings"]

    def answer(self, req: Request) -> Response | None:
        """Return the speaker's response to a request, or None for one it does not know."""
        resp = Response(requestId=req.id, statusCode=200)
        kind = request_kind(req)
        if kind == "getSettings":
            if req.getSettings.all:
                resp.settings.CopyFrom(self.settings)
                resp.settings.soundList.CopyFrom(SoundList(tracks=self.tracks))
                # Climate only comes back when asked for along with all.
                if req.getSettings.temperature:
                    resp.settings.temperature = self.temperature
                if req.getSettings.humidity:
                    resp.settings.humidity = self.humidity
            elif req.getSettings.savedSounds:
                resp.settings.soundList.CopyFrom(SoundList(tracks=self.tracks))
            else:
                return None
        elif kind == "settings":
            if self.reject_next is not None:
                resp.statusCode, self.reject_next = self.reject_next, None
                return resp
            self.settings.MergeFrom(req.settings)
            if self.ack == "state":
                resp.settings.CopyFrom(self.settings)
            elif self.ack == "request":
                resp.settings.CopyFrom(req.settings)
        elif kind == "getStatus":
            resp.status.CopyFrom(
                Status(
                    battery=Battery(soc=StateOfCharge.SoC75, isCharging=True),
                    temperature=self.temperature,
                    humidity=self.humidity,
                )
            )
        elif kind == "network":
            resp.networkStatus.CopyFrom(
                NetworkStatus(
                    currentAp=AccessPointInfo(
                        ssid="Home", bssid="aa:bb:cc:dd:ee:ff", rssi=-48, primaryChannel=36
                    )
                )
            )
        elif kind == "firmware":
            resp.firmware.CopyFrom(FirmwareInfo(version=self.firmware))
        else:
            return None
        return resp
