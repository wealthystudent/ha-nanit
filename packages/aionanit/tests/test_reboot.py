"""Tests for restarting the camera (PUT_REBOOT)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from aionanit import camera as camera_module
from aionanit.auth import TokenManager
from aionanit.camera import NanitCamera
from aionanit.exceptions import (
    NanitCameraUnavailable,
    NanitRebootRefused,
    NanitTransportError,
)
from aionanit.models import TransportKind
from aionanit.proto import Message, MessageType, Request, RequestType, Response
from aionanit.rest import NanitRestClient
from aionanit.ws.protocol import decode_message


class FakeCamera:
    """The camera's side of the control socket, for one restart.

    ``ack`` is the status the camera answers with (None sends nothing), and
    ``drop`` drops the socket right after the request arrives instead.
    """

    def __init__(self, transport: TransportKind = TransportKind.LOCAL) -> None:
        session = MagicMock(spec=aiohttp.ClientSession)
        tm = MagicMock(spec=TokenManager)
        tm.async_get_access_token = AsyncMock(return_value="test_token")
        self.cam = NanitCamera(
            uid="cam_uid_1",
            baby_uid="baby_uid_1",
            token_manager=tm,
            rest_client=MagicMock(spec=NanitRestClient),
            session=session,
            prefer_local=True,
            local_ip="192.168.1.50",
        )
        self.raw: list[bytes] = []
        self.ack: int | None = 200
        # The request type the answer carries; None echoes the request's.
        self.ack_type: int | None = None
        self.ack_message = ""
        # True sends an answer with no request type at all.
        self.ack_untyped = False
        # Another app's answer with our id, sent before the camera's own.
        self.foreign_first: int | None = None
        # True delivers the answers before the send returns, as live, where
        # the receive loop runs while the send awaits.
        self.during_send = False
        self.drop = False
        self.cam._transport = MagicMock()
        self.cam._transport.connected = True
        self.cam._transport.idle_seconds = 0.0
        self.cam._transport.transport_kind = transport
        self.cam._transport.async_send = AsyncMock(side_effect=self._send)
        self.cam._async_reconnect = AsyncMock()

    async def _send(self, data: bytes) -> None:
        self.raw.append(data)
        req = decode_message(data).request
        frames: list[bytes] = []
        if self.foreign_first is not None:
            foreign = Response(request_id=req.id, request_type=self.foreign_first, status_code=200)
            frames.append(
                Message(type=MessageType.RESPONSE, response=foreign).SerializePartialToString()
            )
        if not self.drop and self.ack is not None:
            response = Response(
                request_id=req.id,
                request_type=req.type if self.ack_type is None else self.ack_type,
                status_code=self.ack,
                status_message=self.ack_message,
            )
            if self.ack_untyped:
                response.ClearField("request_type")
            frames.append(
                Message(type=MessageType.RESPONSE, response=response).SerializePartialToString()
            )

        def deliver() -> None:
            # One callback, as when the receive loop reads buffered frames
            # back to back before the waiting restart runs again.
            for frame in frames:
                self.cam._on_ws_message(frame)
            if self.drop:
                self.cam._pending.cancel_all(NanitTransportError("Connection lost"))

        if self.during_send:
            deliver()
        else:
            asyncio.get_running_loop().call_soon(deliver)

    @property
    def sent(self) -> list[Request]:
        return [decode_message(d).request for d in self.raw]


async def test_sends_one_reboot_with_force_set() -> None:
    fake = FakeCamera()

    await fake.cam.async_reboot()

    assert len(fake.sent) == 1
    req = fake.sent[0]
    assert req.type == RequestType.PUT_REBOOT == 49
    assert req.HasField("reboot")
    assert req.reboot.force is True
    fake.cam._async_reconnect.assert_not_awaited()
    assert fake.cam._pending.pending_count == 0


def test_reboot_wire_bytes_match_the_app() -> None:
    """Type 49, and Request field 35 holding force (field 1) = true, as the app sends."""
    fake = FakeCamera()

    async def run() -> None:
        await fake.cam.async_reboot()

    asyncio.run(run())
    req_bytes = Message.FromString(fake.raw[0]).request.SerializeToString()
    assert b"\x10\x31" in req_bytes  # type (field 2) = 49
    assert b"\x9a\x02\x02\x08\x01" in req_bytes  # reboot (field 35) {force: true}
    assert b"\x10\x30" not in req_bytes  # never 48, the app's Wi-Fi setup command


@pytest.mark.parametrize("status", [0, 201, 204, 400, 403, 500])
async def test_any_status_but_200_is_a_refusal(status: int) -> None:
    fake = FakeCamera()
    fake.ack = status

    with pytest.raises(NanitRebootRefused):
        await fake.cam.async_reboot()

    assert len(fake.sent) == 1


def test_request_type_48_does_not_exist() -> None:
    """48 is the app's Wi-Fi setup command, so it must never be named here."""
    numbers = {v.number for v in RequestType.DESCRIPTOR.values}
    assert 48 not in numbers
    assert RequestType.Name(49) == "PUT_REBOOT"


async def _waiting(fake: FakeCamera, monkeypatch: pytest.MonkeyPatch) -> asyncio.Task[None]:
    fake.ack = None
    monkeypatch.setattr(camera_module, "_DEFAULT_REQUEST_TIMEOUT", 5.0)
    task = asyncio.create_task(fake.cam.async_reboot())
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(fake.sent) == 1
    assert not task.done()
    return task


async def test_stop_while_waiting_returns_quietly(monkeypatch: pytest.MonkeyPatch) -> None:
    """async_stop cancels pending requests; the restart has already gone out."""
    fake = FakeCamera()
    task = await _waiting(fake, monkeypatch)

    fake.cam._transport.async_close = AsyncMock()
    await fake.cam.async_stop()
    await task

    assert len(fake.sent) == 1
    assert fake.cam._pending.pending_count == 0


async def test_caller_cancel_is_passed_on_and_leaves_nothing_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeCamera()
    task = await _waiting(fake, monkeypatch)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert fake.cam._pending.pending_count == 0


async def test_cancel_while_sending_leaves_nothing_pending() -> None:
    fake = FakeCamera()
    sending = asyncio.Event()

    async def hang(_data: bytes) -> None:
        sending.set()
        await asyncio.Event().wait()

    fake.cam._transport.async_send = AsyncMock(side_effect=hang)
    task = asyncio.create_task(fake.cam.async_reboot())
    await sending.wait()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert fake.cam._pending.pending_count == 0


@pytest.mark.parametrize(
    ("ack_type", "untyped"),
    [(RequestType.PUT_STREAMING, False), (RequestType.GET_STATUS, False), (None, True)],
)
async def test_another_apps_answer_with_our_id_is_not_ours(
    ack_type: int | None, untyped: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The relay copies other apps' answers here, and ids are a small counter."""
    fake = FakeCamera()
    fake.ack = 403
    fake.ack_type = ack_type
    fake.ack_untyped = untyped
    monkeypatch.setattr(camera_module, "_DEFAULT_REQUEST_TIMEOUT", 0.05)

    await fake.cam.async_reboot()

    assert len(fake.sent) == 1
    assert fake.cam._pending.pending_count == 0


async def test_refusal_after_another_apps_answer_still_raises() -> None:
    """Another app's answer with our id doesn't end the wait for the camera's own."""
    fake = FakeCamera(TransportKind.CLOUD)
    fake.foreign_first = RequestType.PUT_STREAMING
    fake.ack = 403

    with pytest.raises(NanitRebootRefused):
        await fake.cam.async_reboot()

    assert len(fake.sent) == 1
    assert fake.cam._pending.pending_count == 0


async def test_refusal_behind_another_apps_answer_during_the_send_still_raises() -> None:
    """Answers can arrive before the send returns, so the restart's id is watched first."""
    fake = FakeCamera(TransportKind.CLOUD)
    fake.foreign_first = RequestType.PUT_STREAMING
    fake.ack = 403
    fake.during_send = True

    with pytest.raises(NanitRebootRefused):
        await fake.cam.async_reboot()

    assert len(fake.sent) == 1
    assert fake.cam._pending.pending_count == 0
    assert fake.cam._reboot_ids == set()


async def test_drop_after_another_apps_answer_is_not_resent() -> None:
    fake = FakeCamera(TransportKind.CLOUD)
    fake.foreign_first = RequestType.PUT_STREAMING
    fake.drop = True

    await fake.cam.async_reboot()

    assert len(fake.sent) == 1
    assert fake.cam._pending.pending_count == 0
    assert fake.cam._reboot_ids == set()


async def test_refusal_raises() -> None:
    fake = FakeCamera()
    fake.ack = 403
    fake.ack_message = "busy"

    with pytest.raises(NanitRebootRefused) as err:
        await fake.cam.async_reboot()

    assert err.value.status_code == 403
    assert err.value.status_message == "busy"
    assert len(fake.sent) == 1


async def test_no_answer_is_not_an_error_and_is_not_resent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeCamera()
    fake.ack = None
    monkeypatch.setattr(camera_module, "_DEFAULT_REQUEST_TIMEOUT", 0.05)

    await fake.cam.async_reboot()

    assert len(fake.sent) == 1
    fake.cam._async_reconnect.assert_not_awaited()
    assert fake.cam._pending.pending_count == 0


async def test_dropped_socket_after_sending_is_not_resent() -> None:
    fake = FakeCamera()
    fake.drop = True

    await fake.cam.async_reboot()

    assert len(fake.sent) == 1
    fake.cam._async_reconnect.assert_not_awaited()


async def test_failed_send_raises_and_is_not_retried() -> None:
    fake = FakeCamera()
    fake.cam._transport.async_send = AsyncMock(side_effect=NanitTransportError("boom"))

    with pytest.raises(NanitTransportError):
        await fake.cam.async_reboot()

    assert fake.cam._transport.async_send.await_count == 1
    fake.cam._async_reconnect.assert_not_awaited()
    assert fake.cam._pending.pending_count == 0
    assert fake.cam._reboot_ids == set()


async def test_relay_connection_sends_it_too() -> None:
    """The integration's cameras are on the relay, so it goes out there."""
    fake = FakeCamera(TransportKind.CLOUD)

    await fake.cam.async_reboot()

    assert len(fake.sent) == 1
    assert fake.sent[0].type == RequestType.PUT_REBOOT
    fake.cam._async_reconnect.assert_not_awaited()


async def test_no_connection_sends_nothing_and_does_not_connect() -> None:
    fake = FakeCamera()
    fake.cam._transport.connected = False

    with pytest.raises(NanitCameraUnavailable):
        await fake.cam.async_reboot()

    assert fake.raw == []
    fake.cam._async_reconnect.assert_not_awaited()


async def test_stopped_camera_sends_nothing() -> None:
    fake = FakeCamera()
    fake.cam._stopped = True

    with pytest.raises(NanitCameraUnavailable):
        await fake.cam.async_reboot()

    assert fake.raw == []
