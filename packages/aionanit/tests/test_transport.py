"""Tests for aionanit.ws.transport — WsTransport."""

from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from aionanit.exceptions import NanitConnectionError, NanitTransportError
from aionanit.models import ConnectionState, TransportKind
from aionanit.proto import Message, MessageType
from aionanit.ws.protocol import build_keepalive, decode_message
from aionanit.ws.transport import (
    _BACKOFF_FACTOR,
    _INITIAL_BACKOFF,
    _MAX_BACKOFF,
    WsTransport,
)


def _make_transport(
    on_message: MagicMock | None = None,
    on_connection_change: MagicMock | None = None,
    get_headers: AsyncMock | None = None,
) -> tuple[WsTransport, MagicMock, MagicMock, MagicMock]:
    """Create a WsTransport with mocked session and callbacks."""
    session = MagicMock(spec=aiohttp.ClientSession)
    msg_cb = on_message or MagicMock()
    conn_cb = on_connection_change or MagicMock()
    transport = WsTransport(session, msg_cb, conn_cb, get_headers=get_headers)
    return transport, session, msg_cb, conn_cb


class TestInitialState:
    def test_connected_is_false(self) -> None:
        t, *_ = _make_transport()
        assert t.connected is False

    def test_transport_kind_is_none(self) -> None:
        t, *_ = _make_transport()
        assert t.transport_kind == TransportKind.NONE

    def test_idle_seconds_is_zero_initially(self) -> None:
        t, *_ = _make_transport()
        assert t.idle_seconds == 0.0


class TestAsyncSend:
    async def test_raises_when_not_connected(self) -> None:
        t, *_ = _make_transport()
        with pytest.raises(NanitTransportError, match="Not connected"):
            await t.async_send(b"\x00")


class TestAsyncClose:
    async def test_idempotent(self) -> None:
        t, _, _, conn_cb = _make_transport()
        await t.async_close()
        await t.async_close()
        # Should not raise; conn_cb called each time
        assert conn_cb.call_count == 2

    async def test_fires_disconnected_callback(self) -> None:
        t, _, _, conn_cb = _make_transport()
        await t.async_close()
        conn_cb.assert_called_with(ConnectionState.DISCONNECTED, TransportKind.NONE, None)


class TestAsyncConnectCloud:
    async def test_correct_url_and_headers(self) -> None:
        t, session, _, conn_cb = _make_transport()

        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = False
        # Make the recv loop exit immediately
        mock_ws.__aiter__ = MagicMock(return_value=iter([]))
        session.ws_connect = AsyncMock(return_value=mock_ws)

        await t.async_connect_cloud("cam123", "tok456")

        session.ws_connect.assert_called_once()
        call_kwargs = session.ws_connect.call_args
        assert call_kwargs[0][0] == "wss://api.nanit.com/focus/cameras/cam123/user_connect"
        assert call_kwargs[1]["headers"]["Authorization"] == "Bearer tok456"
        assert call_kwargs[1]["ssl"] is True
        assert t.connected is True
        assert t.transport_kind == TransportKind.CLOUD

        # Clean up tasks
        await t.async_close()

    @pytest.mark.filterwarnings("error::DeprecationWarning")
    async def test_cloud_verifies_tls_without_deprecated_ssl_none(self) -> None:
        """The cloud connect passes ssl=True through aiohttp's real ws_connect."""
        session = aiohttp.ClientSession()
        try:
            t = WsTransport(session, MagicMock(), MagicMock())
            offline = aiohttp.ClientConnectionError("offline")
            with (
                patch.object(session, "request", side_effect=offline) as request,
                pytest.raises(NanitConnectionError) as exc_info,
            ):
                await t.async_connect_cloud("cam1", "tok1")
            # A DeprecationWarning turned error would be the cause instead.
            assert exc_info.value.__cause__ is offline
            assert request.call_args.kwargs["ssl"] is True
        finally:
            await session.close()

    async def test_connection_callbacks(self) -> None:
        t, session, _, conn_cb = _make_transport()

        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = False
        mock_ws.__aiter__ = MagicMock(return_value=iter([]))
        session.ws_connect = AsyncMock(return_value=mock_ws)

        await t.async_connect_cloud("cam1", "tok1")

        # Should have called CONNECTING then CONNECTED
        calls = conn_cb.call_args_list
        assert len(calls) >= 2
        assert calls[-2][0] == (ConnectionState.CONNECTING, TransportKind.CLOUD, None)
        assert calls[-1][0] == (ConnectionState.CONNECTED, TransportKind.CLOUD, None)

        await t.async_close()

    async def test_connection_failure_fires_disconnected(self) -> None:
        t, session, _, conn_cb = _make_transport()
        session.ws_connect = AsyncMock(side_effect=aiohttp.ClientError("fail"))

        with pytest.raises(NanitConnectionError):
            await t.async_connect_cloud("cam1", "tok1")

        calls = conn_cb.call_args_list
        assert calls[-1][0][0] == ConnectionState.DISCONNECTED


class TestAsyncConnectLocal:
    async def test_correct_url_and_headers(self) -> None:
        t, session, _, conn_cb = _make_transport()

        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = False
        mock_ws.__aiter__ = MagicMock(return_value=iter([]))
        session.ws_connect = AsyncMock(return_value=mock_ws)

        await t.async_connect_local("192.168.1.50", "uctoken123")

        call_kwargs = session.ws_connect.call_args
        assert call_kwargs[0][0] == "wss://192.168.1.50:442"
        assert call_kwargs[1]["headers"]["Authorization"] == "token uctoken123"
        assert call_kwargs[1]["ssl"] is not None  # self-signed SSL context
        assert t.transport_kind == TransportKind.LOCAL

        await t.async_close()


class TestIdleSeconds:
    async def test_idle_seconds_resets_on_connect(self) -> None:
        """idle_seconds starts near zero after a successful connection."""
        t, session, _, _ = _make_transport()

        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = False
        mock_ws.__aiter__ = MagicMock(return_value=iter([]))
        session.ws_connect = AsyncMock(return_value=mock_ws)

        await t.async_connect_cloud("cam1", "tok1")
        # Just connected — idle should be very small.
        assert t.idle_seconds < 1.0

        await t.async_close()

    async def test_idle_seconds_updates_on_binary_message(self) -> None:
        """idle_seconds resets when a binary message is received."""
        t, session, msg_cb, _ = _make_transport()

        binary_msg = MagicMock()
        binary_msg.type = aiohttp.WSMsgType.BINARY
        binary_msg.data = b"\x08\x00"

        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = False

        async def _aiter(self_=None):
            yield binary_msg

        mock_ws.__aiter__ = _aiter
        session.ws_connect = AsyncMock(return_value=mock_ws)

        await t.async_connect_cloud("cam1", "tok1")
        t._closed = True
        await asyncio.sleep(0.05)

        # A binary message was received — idle should be small.
        assert t.idle_seconds < 1.0

        await t.async_close()

        t._closed = True
        await asyncio.sleep(0)
        for task in asyncio.all_tasks():
            if not task.done() and "reconnect_loop" in repr(task.get_coro()):
                task.cancel()
        await asyncio.sleep(0)


class TestRecvLoop:
    async def test_dispatches_binary_messages(self) -> None:
        t, session, msg_cb, _ = _make_transport()

        binary_msg = MagicMock()
        binary_msg.type = aiohttp.WSMsgType.BINARY
        binary_msg.data = b"\x08\x00"

        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = False

        # Make ws iterable returning one message then stopping
        async def _aiter(self_=None):
            yield binary_msg

        mock_ws.__aiter__ = _aiter
        session.ws_connect = AsyncMock(return_value=mock_ws)

        await t.async_connect_cloud("cam1", "tok1")
        t._closed = True
        await asyncio.sleep(0.05)

        msg_cb.assert_called_once_with(b"\x08\x00")
        await t.async_close()
        t._closed = True
        await asyncio.sleep(0)
        for task in asyncio.all_tasks():
            if not task.done() and "reconnect_loop" in repr(task.get_coro()):
                task.cancel()
        await asyncio.sleep(0)


class TestGetHeadersCallback:
    async def test_transport_stores_get_headers(self) -> None:
        """get_headers callback is stored on the transport."""
        headers_cb = AsyncMock(return_value={"Authorization": "Bearer fresh"})
        t, *_ = _make_transport(get_headers=headers_cb)
        assert t._get_headers is headers_cb

    async def test_transport_without_get_headers(self) -> None:
        """get_headers defaults to None."""
        t, *_ = _make_transport()
        assert t._get_headers is None

    async def test_reconnect_calls_get_headers(self) -> None:
        """_reconnect_loop calls get_headers to refresh auth before reconnect."""
        fresh_headers = {"Authorization": "Bearer refreshed_token"}
        headers_cb = AsyncMock(return_value=fresh_headers)
        t, session, _, conn_cb = _make_transport(get_headers=headers_cb)

        # Set up state as if we were previously connected and recv loop ended
        t._url = "wss://api.nanit.com/focus/cameras/cam1/user_connect"
        t._headers = {"Authorization": "Bearer stale_token"}
        t._transport_kind = TransportKind.CLOUD
        t._closed = False

        # Mock ws_connect to succeed on reconnect
        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = False
        mock_ws.__aiter__ = MagicMock(return_value=iter([]))
        session.ws_connect = AsyncMock(return_value=mock_ws)

        # Run reconnect with patched sleep to avoid waiting. The loop bails
        # unless it is the registered owner, so claim ownership like
        # _ensure_reconnect_task does.
        t._reconnect_task = asyncio.current_task()
        with patch("aionanit.ws.transport.asyncio.sleep", new_callable=AsyncMock):
            await t._reconnect_loop()

        # get_headers should have been called
        headers_cb.assert_awaited_once()
        # The headers passed to ws_connect should be the fresh ones
        call_kwargs = session.ws_connect.call_args
        assert call_kwargs[1]["headers"] == fresh_headers

        await t.async_close()

    async def test_reconnect_without_get_headers_keeps_original(self) -> None:
        """Without get_headers callback, reconnect reuses existing headers."""
        t, session, _, conn_cb = _make_transport()  # no get_headers

        original_headers = {"Authorization": "Bearer original"}
        t._url = "wss://api.nanit.com/focus/cameras/cam1/user_connect"
        t._headers = original_headers.copy()
        t._transport_kind = TransportKind.CLOUD
        t._closed = False

        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = False
        mock_ws.__aiter__ = MagicMock(return_value=iter([]))
        session.ws_connect = AsyncMock(return_value=mock_ws)

        t._reconnect_task = asyncio.current_task()
        with patch("aionanit.ws.transport.asyncio.sleep", new_callable=AsyncMock):
            await t._reconnect_loop()

        call_kwargs = session.ws_connect.call_args
        assert call_kwargs[1]["headers"] == original_headers

        await t.async_close()

    async def test_reconnect_header_refresh_failure_uses_existing(self) -> None:
        """If get_headers raises, reconnect proceeds with existing headers."""
        headers_cb = AsyncMock(side_effect=Exception("token refresh failed"))
        t, session, _, conn_cb = _make_transport(get_headers=headers_cb)

        stale_headers = {"Authorization": "Bearer stale"}
        t._url = "wss://api.nanit.com/focus/cameras/cam1/user_connect"
        t._headers = stale_headers.copy()
        t._transport_kind = TransportKind.CLOUD
        t._closed = False

        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = False
        mock_ws.__aiter__ = MagicMock(return_value=iter([]))
        session.ws_connect = AsyncMock(return_value=mock_ws)

        t._reconnect_task = asyncio.current_task()
        with patch("aionanit.ws.transport.asyncio.sleep", new_callable=AsyncMock):
            await t._reconnect_loop()

        # Should still have attempted connection with stale headers
        call_kwargs = session.ws_connect.call_args
        assert call_kwargs[1]["headers"] == stale_headers

        await t.async_close()

    async def test_close_ws_does_not_cancel_or_await_current_reconnect_task(self) -> None:
        """Regression: cleanup must skip self._reconnect_task when it is current."""
        t, *_ = _make_transport()
        current = asyncio.current_task()
        assert current is not None
        t._reconnect_task = current

        await asyncio.wait_for(t._async_close_ws(), timeout=1.0)

        assert t._reconnect_task is current


class TestAsyncForceReconnect:
    async def test_force_reconnect_closes_ws(self) -> None:
        """async_force_reconnect closes ws without setting _closed."""
        t, session, _, _ = _make_transport()

        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = False
        mock_ws.close = AsyncMock()
        t._ws = mock_ws

        await t.async_force_reconnect()

        mock_ws.close.assert_awaited_once()
        assert t._closed is False  # NOT set — reconnect loop should fire

    async def test_force_reconnect_noop_when_no_ws(self) -> None:
        """async_force_reconnect is a no-op when no ws connection."""
        t, *_ = _make_transport()
        assert t._ws is None
        await t.async_force_reconnect()  # Should not raise

    async def test_force_reconnect_noop_when_already_closed(self) -> None:
        """async_force_reconnect is a no-op when ws is already closed."""
        t, *_ = _make_transport()

        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = True
        mock_ws.close = AsyncMock()
        t._ws = mock_ws

        await t.async_force_reconnect()
        mock_ws.close.assert_not_awaited()


class TestScheduleReconnect:
    async def test_schedules_loop_when_disconnected(self) -> None:
        """schedule_reconnect starts a backoff loop for a stranded transport."""
        t, session, *_ = _make_transport()
        t._url = "wss://api.nanit.com/focus/cameras/cam1/user_connect"
        t._headers = {"Authorization": "Bearer token"}
        t._transport_kind = TransportKind.CLOUD
        t._closed = False
        session.ws_connect = AsyncMock(side_effect=aiohttp.ClientError("still down"))

        t.schedule_reconnect()

        assert t._reconnect_task is not None
        assert not t._reconnect_task.done()
        await t.async_close()

    async def test_noop_before_first_connect(self) -> None:
        """Without a stored URL there is nothing to retry."""
        t, *_ = _make_transport()
        t.schedule_reconnect()
        assert t._reconnect_task is None

    async def test_noop_after_close(self) -> None:
        t, *_ = _make_transport()
        t._url = "wss://api.nanit.com/focus/cameras/cam1/user_connect"
        await t.async_close()

        t.schedule_reconnect()

        assert t._reconnect_task is None

    async def test_noop_when_connected(self) -> None:
        t, *_ = _make_transport()
        t._url = "wss://api.nanit.com/focus/cameras/cam1/user_connect"
        t._closed = False
        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = False
        t._ws = mock_ws

        t.schedule_reconnect()

        assert t._reconnect_task is None

    async def test_dedupes_active_loop(self) -> None:
        t, session, *_ = _make_transport()
        t._url = "wss://api.nanit.com/focus/cameras/cam1/user_connect"
        t._closed = False
        session.ws_connect = AsyncMock(side_effect=aiohttp.ClientError("still down"))

        t.schedule_reconnect()
        first_task = t._reconnect_task
        t.schedule_reconnect()

        assert t._reconnect_task is first_task
        await t.async_close()


class TestReconnectSafety:
    async def test_idle_seconds_resets_after_reconnect(self) -> None:
        """A fresh socket must not inherit the previous connection's idle age."""
        t, session, _, _ = _make_transport()
        t._url = "wss://api.nanit.com/focus/cameras/cam1/user_connect"
        t._headers = {"Authorization": "Bearer token"}
        t._transport_kind = TransportKind.CLOUD
        t._closed = False
        t._last_received_at = asyncio.get_running_loop().time() - 600

        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = False
        mock_ws.__aiter__ = MagicMock(return_value=iter([]))
        session.ws_connect = AsyncMock(return_value=mock_ws)

        t._reconnect_task = asyncio.current_task()
        await t._reconnect_loop()

        assert t.idle_seconds < 1.0
        await t.async_close()

    async def test_only_one_reconnect_task_is_scheduled(self) -> None:
        """Recv and keepalive failures must share one reconnect attempt."""
        t, *_ = _make_transport()
        t._closed = False
        blocker = asyncio.Event()
        t._reconnect_loop = AsyncMock(side_effect=blocker.wait)

        t._ensure_reconnect_task()
        first_task = t._reconnect_task
        t._ensure_reconnect_task()
        await asyncio.sleep(0)

        assert t._reconnect_task is first_task
        assert t._reconnect_loop.await_count == 1
        await t.async_close()


class _FakeWs:
    """Minimal ClientWebSocketResponse that stays open or closes at once."""

    def __init__(self, *, close_at_once: bool = False) -> None:
        self.closed = False
        self._close_at_once = close_at_once
        self._done = asyncio.Event()

    async def close(self) -> bool:
        self.closed = True
        self._done.set()
        return True

    def __aiter__(self) -> _FakeWs:
        return self

    async def __anext__(self) -> object:
        if not self._close_at_once:
            await self._done.wait()
        self.closed = True
        raise StopAsyncIteration

    def exception(self) -> None:
        return None


def _prime_for_reconnect(t: WsTransport) -> None:
    t._url = "wss://api.nanit.com/focus/cameras/cam1/user_connect"
    t._headers = {"Authorization": "Bearer token"}
    t._transport_kind = TransportKind.CLOUD
    t._closed = False


class TestHandshakeTimeout:
    async def test_inline_connect_is_bounded(self) -> None:
        """A peer that never answers the upgrade fails the connect in time."""
        t, session, _, conn_cb = _make_transport()

        async def _stall(*_a: object, **_k: object) -> None:
            await asyncio.Event().wait()

        session.ws_connect = AsyncMock(side_effect=_stall)

        with (
            patch("aionanit.ws.transport._HANDSHAKE_TIMEOUT", 0.05),
            pytest.raises(NanitConnectionError),
        ):
            await asyncio.wait_for(t.async_connect_cloud("cam1", "tok1"), timeout=2.0)

        assert conn_cb.call_args[0][0] == ConnectionState.DISCONNECTED
        assert conn_cb.call_args[0][2]
        await t.async_close()

    async def test_reconnect_attempt_is_bounded(self) -> None:
        """A stalled reconnect handshake counts as a failure and is retried."""
        t, session, *_ = _make_transport()
        _prime_for_reconnect(t)
        ws = _FakeWs()
        calls = 0

        async def _ws_connect(*_a: object, **_k: object) -> _FakeWs:
            nonlocal calls
            calls += 1
            if calls == 1:
                await asyncio.Event().wait()
            return ws

        session.ws_connect = AsyncMock(side_effect=_ws_connect)
        t._reconnect_task = asyncio.current_task()

        with (
            patch("aionanit.ws.transport._HANDSHAKE_TIMEOUT", 0.05),
            patch("aionanit.ws.transport.asyncio.sleep", new_callable=AsyncMock) as sleep,
        ):
            await asyncio.wait_for(t._reconnect_loop(), timeout=2.0)

        assert session.ws_connect.await_count == 2
        sleep.assert_awaited_once()
        assert t._ws is ws
        await t.async_close()


class TestReconnectingFlag:
    async def test_reconnecting_follows_the_loop_and_a_success_clears_the_wish(self) -> None:
        """The camera can tell the loop is recovering, and a wish it met doesn't linger."""
        t, session, *_ = _make_transport()
        _prime_for_reconnect(t)
        assert t.reconnecting is False
        gate = asyncio.Event()
        ws = _FakeWs()

        async def _ws_connect(*_a: object, **_k: object) -> _FakeWs:
            await gate.wait()
            return ws

        session.ws_connect = AsyncMock(side_effect=_ws_connect)
        t.schedule_reconnect()
        await asyncio.sleep(0)
        assert t.reconnecting is True
        # The health check asks again while the loop's attempt holds the lock.
        t.schedule_reconnect()
        gate.set()
        assert t._reconnect_task is not None
        await asyncio.wait_for(t._reconnect_task, timeout=2.0)

        assert t.reconnecting is False
        assert t._ws is ws
        assert t._reconnect_wanted is False
        await t.async_close()


class TestConnectRace:
    async def test_schedule_reconnect_during_inline_connect_opens_one_socket(self) -> None:
        """The watchdog firing mid-handshake must not open a second socket."""
        gate = asyncio.Event()
        sockets: list[_FakeWs] = []

        async def _ws_connect(*_a: object, **_k: object) -> _FakeWs:
            await gate.wait()
            ws = _FakeWs()
            sockets.append(ws)
            return ws

        t, session, *_ = _make_transport()
        session.ws_connect = AsyncMock(side_effect=_ws_connect)

        connect = asyncio.create_task(t.async_connect_cloud("cam1", "tok1"))
        await asyncio.sleep(0)
        t.schedule_reconnect()
        await asyncio.sleep(0)
        gate.set()
        await connect
        for _ in range(5):
            await asyncio.sleep(0)

        assert len(sockets) == 1
        assert not sockets[0].closed
        assert t._ws is sockets[0]
        await t.async_close()

    async def test_reconnect_loop_waits_for_inline_connect(self) -> None:
        """A loop that finds the lock held stands down once a socket is up."""
        t, session, *_ = _make_transport()
        _prime_for_reconnect(t)
        session.ws_connect = AsyncMock(return_value=_FakeWs())

        await t._connect_lock.acquire()
        t._ensure_reconnect_task()
        loop_task = t._reconnect_task
        assert loop_task is not None
        await asyncio.sleep(0)
        t._ws = _FakeWs()
        t._connect_lock.release()
        await asyncio.wait_for(loop_task, timeout=1.0)

        session.ws_connect.assert_not_awaited()
        await t.async_close()

    async def test_inline_connect_takes_over_a_stalled_reconnect(self) -> None:
        """An inline connect cancels a background handshake instead of waiting on it."""
        t, session, *_ = _make_transport()
        _prime_for_reconnect(t)
        ws = _FakeWs()

        async def _ws_connect(*_a: object, **_k: object) -> _FakeWs:
            if asyncio.current_task() is t._reconnect_task:
                await asyncio.Event().wait()
            return ws

        session.ws_connect = AsyncMock(side_effect=_ws_connect)
        t._ensure_reconnect_task()
        loop_task = t._reconnect_task
        assert loop_task is not None
        for _ in range(3):
            await asyncio.sleep(0)
        assert t._connect_lock.locked()

        await asyncio.wait_for(t.async_connect_cloud("cam1", "tok1"), timeout=1.0)

        assert loop_task.cancelled()
        assert t._ws is ws
        await t.async_close()

    async def test_reconnect_asked_during_failed_connect_starts_loop(self) -> None:
        """A watchdog request dropped mid-connect is honoured if that connect fails."""
        gate = asyncio.Event()
        calls = 0

        async def _ws_connect(*_a: object, **_k: object) -> _FakeWs:
            nonlocal calls
            calls += 1
            if calls == 1:
                await gate.wait()
                raise aiohttp.ClientError("refused")
            return _FakeWs()

        t, session, *_ = _make_transport()
        _prime_for_reconnect(t)
        session.ws_connect = AsyncMock(side_effect=_ws_connect)

        connect = asyncio.create_task(t.async_connect_cloud("cam1", "tok1"))
        await asyncio.sleep(0)
        t.schedule_reconnect()
        assert t._reconnect_task is None
        gate.set()
        with pytest.raises(NanitConnectionError):
            await connect

        loop_task = t._reconnect_task
        assert loop_task is not None
        await asyncio.wait_for(loop_task, timeout=1.0)
        assert calls == 2
        assert t.connected
        await t.async_close()

    async def test_reconnect_asked_during_good_connect_is_dropped(self) -> None:
        gate = asyncio.Event()

        async def _ws_connect(*_a: object, **_k: object) -> _FakeWs:
            await gate.wait()
            return _FakeWs()

        t, session, *_ = _make_transport()
        _prime_for_reconnect(t)
        session.ws_connect = AsyncMock(side_effect=_ws_connect)

        connect = asyncio.create_task(t.async_connect_cloud("cam1", "tok1"))
        await asyncio.sleep(0)
        t.schedule_reconnect()
        gate.set()
        await connect

        assert not t._reconnect_wanted
        assert t._reconnect_task is None
        await t.async_close()

    async def test_replaced_socket_does_not_trigger_reconnect(self) -> None:
        """The recv loop of a socket that was swapped out must not reconnect."""
        t, *_ = _make_transport()
        _prime_for_reconnect(t)
        old = _FakeWs()
        t._ws = old
        recv = asyncio.create_task(t._recv_loop())
        await asyncio.sleep(0)

        t._ws = _FakeWs()
        await old.close()
        await asyncio.wait_for(recv, timeout=1.0)

        assert t._reconnect_task is None
        await t.async_close()


class TestBackoffAcrossLoops:
    async def test_accept_then_close_does_not_spin(self) -> None:
        """A peer that accepts and closes at once gets backoff, not a tight loop."""
        attempts = 0

        async def _ws_connect(*_a: object, **_k: object) -> _FakeWs:
            nonlocal attempts
            attempts += 1
            return _FakeWs(close_at_once=True)

        t, session, *_ = _make_transport()
        session.ws_connect = AsyncMock(side_effect=_ws_connect)

        await t.async_connect_cloud("cam1", "tok1")
        await asyncio.sleep(0.2)
        await t.async_close()

        assert attempts == 1

    async def test_short_lived_socket_waits_and_grows_backoff(self) -> None:
        t, session, _, conn_cb = _make_transport()
        _prime_for_reconnect(t)
        t._connected_at = asyncio.get_running_loop().time()
        t._backoff = 5.0
        session.ws_connect = AsyncMock(return_value=_FakeWs())
        t._reconnect_task = asyncio.current_task()

        with patch("aionanit.ws.transport.asyncio.sleep", new_callable=AsyncMock) as sleep:
            await t._reconnect_loop()

        sleep.assert_awaited_once()
        assert sleep.await_args is not None
        assert sleep.await_args[0][0] >= 5.0 * 1.618
        assert t._backoff == pytest.approx(5.0 * 1.618)
        assert conn_cb.call_args[0][0] == ConnectionState.CONNECTED
        states = [c[0][0] for c in conn_cb.call_args_list]
        assert states.count(ConnectionState.RECONNECTING) == 1
        await t.async_close()

    async def test_accept_then_close_backs_off_across_loop_reconnects(self) -> None:
        """Sockets the loop itself opened still count as quick drops."""
        attempts = 0

        async def _ws_connect(*_a: object, **_k: object) -> _FakeWs:
            nonlocal attempts
            attempts += 1
            return _FakeWs(close_at_once=True)

        t, session, *_ = _make_transport()
        session.ws_connect = AsyncMock(side_effect=_ws_connect)

        with (
            patch("aionanit.ws.transport._STABLE_CONNECTION", 0.05),
            patch("aionanit.ws.transport._MAX_BACKOFF", 0.01),
            patch("aionanit.ws.transport._JITTER_MAX", 0.0),
        ):
            await t.async_connect_cloud("cam1", "tok1")
            await asyncio.sleep(0.3)
            await t.async_close()

        # About one attempt per 10 ms backoff. Without backoff it is thousands.
        assert 5 <= attempts <= 40

    async def test_force_reconnect_of_young_socket_reconnects_at_once(self) -> None:
        """A deliberate reconnect is never counted as a quick drop."""
        t, session, _, conn_cb = _make_transport()
        session.ws_connect = AsyncMock(side_effect=lambda *_a, **_k: _FakeWs())

        await t.async_connect_cloud("cam1", "tok1")
        t._backoff = 60.0
        await t.async_force_reconnect()
        for _ in range(5):
            await asyncio.sleep(0)
        loop_task = t._reconnect_task
        assert loop_task is not None
        await asyncio.wait_for(loop_task, timeout=1.0)

        assert session.ws_connect.await_count == 2
        assert t._backoff == 1.85
        assert t.connected
        assert conn_cb.call_args[0][0] == ConnectionState.CONNECTED
        await t.async_close()

    async def test_stable_socket_resets_backoff(self) -> None:
        t, session, *_ = _make_transport()
        _prime_for_reconnect(t)
        t._connected_at = asyncio.get_running_loop().time() - 31.0
        t._backoff = 60.0
        session.ws_connect = AsyncMock(return_value=_FakeWs())
        t._reconnect_task = asyncio.current_task()

        with patch("aionanit.ws.transport.asyncio.sleep", new_callable=AsyncMock) as sleep:
            await t._reconnect_loop()

        sleep.assert_not_awaited()
        session.ws_connect.assert_awaited_once()
        assert t._backoff == 1.85
        await t.async_close()


class TestCloseDuringReconnect:
    async def test_close_while_loop_clears_old_socket_starts_nothing(self) -> None:
        """A close while the loop waits on the old socket's tasks stops the loop."""
        t, session, *_ = _make_transport()
        session.ws_connect = AsyncMock(side_effect=lambda *_a, **_k: _FakeWs())
        cancelled = asyncio.Event()
        release = asyncio.Event()

        async def _slow_to_stop() -> None:
            # Holds the loop in its cleanup of the old socket until released.
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
            while not release.is_set():
                with contextlib.suppress(asyncio.CancelledError):
                    await release.wait()

        with patch.object(t, "_keepalive_loop", _slow_to_stop):
            await t.async_connect_cloud("cam1", "tok1")
        await t.async_force_reconnect()
        await asyncio.wait_for(cancelled.wait(), timeout=1.0)

        close = asyncio.create_task(t.async_close())
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(close, timeout=1.0)
        for _ in range(5):
            await asyncio.sleep(0)

        assert session.ws_connect.await_count == 1
        assert t._ws is None
        left = [
            task
            for task in asyncio.all_tasks()
            if not task.done() and "WsTransport" in task.get_coro().__qualname__
        ]
        assert left == []
        await t.async_close()


def _fed_ws() -> tuple[AsyncMock, asyncio.Queue[aiohttp.WSMessage | BaseException]]:
    """A connected mock WebSocket whose frames the test feeds through a queue.

    The receive loop keeps reading until the test queues a close frame or an
    exception, so it can be checked while it is still running.
    """
    queue: asyncio.Queue[aiohttp.WSMessage | BaseException] = asyncio.Queue()
    mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
    mock_ws.closed = False

    async def _aiter(self_=None):
        while True:
            item = await queue.get()
            if isinstance(item, BaseException):
                raise item
            yield item

    mock_ws.__aiter__ = _aiter
    return mock_ws, queue


def _binary(data: bytes) -> aiohttp.WSMessage:
    return aiohttp.WSMessage(aiohttp.WSMsgType.BINARY, data, None)


async def _drain() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


class TestRecvLoopResilience:
    async def test_malformed_frame_does_not_kill_the_connection(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """One bad protobuf frame is dropped; the loop and socket stay up."""
        decoded: list[Message] = []
        t, session, _, conn_cb = _make_transport(
            on_message=MagicMock(side_effect=lambda data: decoded.append(decode_message(data)))
        )
        mock_ws, frames = _fed_ws()
        session.ws_connect = AsyncMock(return_value=mock_ws)
        await t.async_connect_cloud("cam1", "tok1")
        t._reconnect_loop = AsyncMock()

        frames.put_nowait(_binary(b"\xff\xff\xff"))
        frames.put_nowait(_binary(build_keepalive()))
        await _drain()

        assert [m.type for m in decoded] == [MessageType.KEEPALIVE]
        assert "Ignoring malformed Nanit WebSocket frame" in caplog.text
        assert t._recv_task is not None and not t._recv_task.done()
        assert t.connected is True
        t._reconnect_loop.assert_not_called()
        assert conn_cb.call_args[0][0] == ConnectionState.CONNECTED

        await t.async_close()

    @pytest.mark.parametrize(
        "msg_type",
        [
            aiohttp.WSMsgType.CLOSE,
            aiohttp.WSMsgType.CLOSING,
            aiohttp.WSMsgType.CLOSED,
            aiohttp.WSMsgType.ERROR,
        ],
    )
    async def test_close_or_error_frame_schedules_reconnect(
        self, msg_type: aiohttp.WSMsgType
    ) -> None:
        t, session, msg_cb, _ = _make_transport()
        mock_ws, frames = _fed_ws()
        mock_ws.exception = MagicMock(return_value=None)
        session.ws_connect = AsyncMock(return_value=mock_ws)
        await t.async_connect_cloud("cam1", "tok1")
        t._reconnect_loop = AsyncMock()

        frames.put_nowait(aiohttp.WSMessage(msg_type, None, None))
        frames.put_nowait(_binary(b"\x08\x00"))  # never read: the loop has stopped
        await _drain()

        assert t._recv_task is not None and t._recv_task.done()
        t._reconnect_loop.assert_awaited_once()
        msg_cb.assert_not_called()

        await t.async_close()

    async def test_read_exception_schedules_reconnect(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        t, session, _, _ = _make_transport()
        mock_ws, frames = _fed_ws()
        session.ws_connect = AsyncMock(return_value=mock_ws)
        await t.async_connect_cloud("cam1", "tok1")
        t._reconnect_loop = AsyncMock()

        frames.put_nowait(aiohttp.ClientPayloadError("truncated frame"))
        await _drain()

        assert "Recv loop error" in caplog.text
        t._reconnect_loop.assert_awaited_once()

        await t.async_close()

    async def test_no_reconnect_after_explicit_close(self) -> None:
        t, session, _, _ = _make_transport()
        mock_ws, frames = _fed_ws()
        session.ws_connect = AsyncMock(return_value=mock_ws)
        await t.async_connect_cloud("cam1", "tok1")
        t._reconnect_loop = AsyncMock()
        t._closed = True

        frames.put_nowait(aiohttp.WSMessage(aiohttp.WSMsgType.CLOSE, None, None))
        await _drain()

        t._reconnect_loop.assert_not_called()
        await t.async_close()


class TestKeepalive:
    async def test_sends_keepalive_frames(self) -> None:
        t, session, _, _ = _make_transport()
        mock_ws, _frames = _fed_ws()
        session.ws_connect = AsyncMock(return_value=mock_ws)

        with patch("aionanit.ws.transport._KEEPALIVE_INTERVAL", 0):
            await t.async_connect_cloud("cam1", "tok1")
            await _drain()

        mock_ws.send_bytes.assert_awaited_with(build_keepalive())
        await t.async_close()

    async def test_send_failure_closes_and_reconnects(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        t, session, _, _ = _make_transport()
        mock_ws, _frames = _fed_ws()
        mock_ws.send_bytes = AsyncMock(side_effect=ConnectionResetError("gone"))
        session.ws_connect = AsyncMock(return_value=mock_ws)

        with patch("aionanit.ws.transport._KEEPALIVE_INTERVAL", 0):
            await t.async_connect_cloud("cam1", "tok1")
            t._reconnect_loop = AsyncMock()
            await _drain()

        assert "Keepalive send failed" in caplog.text
        mock_ws.close.assert_awaited()
        assert t._keepalive_task is not None and t._keepalive_task.done()
        t._reconnect_loop.assert_awaited_once()

        await t.async_close()


class TestReconnectBackoff:
    async def test_backs_off_between_failed_attempts(self) -> None:
        t, session, _, conn_cb = _make_transport()
        t._url = "wss://api.nanit.com/focus/cameras/cam1/user_connect"
        t._headers = {"Authorization": "Bearer token"}
        t._transport_kind = TransportKind.CLOUD
        t._closed = False

        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = False
        mock_ws.__aiter__ = MagicMock(return_value=iter([]))
        session.ws_connect = AsyncMock(
            side_effect=[aiohttp.ClientError("down"), TimeoutError(), mock_ws]
        )
        sleeps: list[float] = []

        async def _record_sleep(delay: float) -> None:
            sleeps.append(delay)

        t._reconnect_task = asyncio.current_task()
        with (
            patch("aionanit.ws.transport.asyncio.sleep", side_effect=_record_sleep),
            patch("aionanit.ws.transport.random.random", return_value=0.5),
        ):
            await t._reconnect_loop()

        assert session.ws_connect.await_count == 3
        # The loop grows the backoff before its first sleep, so the first wait is
        # already one step up from _INITIAL_BACKOFF. That is how the code works today.
        first = _INITIAL_BACKOFF * _BACKOFF_FACTOR
        assert sleeps == pytest.approx([first + 0.5, first * _BACKOFF_FACTOR + 0.5])
        assert conn_cb.call_args[0] == (ConnectionState.CONNECTED, TransportKind.CLOUD, None)

        await t.async_close()

    async def test_backoff_is_capped(self) -> None:
        t, session, _, _ = _make_transport()
        t._url = "wss://api.nanit.com/focus/cameras/cam1/user_connect"
        t._closed = False
        session.ws_connect = AsyncMock(side_effect=aiohttp.ClientError("down"))
        sleeps: list[float] = []

        async def _record_sleep(delay: float) -> None:
            sleeps.append(delay)
            if len(sleeps) == 12:
                t._closed = True

        t._reconnect_task = asyncio.current_task()
        with (
            patch("aionanit.ws.transport.asyncio.sleep", side_effect=_record_sleep),
            patch("aionanit.ws.transport.random.random", return_value=0.0),
        ):
            await t._reconnect_loop()

        assert sleeps[-1] == _MAX_BACKOFF
        assert sleeps == sorted(sleeps)

        await t.async_close()
