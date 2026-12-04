"""Token management with proactive refresh for the Nanit API."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from .exceptions import NanitAuthError, NanitConnectionError, NanitError

if TYPE_CHECKING:
    from .rest import NanitRestClient

_LOGGER = logging.getLogger(__name__)


def _expires_at_from_jwt(access_token: str, fallback_expires_in: float) -> float:
    """Return monotonic expiry from a JWT exp claim, falling back to expires_in."""
    try:
        _header, payload, _signature = access_token.split(".", 2)
        payload += "=" * (-len(payload) % 4)
        body = json.loads(base64.urlsafe_b64decode(payload.encode()))
        exp = float(body["exp"])
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return time.monotonic() + fallback_expires_in

    return time.monotonic() + max(exp - time.time(), 0.0)


class TokenManager:
    """Manages access/refresh tokens with automatic proactive renewal.

    Does not own the REST client — caller provides it. Acquires an
    asyncio.Lock around refresh operations to prevent concurrent refreshes.
    """

    def __init__(
        self,
        rest: NanitRestClient,
        access_token: str,
        refresh_token: str,
        expires_in: float = 3600.0,
    ) -> None:
        self._rest: NanitRestClient = rest
        self._access_token: str = access_token
        self._refresh_token: str = refresh_token
        self._expires_at: float = _expires_at_from_jwt(access_token, expires_in)
        self._lock: asyncio.Lock = asyncio.Lock()
        self._callbacks: list[Callable[[str, str], None]] = []
        self._refresh_task: asyncio.Task[None] | None = None

    @property
    def access_token(self) -> str:
        return self._access_token

    @property
    def refresh_token(self) -> str:
        return self._refresh_token

    @property
    def expires_in(self) -> float:
        """Seconds until the current access token expires."""
        return max(self._expires_at - time.monotonic(), 0.0)

    async def update_tokens(
        self,
        access_token: str,
        refresh_token: str,
        expires_in: float = 3600.0,
    ) -> None:
        async with self._lock:
            self._access_token = access_token
            self._refresh_token = refresh_token
            self._expires_at = _expires_at_from_jwt(access_token, expires_in)

    async def async_get_access_token(self, min_ttl: float = 300.0) -> str:
        """Return a valid access token, refreshing when inside min_ttl.

        The default buffer is five minutes so a transient refresh failure
        leaves headroom for retries (callers naturally retry on their poll
        cadence) instead of racing the token's hard expiry.

        A caller that finds a refresh in flight waits for it. If that
        refresh fails while this caller's token still covers its
        ``min_ttl``, the caller gets its token, not the failure.
        """
        async with self._lock:
            if self._refresh_in_flight():
                try:
                    await self._async_refresh()
                except NanitError:
                    if time.monotonic() + min_ttl >= self._expires_at:
                        raise
            elif time.monotonic() + min_ttl >= self._expires_at:
                await self._async_refresh()

        return self._access_token

    async def async_force_refresh(self, failed_token: str | None = None) -> None:
        """Refresh the token pair, coalescing concurrent callers.

        ``failed_token`` is the access token the caller just saw rejected.
        When several data calls hit a 401 on the same token at once, the
        first caller through the lock performs the refresh; the rest find
        the stored token already differs from the one that failed and skip
        their redundant rotation (without this, N concurrent 401s queue N
        sequential rotations). Callbacks fire once per refresh, so the
        skipped callers don't publish again.

        Passing ``None`` refreshes unconditionally, or joins the refresh
        already in flight. A joined refresh that fails raises here, since
        the caller's token was rejected.
        """
        async with self._lock:
            if (
                failed_token is not None
                and self._access_token != failed_token
                and not self._refresh_in_flight()
            ):
                return
            await self._async_refresh()

    async def async_wait_for_refresh(self) -> None:
        """Wait for a refresh still running after its callers were cancelled.

        Call it before unsubscribing a token callback or dropping the
        manager, so the rotated pair still reaches the callbacks. A failure
        is not raised here: it reached the refresh's callers or was logged.
        """
        task = self._refresh_task
        if task is None or task.done():
            return
        with contextlib.suppress(NanitError):
            await asyncio.shield(task)

    def _refresh_in_flight(self) -> bool:
        # A task that is done but whose done callback hasn't run yet has
        # already stored its result, so it no longer counts.
        task = self._refresh_task
        return task is not None and not task.done()

    async def _async_refresh(self) -> None:
        """Run the refresh in a task that a cancelled caller can't stop.

        Nanit rotates the refresh token on every refresh. Cancelling the
        caller after the server rotated, but before the new pair is stored
        and published, would leave a dead refresh token and force reauth.
        The task always finishes, and a caller that arrives while it still
        runs (its first caller was cancelled and released the lock) waits
        for the same task instead of starting a second rotation.
        """
        task = self._refresh_task
        if task is None or task.done():
            task = asyncio.get_running_loop().create_task(self._async_refresh_and_publish())
            task.add_done_callback(self._on_refresh_done)
            self._refresh_task = task
        await asyncio.shield(task)

    def _on_refresh_done(self, task: asyncio.Task[None]) -> None:
        if self._refresh_task is task:
            self._refresh_task = None
        if task.cancelled():
            return
        # Every waiter sees the error. Retrieving it keeps a failure nobody
        # awaited (all callers cancelled) from logging as unretrieved, and
        # the debug line leaves a trace of it. The class name only, so no
        # response text reaches the log.
        exc = task.exception()
        if exc is not None:
            _LOGGER.debug("Token refresh failed: %s", type(exc).__name__)

    async def _async_refresh_and_publish(self) -> None:
        try:
            tokens = await self._rest.async_refresh_token(self._access_token, self._refresh_token)
        except (NanitAuthError, NanitConnectionError):
            raise
        except Exception as err:
            # Anything unexpected here is a transport or parsing hiccup, not
            # a credential rejection: NanitAuthError must stay reserved for
            # the explicit rejections the REST layer raises, because callers
            # translate it into a reauth prompt. Wrapping a transient error
            # (e.g. a timeout that escaped aiohttp's ClientError hierarchy)
            # as an auth failure forced users into reauth with a perfectly
            # valid refresh token.
            raise NanitConnectionError(f"Token refresh failed: {err}") from err

        self._access_token = tokens["access_token"]
        self._refresh_token = tokens["refresh_token"]
        self._expires_at = _expires_at_from_jwt(self._access_token, 3600.0)

        for callback in list(self._callbacks):
            try:
                callback(self._access_token, self._refresh_token)
            except Exception:
                # The refresh succeeded; one failing listener must neither
                # hide that from the caller nor stop the others from
                # persisting the rotated pair.
                _LOGGER.exception("Token refresh callback failed")

    def on_tokens_refreshed(self, callback: Callable[[str, str], None]) -> Callable[[], None]:
        """Register a callback invoked with (access_token, refresh_token) after refresh.

        Returns an unsubscribe function that removes the callback.
        """
        self._callbacks.append(callback)

        def _unsubscribe() -> None:
            self._callbacks.remove(callback)

        return _unsubscribe
