"""Tests for read-only breathing status (Nanit Breathing Wear, "STING")."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from aionanit.auth import TokenManager
from aionanit.camera import _STALE_CONNECTION_THRESHOLD, NanitCamera
from aionanit.models import BreathingState, CameraEventKind
from aionanit.parsers import _parse_sting_status
from aionanit.proto import (
    Message,
    MessageType,
    Request,
    RequestType,
    Response,
    StingStatus,
    StingStatusBreathing,
    StingStatusMode,
    StingStatusState,
)
from aionanit.rest import NanitRestClient

# A PUT_STING_STATUS payload (Request field 23) captured from a Nanit Pro with
# Breathing Wear on, from AlexAbraham1/ha-nanit's tests (MIT). The app showed
# 43 breaths per minute at the time. The event and session ids are replaced
# with placeholders of the same length. It also carries fields nanit.proto
# leaves out (5, 6, 12, 13, 17, 18, 19), which must not get in the way.
_CAPTURED_FRAME = (
    b"\x08\x02\x10\x01\x18\x01 \x00*\x06\x08\xf3\x04\x10\xad\x032\x06\x08\xf3\x04"
    b"\x10\xad\x03@\xb0\xdb\xc2\xd2\x06J\x19CAMUID0000TEST_1783672150P+X\x00b\n"
    b"SESSION001h\x86\x04p\xd6\xda\xc2\xd2\x06\x88\x01\x00\x95\x01\xf8\xc1#@\x9d"
    b"\x01\x90\x1e{@"
)

_NOW = datetime(2026, 7, 10, 12, 0, tzinfo=UTC)


def _make_camera() -> NanitCamera:
    tm = MagicMock(spec=TokenManager)
    tm.async_get_access_token = AsyncMock(return_value="test_token")
    return NanitCamera(
        uid="cam_uid_1",
        baby_uid="baby_uid_1",
        token_manager=tm,
        rest_client=MagicMock(spec=NanitRestClient),
        session=MagicMock(spec=aiohttp.ClientSession),
    )


def _push(sting: StingStatus) -> bytes:
    request = Request(id=7, type=RequestType.PUT_STING_STATUS, sting_status=sting)
    return Message(type=MessageType.REQUEST, request=request).SerializeToString()


class TestParseStingStatus:
    def test_captured_frame(self) -> None:
        result = _parse_sting_status(StingStatus.FromString(_CAPTURED_FRAME), _NOW)

        assert result == BreathingState(
            session_state="running",
            breathing="normal",
            breaths_per_minute=43,
            alert_level="green",
            received_at=_NOW,
        )

    def test_captured_frame_server_connected_is_not_an_alert(self) -> None:
        """Field 4 is the camera's server link (#99 read it as the alert)."""
        sting = StingStatus.FromString(_CAPTURED_FRAME)
        sting.server_connected = True

        assert _parse_sting_status(sting, _NOW).alert_level == "green"

    def test_red_is_the_alert(self) -> None:
        sting = StingStatus(
            state=StingStatusState.RUNNING,
            breathing=StingStatusBreathing.NO_BREATHING,
            mode=StingStatusMode.RED,
        )

        result = _parse_sting_status(sting, _NOW)

        assert result.alert_level == "red"
        assert result.breathing == "no_breathing"

    @pytest.mark.parametrize("bpm", [0, -5, 151, 2**31 - 1])
    def test_no_breathing_rate_is_none(self, bpm: int) -> None:
        sting = StingStatus(state=StingStatusState.INITING, breaths_per_minute=bpm)

        result = _parse_sting_status(sting, _NOW)

        assert result.session_state == "initing"
        assert result.breaths_per_minute is None

    def test_values_this_library_does_not_know_are_none(self) -> None:
        # state 99, breathing 1 (normal), mode 5, breaths per minute 42
        sting = StingStatus.FromString(b"\x08\x63\x10\x01\x58\x05\x50\x2a")

        result = _parse_sting_status(sting, _NOW)

        assert result.session_state is None
        assert result.alert_level is None
        assert result.breathing == "normal"
        assert result.breaths_per_minute == 42

    def test_unset_fields_are_none(self) -> None:
        result = _parse_sting_status(StingStatus(), _NOW)

        assert result == BreathingState(received_at=_NOW)

    def test_not_a_sting_status(self) -> None:
        assert _parse_sting_status(object(), _NOW) == BreathingState()


class TestStingStatusPush:
    def test_captured_push_updates_breathing(self) -> None:
        cam = _make_camera()
        events: list[object] = []
        cam.subscribe(lambda e: events.append(e))

        cam._on_ws_message(_push(StingStatus.FromString(_CAPTURED_FRAME)))

        breathing = cam.state.breathing
        assert breathing.session_state == "running"
        assert breathing.breaths_per_minute == 43
        assert breathing.alert_level == "green"
        assert breathing.received_at is not None
        assert [e.kind for e in events] == [CameraEventKind.BREATHING_UPDATE]

    def test_session_state_changes_are_logged_without_the_reading(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        cam = _make_camera()
        frame = _push(StingStatus.FromString(_CAPTURED_FRAME))

        with caplog.at_level(logging.DEBUG, logger="aionanit.camera"):
            cam._on_ws_message(frame)
            cam._on_ws_message(frame)

        lines = [r.getMessage() for r in caplog.records if "Breathing session" in r.getMessage()]
        assert lines == ["Breathing session state for camera cam_uid_1: running"]

    def test_push_without_status_is_ignored(self) -> None:
        cam = _make_camera()
        events: list[object] = []
        cam.subscribe(lambda e: events.append(e))
        request = Request(id=7, type=RequestType.PUT_STING_STATUS)

        cam._on_ws_message(Message(type=MessageType.REQUEST, request=request).SerializeToString())

        assert cam.state.breathing == BreathingState()
        assert events == []


class TestGetStingStatus:
    async def test_answer_updates_breathing(self) -> None:
        cam = _make_camera()
        cam._send_request = AsyncMock(
            return_value=Response(
                request_id=1,
                request_type=RequestType.GET_STING_STATUS,
                status_code=200,
                sting_status=StingStatus(
                    state=StingStatusState.RUNNING,
                    breaths_per_minute=38,
                    mode=StingStatusMode.YELLOW,
                ),
            )
        )

        result = await cam.async_get_sting_status()

        assert result.session_state == "running"
        assert result.breaths_per_minute == 38
        assert result.alert_level == "yellow"
        assert cam.state.breathing == result
        cam._send_request.assert_awaited_once_with(
            RequestType.GET_STING_STATUS, reconnect_on_failure=True
        )

    async def test_answer_without_status_keeps_state(self) -> None:
        cam = _make_camera()
        known = BreathingState(session_state="running", received_at=_NOW)
        cam._update_state(breathing=known, kind=CameraEventKind.BREATHING_UPDATE)
        cam._send_request = AsyncMock(
            return_value=Response(
                request_id=1, request_type=RequestType.GET_STING_STATUS, status_code=404
            )
        )

        assert await cam.async_get_sting_status() == known


class TestStingStatusOnConnect:
    async def test_initial_state_asks_in_the_background(self) -> None:
        cam = _make_camera()
        cam._transport = MagicMock(connected=True, idle_seconds=0.0)
        cam._send_request = AsyncMock(return_value=Response(status_code=200))
        gate = asyncio.Event()

        async def _slow_sting(**_: object) -> BreathingState:
            await gate.wait()
            return BreathingState()

        cam.async_get_sting_status = AsyncMock(side_effect=_slow_sting)

        await cam._async_request_initial_state()

        # Setup doesn't wait for the answer.
        task = cam._sting_status_task
        assert task is not None
        assert not task.done()
        gate.set()
        await task
        cam.async_get_sting_status.assert_awaited_once_with(reconnect_on_failure=False)

    async def test_no_answer_never_reconnects(self) -> None:
        """An unanswered GET_STING_STATUS is only logged: no retry, no reconnect."""
        cam = _make_camera()
        cam._transport = MagicMock(connected=True, idle_seconds=0.0)
        cam._transport.async_send = AsyncMock()
        cam._async_reconnect = AsyncMock()
        send = cam._send_request

        async def _short_timeout(request_type: int, **kwargs: object) -> object:
            return await send(request_type, timeout=0.01, **kwargs)

        cam._send_request = _short_timeout

        await cam._request_sting_status()

        cam._transport.async_send.assert_awaited_once()
        cam._async_reconnect.assert_not_awaited()
        assert cam.state.breathing == BreathingState()

    async def test_skipped_while_disconnected(self) -> None:
        cam = _make_camera()
        cam._transport = MagicMock(connected=False)
        cam.async_get_sting_status = AsyncMock()

        await cam._request_sting_status()

        cam.async_get_sting_status.assert_not_awaited()

    async def test_idle_connection_skips_instead_of_reconnecting(self) -> None:
        """_send_request's idle gate would reconnect even without reconnect_on_failure."""
        cam = _make_camera()
        cam._transport = MagicMock(connected=True, idle_seconds=_STALE_CONNECTION_THRESHOLD + 1)
        cam._transport.async_send = AsyncMock()
        cam._async_reconnect = AsyncMock()

        await cam._request_sting_status()

        cam._transport.async_send.assert_not_awaited()
        cam._async_reconnect.assert_not_awaited()

    async def test_unexpected_error_is_contained(self) -> None:
        cam = _make_camera()
        cam._transport = MagicMock(connected=True, idle_seconds=0.0)
        cam.async_get_sting_status = AsyncMock(side_effect=RuntimeError("boom"))

        await cam._request_sting_status()

    async def test_stop_cancels_the_request(self) -> None:
        cam = _make_camera()
        cam._transport = MagicMock(connected=True, idle_seconds=0.0)
        cam._transport.async_close = AsyncMock()
        cam.async_get_sting_status = AsyncMock(side_effect=asyncio.Event().wait)

        cam._start_sting_status_request()
        task = cam._sting_status_task
        assert task is not None
        await asyncio.sleep(0)

        await cam.async_stop()
        await asyncio.sleep(0)

        assert task.done()
        assert cam._sting_status_task is None
