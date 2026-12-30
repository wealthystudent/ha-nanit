"""WebSocket transport with reconnect and keepalive for Nanit cameras."""

from __future__ import annotations

import asyncio
import logging
import random
import ssl
from collections.abc import Awaitable, Callable

import aiohttp

from aionanit.exceptions import NanitConnectionError, NanitTransportError
from aionanit.models import ConnectionState, TransportKind

from .protocol import build_keepalive

_LOGGER = logging.getLogger(__name__)

# Connection parameters — aligned with the Go reference implementation.
_KEEPALIVE_INTERVAL: float = 25.0  # seconds between protobuf keepalive msgs
_HEARTBEAT_INTERVAL: float = 60.0  # aiohttp TCP-level heartbeat
_HANDSHAKE_TIMEOUT: float = 15.0
_INITIAL_BACKOFF: float = 1.85
_BACKOFF_FACTOR: float = 1.618  # golden ratio
_MAX_BACKOFF: float = 60.0
_JITTER_MAX: float = 1.0
_STABLE_CONNECTION_SECONDS: float = 30.0
_MAX_MSG_SIZE: int = 1_048_576  # 1 MiB


def _format_error(err: BaseException) -> str:
    """Return a non-empty error description (e.g. for bare TimeoutError)."""
    text = str(err)
    return text if text else type(err).__name__


class WsTransport:
    """Manages a single WebSocket connection with reconnect and keepalive.

    Handles:
    - Connection (cloud or local URL)
    - Binary receive loop dispatching to a callback
    - Keepalive pings (protobuf KEEPALIVE message every 25 s)
    - Reconnect with exponential backoff + jitter
    - Graceful close with task cancellation
    """

    def __init__(
        self,
        session: aiohttp.ClientSession,
        on_message: Callable[[bytes], None],
        on_connection_change: Callable[[ConnectionState, TransportKind, str | None], None],
        get_headers: Callable[[], Awaitable[dict[str, str]]] | None = None,
    ) -> None:
        self._session = session
        self._on_message = on_message
        self._on_connection_change = on_connection_change
        self._get_headers = get_headers

        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._recv_task: asyncio.Task[None] | None = None
        self._keepalive_task: asyncio.Task[None] | None = None
        self._reconnect_task: asyncio.Task[None] | None = None
        self._transport_kind: TransportKind = TransportKind.NONE
        self._url: str | None = None
        self._headers: dict[str, str] = {}
        self._ssl_context: ssl.SSLContext | None = None
        self._closed: bool = False
        self._connect_lock: asyncio.Lock = asyncio.Lock()
        self._generation: int = 0
        self._close_count: int = 0
        self._last_received_at: float = 0.0
        self._connected_at: float | None = None
        self._reconnect_backoff: float = _INITIAL_BACKOFF

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        """True when the WebSocket is open."""
        return self._ws is not None and not self._ws.closed

    @property
    def transport_kind(self) -> TransportKind:
        """Current transport type (LOCAL, CLOUD, or NONE)."""
        return self._transport_kind

    @property
    def idle_seconds(self) -> float:
        """Seconds since the last received WebSocket message.

        Returns 0.0 if no message has been received yet (before first
        connection or before the first binary frame arrives).
        """
        if self._last_received_at == 0.0:
            return 0.0
        return asyncio.get_event_loop().time() - self._last_received_at

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def async_connect_cloud(self, camera_uid: str, access_token: str) -> None:
        """Connect to the Nanit cloud relay.

        URL:  wss://api.nanit.com/focus/cameras/{camera_uid}/user_connect
        Auth: Authorization: Bearer {access_token}
        """
        url = f"wss://api.nanit.com/focus/cameras/{camera_uid}/user_connect"
        headers = {"Authorization": f"Bearer {access_token}"}
        await self._async_connect(url, headers, TransportKind.CLOUD, ssl_context=None)

    async def async_connect_local(
        self,
        camera_ip: str,
        uc_token: str,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        """Connect directly to the camera on the LAN.

        URL:  wss://{camera_ip}:442
        Auth: Authorization: token {uc_token}

        If *ssl_context* is ``None`` a permissive context is created
        (self-signed cert on the camera).
        """
        url = f"wss://{camera_ip}:442"
        headers = {"Authorization": f"token {uc_token}"}
        if ssl_context is None:
            ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            ssl_context.check_hostname = False
            ssl_context.verify_mode = ssl.CERT_NONE
        await self._async_connect(url, headers, TransportKind.LOCAL, ssl_context=ssl_context)

    async def async_send(self, data: bytes) -> None:
        """Send binary data over the WebSocket.

        Raises NanitTransportError if not connected or on send failure.
        """
        if not self.connected:
            raise NanitTransportError("Not connected")
        assert self._ws is not None  # for type-checker; guarded above
        try:
            await self._ws.send_bytes(data)
        except Exception as err:
            raise NanitTransportError(f"Send failed: {err}") from err

    async def async_close(self) -> None:
        """Close connection and cancel background tasks. Idempotent."""
        self._closed = True
        self._close_count += 1
        self._generation += 1
        gen = self._generation
        await self._async_close_ws()
        if self._generation != gen:
            return
        self._transport_kind = TransportKind.NONE
        self._on_connection_change(ConnectionState.DISCONNECTED, TransportKind.NONE, None)

    async def async_force_reconnect(self) -> None:
        """Force-close the WebSocket so the recv loop triggers a reconnect.

        Unlike async_close(), this does NOT set ``_closed`` so the
        automatic reconnect loop will fire.
        """
        if self._ws is not None and not self._ws.closed:
            await self._ws.close()

    def schedule_reconnect(self) -> None:
        """Ensure a background reconnect loop is running.

        Idempotent: no-op when closed, never connected (no URL to retry),
        already connected, or a reconnect loop is already active. Callers
        use this to restore the invariant that a disconnected transport
        always has a reconnect loop driving recovery.
        """
        if self._url is None or self.connected:
            return
        self._ensure_reconnect_task()

    def _ensure_reconnect_task(self) -> None:
        """Schedule exactly one reconnect loop for concurrent failure signals."""
        if self._closed or self._connect_lock.locked():
            return
        if self._reconnect_task is not None and not self._reconnect_task.done():
            return
        self._reconnect_task = asyncio.get_running_loop().create_task(self._reconnect_loop())

    # ------------------------------------------------------------------
    # Internal — connection lifecycle
    # ------------------------------------------------------------------

    async def _async_connect(
        self,
        url: str,
        headers: dict[str, str],
        kind: TransportKind,
        ssl_context: ssl.SSLContext | None,
    ) -> None:
        close_count = self._close_count
        async with self._connect_lock:
            if self._close_count != close_count:
                raise NanitConnectionError("Transport closed during connect")
            self._generation += 1
            gen = self._generation
            self._closed = False
            await self._async_close_ws()
            if self._closed or self._generation != gen:
                raise NanitConnectionError("Transport closed during connect")
            self._url = url
            self._headers = headers
            self._ssl_context = ssl_context
            self._transport_kind = kind

            ssl_param: ssl.SSLContext | bool = ssl_context if ssl_context is not None else True
            self._on_connection_change(ConnectionState.CONNECTING, kind, None)
            try:
                async with asyncio.timeout(_HANDSHAKE_TIMEOUT):
                    ws = await self._session.ws_connect(
                        url,
                        headers=headers,
                        heartbeat=_HEARTBEAT_INTERVAL,
                        timeout=aiohttp.ClientWSTimeout(ws_close=_HANDSHAKE_TIMEOUT),
                        ssl=ssl_param,
                        max_msg_size=_MAX_MSG_SIZE,
                    )
            except Exception as err:
                msg = _format_error(err)
                if not self._closed and self._generation == gen:
                    self._on_connection_change(ConnectionState.DISCONNECTED, kind, msg)
                raise NanitConnectionError(msg) from err

            if self._closed or self._generation != gen:
                await ws.close()
                raise NanitConnectionError("Transport closed during connect")

            loop = asyncio.get_running_loop()
            now = loop.time()
            self._ws = ws
            self._last_received_at = now
            self._connected_at = now
            self._reconnect_backoff = _INITIAL_BACKOFF
            self._recv_task = loop.create_task(self._recv_loop())
            self._keepalive_task = loop.create_task(self._keepalive_loop())
            self._on_connection_change(ConnectionState.CONNECTED, kind, None)

    async def _async_close_ws(self) -> None:
        """Close WebSocket and cancel background tasks."""
        current_task = asyncio.current_task()
        for task in (self._recv_task, self._keepalive_task, self._reconnect_task):
            if task is None or task.done() or task is current_task:
                continue
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        if self._recv_task is not current_task:
            self._recv_task = None
        if self._keepalive_task is not current_task:
            self._keepalive_task = None
        if self._reconnect_task is not current_task:
            self._reconnect_task = None

        ws = self._ws
        self._ws = None
        if ws is not None and not ws.closed:
            await ws.close()

    # ------------------------------------------------------------------
    # Internal — background loops
    # ------------------------------------------------------------------

    async def _recv_loop(self) -> None:
        """Read binary frames from the WebSocket and dispatch them."""
        assert self._ws is not None
        try:
            async for msg in self._ws:
                if msg.type == aiohttp.WSMsgType.BINARY:
                    self._last_received_at = asyncio.get_event_loop().time()
                    try:
                        self._on_message(msg.data)
                    except Exception:
                        # A malformed/unexpected frame must not terminate the
                        # receive loop and take down an otherwise healthy WS.
                        _LOGGER.warning("Ignoring malformed Nanit WebSocket frame", exc_info=True)
                elif msg.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSING,
                    aiohttp.WSMsgType.CLOSED,
                ):
                    _LOGGER.debug("WebSocket closed by server")
                    break
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    _LOGGER.error("WebSocket error: %s", self._ws.exception())
                    break
        except asyncio.CancelledError:
            return
        except Exception as err:
            _LOGGER.error("Recv loop error: %s", _format_error(err))

        # If we weren't explicitly closed, attempt to reconnect.
        if not self._closed:
            self._ensure_reconnect_task()

    async def _keepalive_loop(self) -> None:
        """Send protobuf KEEPALIVE message every ``_KEEPALIVE_INTERVAL`` seconds."""
        try:
            while True:
                await asyncio.sleep(_KEEPALIVE_INTERVAL)
                if not self.connected:
                    break
                try:
                    await self.async_send(build_keepalive())
                except NanitTransportError:
                    _LOGGER.warning("Keepalive send failed, triggering reconnect")
                    if self._ws is not None and not self._ws.closed:
                        await self._ws.close()
                    self._ensure_reconnect_task()
                    break
        except asyncio.CancelledError:
            return

    async def _reconnect_loop(self) -> None:
        """Exponential-backoff reconnect loop."""
        if self._closed:
            return

        loop = asyncio.get_running_loop()
        gen = self._generation
        short_lived = (
            self._connected_at is not None
            and (loop.time() - self._connected_at) < _STABLE_CONNECTION_SECONDS
        )
        if not short_lived:
            self._reconnect_backoff = _INITIAL_BACKOFF

        while not self._closed:
            # Bail out if this loop was superseded (an inline connect or close
            # replaced or disowned it). Closing the WebSocket here would tear
            # down a session another caller just established.
            if self._reconnect_task is not asyncio.current_task() or self._generation != gen:
                return
            await self._async_close_ws()
            if (
                self._closed
                or self._reconnect_task is not asyncio.current_task()
                or self._generation != gen
            ):
                return
            self._on_connection_change(ConnectionState.RECONNECTING, self._transport_kind, None)

            if short_lived:
                short_lived = False
                wait_time = self._reconnect_backoff + random.random() * _JITTER_MAX
                self._reconnect_backoff = min(
                    self._reconnect_backoff * _BACKOFF_FACTOR, _MAX_BACKOFF
                )
                _LOGGER.info("Connection dropped quickly, reconnecting in %.1fs", wait_time)
                await asyncio.sleep(wait_time)
                if (
                    self._closed
                    or self._reconnect_task is not asyncio.current_task()
                    or self._generation != gen
                ):
                    return

            try:
                # Fetch fresh headers if callback is available.
                if self._get_headers is not None:
                    try:
                        self._headers = await self._get_headers()
                    except Exception as hdr_err:
                        _LOGGER.warning("Failed to refresh headers: %s", _format_error(hdr_err))
                if (
                    self._closed
                    or self._reconnect_task is not asyncio.current_task()
                    or self._generation != gen
                ):
                    return
                assert self._url is not None
                ssl_param: ssl.SSLContext | bool = (
                    self._ssl_context if self._ssl_context is not None else True
                )
                async with asyncio.timeout(_HANDSHAKE_TIMEOUT):
                    ws = await self._session.ws_connect(
                        self._url,
                        headers=self._headers,
                        heartbeat=_HEARTBEAT_INTERVAL,
                        timeout=aiohttp.ClientWSTimeout(ws_close=_HANDSHAKE_TIMEOUT),
                        ssl=ssl_param,
                        max_msg_size=_MAX_MSG_SIZE,
                    )
                if (
                    self._closed
                    or self._reconnect_task is not asyncio.current_task()
                    or self._generation != gen
                ):
                    await ws.close()
                    return
                now = loop.time()
                self._ws = ws
                self._last_received_at = now
                self._connected_at = now
                self._recv_task = loop.create_task(self._recv_loop())
                self._keepalive_task = loop.create_task(self._keepalive_loop())
                self._on_connection_change(ConnectionState.CONNECTED, self._transport_kind, None)
                _LOGGER.info("Reconnected successfully")
                return
            except Exception as err:
                _LOGGER.warning("Reconnect failed: %s", _format_error(err))
                if (
                    self._closed
                    or self._reconnect_task is not asyncio.current_task()
                    or self._generation != gen
                ):
                    return
                wait_time = self._reconnect_backoff + random.random() * _JITTER_MAX
                self._reconnect_backoff = min(
                    self._reconnect_backoff * _BACKOFF_FACTOR, _MAX_BACKOFF
                )
                _LOGGER.info("Reconnecting in %.1fs", wait_time)
                await asyncio.sleep(wait_time)
