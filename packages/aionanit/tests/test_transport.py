"""Tests for aionanit.ws.transport — WsTransport."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from aionanit.exceptions import NanitConnectionError, NanitTransportError
from aionanit.models import ConnectionState, TransportKind
from aionanit.ws.transport import _INITIAL_BACKOFF, WsTransport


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

    async def test_connect_handshake_timeout_bounded_and_formatted(self) -> None:
        """A hanging ws_connect in _async_connect times out with a non-empty error."""
        t, session, _, conn_cb = _make_transport()

        async def _hang(*_args: object, **_kwargs: object) -> object:
            await asyncio.sleep(10)
            return AsyncMock()

        session.ws_connect = AsyncMock(side_effect=_hang)

        with (
            patch("aionanit.ws.transport._HANDSHAKE_TIMEOUT", 0.01),
            pytest.raises(NanitConnectionError, match="TimeoutError"),
        ):
            await t.async_connect_cloud("cam1", "tok1")

        last_call = conn_cb.call_args_list[-1][0]
        assert last_call[0] == ConnectionState.DISCONNECTED
        assert last_call[2] == "TimeoutError"

    async def test_reconnect_handshake_timeout_bounded_and_logs_name(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """A hanging ws_connect in _reconnect_loop times out and logs TimeoutError."""
        t, session, _, _ = _make_transport()
        t._url = "wss://api.nanit.com/focus/cameras/cam1/user_connect"
        t._headers = {"Authorization": "Bearer token"}
        t._transport_kind = TransportKind.CLOUD
        t._closed = False

        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = False
        mock_ws.__aiter__ = MagicMock(return_value=iter([]))

        attempts = 0

        async def _hang_then_succeed(*_args: object, **_kwargs: object) -> object:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                await asyncio.Event().wait()
            return mock_ws

        session.ws_connect = AsyncMock(side_effect=_hang_then_succeed)
        t._reconnect_task = asyncio.current_task()

        with (
            caplog.at_level("WARNING"),
            patch("aionanit.ws.transport._HANDSHAKE_TIMEOUT", 0.01),
            patch("aionanit.ws.transport._INITIAL_BACKOFF", 0.0),
            patch("aionanit.ws.transport._JITTER_MAX", 0.0),
        ):
            await asyncio.wait_for(t._reconnect_loop(), timeout=1.0)

        assert attempts == 2
        assert session.ws_connect.call_args[1]["ssl"] is True
        assert any("Reconnect failed: TimeoutError" in r.message for r in caplog.records)
        await t.async_close()

    async def test_immediate_close_keeps_and_grows_backoff(self) -> None:
        """A peer that accepts and immediately closes must not reset backoff or spin."""
        t, session, _, conn_cb = _make_transport()
        t._url = "wss://api.nanit.com/focus/cameras/cam1/user_connect"
        t._headers = {"Authorization": "Bearer token"}
        t._transport_kind = TransportKind.CLOUD
        t._closed = False
        t._connected_at = asyncio.get_running_loop().time()

        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = False
        mock_ws.__aiter__ = MagicMock(return_value=iter([]))
        session.ws_connect = AsyncMock(return_value=mock_ws)

        sleeps: list[float] = []
        states_at_sleep: list[ConnectionState] = []
        real_sleep = asyncio.sleep

        async def _record_sleep(delay: float) -> None:
            if delay >= 25.0:
                await real_sleep(delay)
                return
            sleeps.append(delay)
            if conn_cb.call_args_list:
                states_at_sleep.append(conn_cb.call_args_list[-1][0][0])

        with patch("aionanit.ws.transport.asyncio.sleep", side_effect=_record_sleep):
            t._reconnect_task = asyncio.current_task()
            await t._reconnect_loop()
            first_backoff = t._quick_drop_backoff
            # Simulate immediate close again and another reconnect loop entry.
            t._reconnect_task = asyncio.current_task()
            await t._reconnect_loop()
            second_backoff = t._quick_drop_backoff

        assert len(sleeps) == 2
        assert sleeps[0] >= _INITIAL_BACKOFF
        assert states_at_sleep == [ConnectionState.RECONNECTING, ConnectionState.RECONNECTING]
        assert second_backoff > first_backoff
        await t.async_close()

    async def test_outage_then_single_quick_drop_uses_initial_quick_drop_backoff(self) -> None:
        """A long outage must not inflate the backoff for a single quick drop after recovery."""
        t, session, _, _ = _make_transport()

        drop_initial = asyncio.Event()
        recovered_twice = asyncio.Event()
        hold_final = asyncio.Event()

        def _make_ws(wait_event: asyncio.Event | None = None) -> AsyncMock:
            ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
            ws.closed = False
            ws.close = AsyncMock()

            async def _aiter(_self: object = None):
                if wait_event is not None:
                    await wait_event.wait()
                if False:
                    yield None

            ws.__aiter__ = _aiter
            return ws

        ws_initial = _make_ws(drop_initial)
        ws_short = _make_ws(None)
        ws_final = _make_ws(hold_final)

        calls = 0

        async def _ws_connect(*_args: object, **_kwargs: object) -> AsyncMock:
            nonlocal calls
            calls += 1
            if calls == 1:
                return ws_initial
            if 2 <= calls <= 6:
                raise aiohttp.ClientError("outage")
            if calls == 7:
                return ws_short
            recovered_twice.set()
            return ws_final

        session.ws_connect = AsyncMock(side_effect=_ws_connect)

        sleeps: list[float] = []
        real_sleep = asyncio.sleep

        async def _record_sleep(delay: float) -> None:
            if delay >= 25.0:
                await real_sleep(delay)
                return
            sleeps.append(delay)
            await real_sleep(0)

        with (
            patch("aionanit.ws.transport.asyncio.sleep", side_effect=_record_sleep),
            patch("aionanit.ws.transport._JITTER_MAX", 0.0),
        ):
            await t.async_connect_cloud("cam1", "tok1")
            t._connected_at = asyncio.get_running_loop().time() - 35.0
            drop_initial.set()
            await asyncio.wait_for(recovered_twice.wait(), timeout=2.0)

        # 5 failed outage attempts + 1 quick-drop wait after recovery.
        assert len(sleeps) == 6
        assert sleeps[0] == pytest.approx(_INITIAL_BACKOFF)
        assert sleeps[4] > 10.0
        assert sleeps[5] == pytest.approx(_INITIAL_BACKOFF)
        hold_final.set()
        await t.async_close()

    async def test_server_accept_and_immediate_close_grows_quick_drop_backoff(self) -> None:
        """Real accept-then-close cycles through _recv_loop/_reconnect_loop grow quick-drop backoff."""
        t, session, _, _ = _make_transport()

        drop_initial = asyncio.Event()
        reached_final = asyncio.Event()
        hold_final = asyncio.Event()

        def _make_ws(wait_event: asyncio.Event | None = None) -> AsyncMock:
            ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
            ws.closed = False
            ws.close = AsyncMock()

            async def _aiter(_self: object = None):
                if wait_event is not None:
                    await wait_event.wait()
                if False:
                    yield None

            ws.__aiter__ = _aiter
            return ws

        ws_initial = _make_ws(drop_initial)
        ws_final = _make_ws(hold_final)

        calls = 0

        async def _ws_connect(*_args: object, **_kwargs: object) -> AsyncMock:
            nonlocal calls
            calls += 1
            if calls == 1:
                return ws_initial
            if calls <= 4:
                return _make_ws(None)
            reached_final.set()
            return ws_final

        session.ws_connect = AsyncMock(side_effect=_ws_connect)

        sleeps: list[float] = []
        real_sleep = asyncio.sleep

        async def _record_sleep(delay: float) -> None:
            if delay >= 25.0:
                await real_sleep(delay)
                return
            sleeps.append(delay)
            await real_sleep(0)

        with (
            patch("aionanit.ws.transport.asyncio.sleep", side_effect=_record_sleep),
            patch("aionanit.ws.transport._JITTER_MAX", 0.0),
        ):
            await t.async_connect_cloud("cam1", "tok1")
            # Initial connection was stable (>30s), so its drop reconnects immediately,
            # and the subsequent 3 immediate closes must update _connected_at and back off.
            t._connected_at = asyncio.get_running_loop().time() - 35.0
            drop_initial.set()
            await asyncio.wait_for(reached_final.wait(), timeout=2.0)

        assert calls == 5
        assert len(sleeps) == 3
        assert sleeps[0] == pytest.approx(_INITIAL_BACKOFF)
        assert sleeps[1] > sleeps[0]
        assert sleeps[2] > sleeps[1]
        hold_final.set()
        await t.async_close()

    async def test_stable_connection_drop_reconnects_without_waiting_and_resets_quick_drop_backoff(
        self,
    ) -> None:
        """A connection older than 30s reconnects immediately and resets quick-drop backoff."""
        t, session, _, _ = _make_transport()

        drop_first = asyncio.Event()
        reconnected = asyncio.Event()
        hold_second = asyncio.Event()

        def _make_ws(wait_event: asyncio.Event) -> AsyncMock:
            ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
            ws.closed = False
            ws.close = AsyncMock()

            async def _aiter(_self: object = None):
                await wait_event.wait()
                if False:
                    yield None

            ws.__aiter__ = _aiter
            return ws

        ws_first = _make_ws(drop_first)
        ws_second = _make_ws(hold_second)

        calls = 0

        async def _ws_connect(*_args: object, **_kwargs: object) -> AsyncMock:
            nonlocal calls
            calls += 1
            if calls == 1:
                return ws_first
            reconnected.set()
            return ws_second

        session.ws_connect = AsyncMock(side_effect=_ws_connect)

        sleeps: list[float] = []
        real_sleep = asyncio.sleep

        async def _record_sleep(delay: float) -> None:
            if delay >= 25.0:
                await real_sleep(delay)
                return
            sleeps.append(delay)
            await real_sleep(0)

        with patch("aionanit.ws.transport.asyncio.sleep", side_effect=_record_sleep):
            await t.async_connect_cloud("cam1", "tok1")
            t._quick_drop_backoff = 10.0
            t._connected_at = asyncio.get_running_loop().time() - 35.0
            drop_first.set()
            await asyncio.wait_for(reconnected.wait(), timeout=2.0)

        assert sleeps == []
        assert t._quick_drop_backoff == pytest.approx(_INITIAL_BACKOFF)
        hold_second.set()
        await t.async_close()

    async def test_close_during_connect_closes_socket_and_leaves_no_tasks(self) -> None:
        """Closing while _async_connect is awaiting ws_connect must not leak socket or tasks."""
        t, session, _, _ = _make_transport()
        in_handshake = asyncio.Event()
        release_handshake = asyncio.Event()

        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = False
        mock_ws.close = AsyncMock()

        async def _slow_connect(*_args: object, **_kwargs: object) -> object:
            in_handshake.set()
            await release_handshake.wait()
            return mock_ws

        session.ws_connect = AsyncMock(side_effect=_slow_connect)

        connect_task = asyncio.create_task(t.async_connect_cloud("cam1", "tok1"))
        await in_handshake.wait()
        await t.async_close()
        release_handshake.set()

        with pytest.raises(NanitConnectionError, match="closed"):
            await connect_task

        mock_ws.close.assert_awaited_once()
        assert t._ws is None
        assert t._recv_task is None
        assert t._keepalive_task is None

    async def test_schedule_reconnect_during_inline_connect_does_not_leak(self) -> None:
        """schedule_reconnect() while an inline connect is pending must not race or leak."""
        t, session, _, _ = _make_transport()
        t._url = "wss://api.nanit.com/focus/cameras/cam1/user_connect"
        in_handshake = asyncio.Event()
        release_handshake = asyncio.Event()

        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = False
        mock_ws.close = AsyncMock()
        mock_ws.__aiter__ = MagicMock(return_value=iter([]))

        async def _slow_connect(*_args: object, **_kwargs: object) -> object:
            in_handshake.set()
            await release_handshake.wait()
            return mock_ws

        session.ws_connect = AsyncMock(side_effect=_slow_connect)

        connect_task = asyncio.create_task(t.async_connect_cloud("cam1", "tok1"))
        await in_handshake.wait()
        t.schedule_reconnect()
        assert t._reconnect_task is None
        release_handshake.set()
        await connect_task

        assert session.ws_connect.await_count == 1
        await t.async_close()
        mock_ws.close.assert_awaited_once()

    async def test_close_during_connect_cleanup_does_not_reopen(self) -> None:
        """async_close() while _async_connect is awaiting old socket cleanup must win."""
        t, session, _, _ = _make_transport()
        in_cleanup = asyncio.Event()
        release_cleanup = asyncio.Event()

        old_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        old_ws.closed = False

        async def _slow_close() -> None:
            in_cleanup.set()
            await release_cleanup.wait()
            old_ws.closed = True

        old_ws.close = AsyncMock(side_effect=_slow_close)
        t._ws = old_ws

        new_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        new_ws.closed = False
        new_ws.close = AsyncMock()
        session.ws_connect = AsyncMock(return_value=new_ws)

        connect_task = asyncio.create_task(t.async_connect_cloud("cam1", "tok1"))
        await in_cleanup.wait()
        await t.async_close()
        release_cleanup.set()

        with pytest.raises(NanitConnectionError, match="closed"):
            await connect_task

        assert t.connected is False
        assert t._closed is True
        session.ws_connect.assert_not_awaited()

    async def test_stale_close_does_not_overwrite_newer_connect_state(self) -> None:
        """An older async_close() finishing after a newer connect must not publish DISCONNECTED."""
        t, session, _, conn_cb = _make_transport()
        in_old_close = asyncio.Event()
        release_old_close = asyncio.Event()

        old_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        old_ws.closed = False

        async def _slow_close() -> None:
            in_old_close.set()
            await release_old_close.wait()
            old_ws.closed = True

        old_ws.close = AsyncMock(side_effect=_slow_close)
        t._ws = old_ws

        new_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        new_ws.closed = False
        new_ws.close = AsyncMock()
        hold_new = asyncio.Event()

        async def _hold_open(_self: object = None):
            await hold_new.wait()
            if False:
                yield None

        new_ws.__aiter__ = _hold_open
        session.ws_connect = AsyncMock(return_value=new_ws)

        close_task = asyncio.create_task(t.async_close())
        await in_old_close.wait()
        await t.async_connect_cloud("cam1", "tok1")
        release_old_close.set()
        await close_task

        assert t.connected is True
        assert t.transport_kind == TransportKind.CLOUD
        assert conn_cb.call_args_list[-1][0] == (
            ConnectionState.CONNECTED,
            TransportKind.CLOUD,
            None,
        )
        hold_new.set()
        await t.async_close()

    async def test_stale_close_waiting_on_old_task_does_not_close_newer_socket(self) -> None:
        """An older async_close() awaiting task cancellation must not close a newer connect's socket."""
        t, session, _, _ = _make_transport()
        in_task_cleanup = asyncio.Event()
        release_task_cleanup = asyncio.Event()

        old_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        old_ws.closed = False
        old_ws.close = AsyncMock()
        t._ws = old_ws

        async def _slow_cancelled_task() -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                in_task_cleanup.set()
                await release_task_cleanup.wait()
                raise

        t._recv_task = asyncio.create_task(_slow_cancelled_task())
        await asyncio.sleep(0)

        new_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        new_ws.closed = False
        new_ws.close = AsyncMock()
        hold_new = asyncio.Event()

        async def _hold_open(_self: object = None):
            await hold_new.wait()
            if False:
                yield None

        new_ws.__aiter__ = _hold_open
        session.ws_connect = AsyncMock(return_value=new_ws)

        close_task = asyncio.create_task(t.async_close())
        await in_task_cleanup.wait()
        await t.async_connect_cloud("cam1", "tok1")
        release_task_cleanup.set()
        await close_task

        assert t.connected is True
        assert t._ws is new_ws
        old_ws.close.assert_awaited_once()
        new_ws.close.assert_not_awaited()
        hold_new.set()
        await t.async_close()

    async def test_failed_handshake_after_close_does_not_overwrite_close_state(self) -> None:
        """A handshake failing after async_close() must not emit a stale DISCONNECTED error."""
        t, session, _, conn_cb = _make_transport()
        in_handshake = asyncio.Event()
        release_handshake = asyncio.Event()

        async def _slow_failing_connect(*_args: object, **_kwargs: object) -> object:
            in_handshake.set()
            await release_handshake.wait()
            raise aiohttp.ClientError("stale handshake failure")

        session.ws_connect = AsyncMock(side_effect=_slow_failing_connect)

        connect_task = asyncio.create_task(t.async_connect_cloud("cam1", "tok1"))
        await in_handshake.wait()
        await t.async_close()
        release_handshake.set()

        with pytest.raises(NanitConnectionError, match="stale handshake failure"):
            await connect_task

        assert conn_cb.call_args_list[-1][0] == (
            ConnectionState.DISCONNECTED,
            TransportKind.NONE,
            None,
        )

    async def test_queued_connect_before_close_is_rejected_and_later_connect_succeeds(
        self,
    ) -> None:
        """A connect queued before async_close() must not reopen; a connect after close can."""
        t, session, _, _ = _make_transport()
        in_first_handshake = asyncio.Event()
        release_first_handshake = asyncio.Event()

        first_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        first_ws.closed = False
        first_ws.close = AsyncMock()

        after_close_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        after_close_ws.closed = False
        after_close_ws.close = AsyncMock()
        after_close_ws.__aiter__ = MagicMock(return_value=iter([]))

        call_count = 0

        async def _ws_connect(*_args: object, **_kwargs: object) -> object:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                in_first_handshake.set()
                await release_first_handshake.wait()
                return first_ws
            return after_close_ws

        session.ws_connect = AsyncMock(side_effect=_ws_connect)

        first_task = asyncio.create_task(t.async_connect_cloud("cam1", "tok1"))
        await in_first_handshake.wait()
        queued_task = asyncio.create_task(t.async_connect_cloud("cam1", "tok2"))
        await asyncio.sleep(0)
        await t.async_close()
        release_first_handshake.set()

        with pytest.raises(NanitConnectionError, match="closed"):
            await first_task
        with pytest.raises(NanitConnectionError, match="closed"):
            await queued_task

        assert t.connected is False
        assert call_count == 1

        # A fresh connect started after async_close() still succeeds.
        await t.async_connect_cloud("cam1", "tok3")
        assert t.connected is True
        await t.async_close()

    async def test_cancelled_queued_connect_does_not_abort_active_connect(self) -> None:
        """Cancelling a queued connect must not abort an in-flight connect."""
        t, session, _, _ = _make_transport()
        in_handshake = asyncio.Event()
        release_handshake = asyncio.Event()

        mock_ws = AsyncMock(spec=aiohttp.ClientWebSocketResponse)
        mock_ws.closed = False
        mock_ws.close = AsyncMock()
        mock_ws.__aiter__ = MagicMock(return_value=iter([]))

        async def _slow_connect(*_args: object, **_kwargs: object) -> object:
            in_handshake.set()
            await release_handshake.wait()
            return mock_ws

        session.ws_connect = AsyncMock(side_effect=_slow_connect)

        first_task = asyncio.create_task(t.async_connect_cloud("cam1", "tok1"))
        await in_handshake.wait()
        queued_task = asyncio.create_task(t.async_connect_cloud("cam1", "tok2"))
        await asyncio.sleep(0)
        queued_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued_task

        release_handshake.set()
        await first_task

        assert t.connected is True
        mock_ws.close.assert_not_awaited()
        await t.async_close()
