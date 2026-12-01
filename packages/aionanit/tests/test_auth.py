"""Tests for TokenManager — refresh logic, expiry, concurrency, callbacks."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
from collections.abc import Coroutine
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from aionanit.auth import TokenManager
from aionanit.exceptions import NanitAuthError, NanitConnectionError


def _jwt_with_exp(exp: int) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).rstrip(b"=").decode()
    return f"header.{payload}.sig"


@pytest.fixture
def mock_rest() -> MagicMock:
    rest = MagicMock()
    rest.async_refresh_token = AsyncMock(
        return_value={
            "access_token": "new_access",
            "refresh_token": "new_refresh",
        }
    )
    return rest


@pytest.fixture
def token_manager(mock_rest: MagicMock) -> TokenManager:
    return TokenManager(
        rest=mock_rest,
        access_token="initial_access",
        refresh_token="initial_refresh",
        expires_in=3600.0,
    )


class TestGetAccessToken:
    async def test_returns_current_token_when_not_expired(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        token = await token_manager.async_get_access_token()
        assert token == "initial_access"
        mock_rest.async_refresh_token.assert_not_called()

    async def test_refreshes_when_expired(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        # Set expires_at to now (already expired)
        token_manager._expires_at = time.monotonic() - 1
        token = await token_manager.async_get_access_token()
        assert token == "new_access"
        mock_rest.async_refresh_token.assert_called_once_with("initial_access", "initial_refresh")

    async def test_refreshes_when_within_min_ttl(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        # Set expires_at to 30s from now, but min_ttl is 60s
        token_manager._expires_at = time.monotonic() + 30
        token = await token_manager.async_get_access_token(min_ttl=60.0)
        assert token == "new_access"
        mock_rest.async_refresh_token.assert_called_once()

    async def test_does_not_refresh_when_outside_min_ttl(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        # 120s remaining, 60s min_ttl — should not refresh
        token_manager._expires_at = time.monotonic() + 120
        token = await token_manager.async_get_access_token(min_ttl=60.0)
        assert token == "initial_access"
        mock_rest.async_refresh_token.assert_not_called()


class TestConcurrentRefresh:
    async def test_concurrent_calls_only_refresh_once(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        token_manager._expires_at = time.monotonic() - 1

        # Add a small delay to the refresh to simulate real I/O
        original_return = mock_rest.async_refresh_token.return_value

        async def slow_refresh(*args, **kwargs):
            await asyncio.sleep(0.05)
            return original_return

        mock_rest.async_refresh_token.side_effect = slow_refresh

        results = await asyncio.gather(
            token_manager.async_get_access_token(),
            token_manager.async_get_access_token(),
            token_manager.async_get_access_token(),
        )

        assert all(r == "new_access" for r in results)
        assert mock_rest.async_refresh_token.call_count == 1


class TestForceRefresh:
    async def test_force_refresh_updates_tokens(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        await token_manager.async_force_refresh()
        assert token_manager.access_token == "new_access"
        assert token_manager.refresh_token == "new_refresh"
        mock_rest.async_refresh_token.assert_called_once()

    async def test_force_refresh_with_matching_failed_token_refreshes(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        callback = MagicMock()
        token_manager.on_tokens_refreshed(callback)

        await token_manager.async_force_refresh(failed_token="initial_access")

        assert token_manager.access_token == "new_access"
        mock_rest.async_refresh_token.assert_called_once()
        # The winner MUST publish the fresh pair — callers persist tokens
        # from this callback, and a silently dropped rotation leaves a dead
        # refresh token in storage for the next restart.
        callback.assert_called_once_with("new_access", "new_refresh")

    async def test_force_refresh_skips_when_token_already_rotated(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        """A caller whose failed token was already replaced must not rotate again.

        The skipped caller also must not re-fire callbacks — the caller
        that performed the refresh already published the fresh pair.
        """
        callback = MagicMock()
        token_manager.on_tokens_refreshed(callback)

        await token_manager.async_force_refresh(failed_token="stale_access")

        assert token_manager.access_token == "initial_access"
        assert token_manager.refresh_token == "initial_refresh"
        mock_rest.async_refresh_token.assert_not_called()
        callback.assert_not_called()

    async def test_concurrent_force_refresh_rotates_once(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        """N callers that all saw the same token fail produce ONE rotation."""

        async def slow_refresh(*args, **kwargs):
            await asyncio.sleep(0.05)
            return {"access_token": "new_access", "refresh_token": "new_refresh"}

        mock_rest.async_refresh_token.side_effect = slow_refresh

        await asyncio.gather(
            token_manager.async_force_refresh(failed_token="initial_access"),
            token_manager.async_force_refresh(failed_token="initial_access"),
            token_manager.async_force_refresh(failed_token="initial_access"),
        )

        assert token_manager.access_token == "new_access"
        assert mock_rest.async_refresh_token.call_count == 1

    async def test_failed_refresh_leaves_next_caller_to_retry(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        """A winner whose refresh fails must not make later callers skip.

        The failed refresh leaves the token unchanged, so a queued caller
        holding the same failed token performs its own refresh. Coalescing
        suppresses redundant successes, never legitimate retries.
        """
        mock_rest.async_refresh_token.side_effect = [
            NanitConnectionError("dns down"),
            {"access_token": "new_access", "refresh_token": "new_refresh"},
        ]

        with pytest.raises(NanitConnectionError):
            await token_manager.async_force_refresh(failed_token="initial_access")

        await token_manager.async_force_refresh(failed_token="initial_access")

        assert token_manager.access_token == "new_access"
        assert mock_rest.async_refresh_token.call_count == 2


class TestUpdateTokens:
    async def test_update_tokens_sets_new_values(self, token_manager: TokenManager) -> None:
        await token_manager.update_tokens("manual_access", "manual_refresh", 1800.0)
        assert token_manager.access_token == "manual_access"
        assert token_manager.refresh_token == "manual_refresh"

    async def test_update_tokens_uses_jwt_exp_when_present(self, mock_rest: MagicMock) -> None:
        now = int(time.time())
        token = _jwt_with_exp(now + 7200)
        manager = TokenManager(mock_rest, "initial", "refresh", expires_in=3600.0)

        await manager.update_tokens(token, "manual_refresh", 1800.0)

        assert 7000 <= manager.expires_in <= 7200

    async def test_refresh_uses_jwt_exp_when_present(self, mock_rest: MagicMock) -> None:
        now = int(time.time())
        token = _jwt_with_exp(now + 7200)
        mock_rest.async_refresh_token.return_value = {
            "access_token": token,
            "refresh_token": "new_refresh",
        }
        manager = TokenManager(mock_rest, "initial", "refresh", expires_in=0.0)

        await manager.async_get_access_token()

        assert 7000 <= manager.expires_in <= 7200


class TestCallbacks:
    async def test_callback_invoked_on_refresh(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        callback = MagicMock()
        token_manager.on_tokens_refreshed(callback)
        token_manager._expires_at = time.monotonic() - 1

        await token_manager.async_get_access_token()

        callback.assert_called_once_with("new_access", "new_refresh")

    async def test_multiple_callbacks_all_invoked(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        cb1 = MagicMock()
        cb2 = MagicMock()
        token_manager.on_tokens_refreshed(cb1)
        token_manager.on_tokens_refreshed(cb2)
        token_manager._expires_at = time.monotonic() - 1

        await token_manager.async_get_access_token()

        cb1.assert_called_once_with("new_access", "new_refresh")
        cb2.assert_called_once_with("new_access", "new_refresh")

    async def test_unsubscribe_removes_callback(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        callback = MagicMock()
        unsubscribe = token_manager.on_tokens_refreshed(callback)
        unsubscribe()
        token_manager._expires_at = time.monotonic() - 1

        await token_manager.async_get_access_token()

        callback.assert_not_called()

    async def test_raising_callback_does_not_skip_the_rest(
        self,
        token_manager: TokenManager,
        mock_rest: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A failing callback must not hide a successful refresh or skip persistence."""
        failing = MagicMock(side_effect=RuntimeError("boom"))
        persist = MagicMock()
        token_manager.on_tokens_refreshed(failing)
        token_manager.on_tokens_refreshed(persist)
        token_manager._expires_at = time.monotonic() - 1

        token = await token_manager.async_get_access_token()

        assert token == "new_access"
        failing.assert_called_once_with("new_access", "new_refresh")
        persist.assert_called_once_with("new_access", "new_refresh")
        assert "Token refresh callback failed" in caplog.text

    async def test_raising_callback_on_force_refresh(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        failing = MagicMock(side_effect=RuntimeError("boom"))
        persist = MagicMock()
        token_manager.on_tokens_refreshed(failing)
        token_manager.on_tokens_refreshed(persist)

        await token_manager.async_force_refresh(failed_token="initial_access")

        assert token_manager.refresh_token == "new_refresh"
        persist.assert_called_once_with("new_access", "new_refresh")


class TestCancelledRefresh:
    """Nanit rotates the refresh token on every refresh, so a refresh must finish.

    If the caller is cancelled after the server rotated the pair, dropping
    the response leaves a dead refresh token and the account needs reauth.
    """

    @staticmethod
    def _gated_refresh(mock_rest: MagicMock) -> tuple[asyncio.Event, asyncio.Event]:
        started = asyncio.Event()
        release = asyncio.Event()

        async def gated(*args, **kwargs):
            started.set()
            await release.wait()
            return {"access_token": "new_access", "refresh_token": "new_refresh"}

        mock_rest.async_refresh_token.side_effect = gated
        return started, release

    async def test_cancelled_caller_still_stores_and_publishes(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        started, release = self._gated_refresh(mock_rest)
        published = asyncio.Event()
        callback = MagicMock(side_effect=lambda *_: published.set())
        token_manager.on_tokens_refreshed(callback)
        token_manager._expires_at = time.monotonic() - 1

        caller = asyncio.create_task(token_manager.async_get_access_token())
        await started.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        release.set()
        await asyncio.wait_for(published.wait(), 1)

        assert token_manager.access_token == "new_access"
        assert token_manager.refresh_token == "new_refresh"
        callback.assert_called_once_with("new_access", "new_refresh")

    async def test_cancelled_force_refresh_still_stores(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        started, release = self._gated_refresh(mock_rest)
        published = asyncio.Event()
        callback = MagicMock(side_effect=lambda *_: published.set())
        token_manager.on_tokens_refreshed(callback)

        caller = asyncio.create_task(token_manager.async_force_refresh("initial_access"))
        await started.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        release.set()
        await asyncio.wait_for(published.wait(), 1)

        assert token_manager.refresh_token == "new_refresh"
        callback.assert_called_once_with("new_access", "new_refresh")

    async def test_next_caller_joins_the_refresh_in_flight(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        """A caller after a cancelled one waits for the same rotation, not a second."""
        started, release = self._gated_refresh(mock_rest)
        callback = MagicMock()
        token_manager.on_tokens_refreshed(callback)
        token_manager._expires_at = time.monotonic() - 1

        first = asyncio.create_task(token_manager.async_get_access_token())
        await started.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first

        second = asyncio.create_task(token_manager.async_get_access_token())
        third = asyncio.create_task(token_manager.async_force_refresh("initial_access"))
        await asyncio.sleep(0)
        release.set()

        assert await second == "new_access"
        await third
        assert mock_rest.async_refresh_token.call_count == 1
        callback.assert_called_once_with("new_access", "new_refresh")

    async def test_failed_orphan_refresh_lets_next_caller_retry(
        self,
        token_manager: TokenManager,
        mock_rest: MagicMock,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="aionanit.auth")
        started, release = self._gated_failure(mock_rest)
        token_manager._expires_at = time.monotonic() - 1

        await self._orphan(token_manager.async_get_access_token(), started)
        task = token_manager._refresh_task
        assert task is not None
        release.set()
        await asyncio.wait([task])

        assert isinstance(task.exception(), NanitConnectionError)
        assert token_manager._refresh_task is None
        assert "Token refresh failed: NanitConnectionError" in caplog.text
        assert "dns down" not in caplog.text

        mock_rest.async_refresh_token.side_effect = None
        assert await token_manager.async_get_access_token() == "new_access"
        assert mock_rest.async_refresh_token.call_count == 2

    async def test_waiter_queued_as_refresh_finishes_does_not_rotate_again(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        """A lock waiter that runs before the done callback sees a finished task."""
        started, release = self._gated_refresh(mock_rest)
        callback = MagicMock()
        token_manager.on_tokens_refreshed(callback)
        token_manager._expires_at = time.monotonic() - 1

        first = asyncio.create_task(token_manager.async_get_access_token())
        await started.wait()
        second = asyncio.create_task(token_manager.async_get_access_token())
        await asyncio.sleep(0)
        first.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await first

        assert await second == "new_access"
        assert mock_rest.async_refresh_token.call_count == 1
        callback.assert_called_once_with("new_access", "new_refresh")

    async def test_joiner_with_valid_token_gets_it_when_orphan_fails(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        """Only a caller that needed the refresh sees the joined failure."""
        started, release = self._gated_failure(mock_rest)
        token_manager._expires_at = time.monotonic() + 200

        await self._orphan(token_manager.async_get_access_token(min_ttl=300), started)
        relaxed = asyncio.create_task(token_manager.async_get_access_token(min_ttl=60))
        strict = asyncio.create_task(token_manager.async_get_access_token(min_ttl=300))
        await asyncio.sleep(0)
        release.set()

        assert await relaxed == "initial_access"
        with pytest.raises(NanitConnectionError):
            await strict
        assert mock_rest.async_refresh_token.call_count == 2

    async def test_force_refresh_joining_a_failed_orphan_raises(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        started, release = self._gated_failure(mock_rest)
        token_manager._expires_at = time.monotonic() + 200

        await self._orphan(token_manager.async_get_access_token(min_ttl=300), started)
        forced = asyncio.create_task(token_manager.async_force_refresh("other_token"))
        await asyncio.sleep(0)
        release.set()

        with pytest.raises(NanitConnectionError):
            await forced
        assert mock_rest.async_refresh_token.call_count == 1

    @staticmethod
    def _gated_failure(mock_rest: MagicMock) -> tuple[asyncio.Event, asyncio.Event]:
        started = asyncio.Event()
        release = asyncio.Event()

        async def gated_fail(*args, **kwargs):
            started.set()
            await release.wait()
            raise NanitConnectionError("dns down")

        mock_rest.async_refresh_token.side_effect = gated_fail
        return started, release

    @staticmethod
    async def _orphan(call: Coroutine[Any, Any, object], started: asyncio.Event) -> None:
        """Start a refresh through ``call`` and cancel its caller mid request."""
        caller = asyncio.create_task(call)
        await started.wait()
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller


class TestWaitForRefresh:
    async def test_returns_at_once_without_a_refresh(self, token_manager: TokenManager) -> None:
        await token_manager.async_wait_for_refresh()

    async def test_waits_for_the_orphan_to_publish(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        started, release = TestCancelledRefresh._gated_refresh(mock_rest)
        callback = MagicMock()
        token_manager.on_tokens_refreshed(callback)

        await TestCancelledRefresh._orphan(token_manager.async_force_refresh(), started)
        waiter = asyncio.create_task(token_manager.async_wait_for_refresh())
        await asyncio.sleep(0)
        assert not waiter.done()
        release.set()
        await waiter

        callback.assert_called_once_with("new_access", "new_refresh")
        assert token_manager.refresh_token == "new_refresh"

    async def test_swallows_the_orphan_failure(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        started, release = TestCancelledRefresh._gated_failure(mock_rest)

        await TestCancelledRefresh._orphan(token_manager.async_force_refresh(), started)
        waiter = asyncio.create_task(token_manager.async_wait_for_refresh())
        await asyncio.sleep(0)
        release.set()
        await waiter

        assert token_manager.refresh_token == "initial_refresh"


class TestRefreshFailure:
    async def test_auth_error_propagated(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        mock_rest.async_refresh_token.side_effect = NanitAuthError("Refresh token expired")
        token_manager._expires_at = time.monotonic() - 1

        with pytest.raises(NanitAuthError, match="Refresh token expired"):
            await token_manager.async_get_access_token()

    async def test_unexpected_error_wrapped_in_connection_error(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        """Unexpected refresh errors are transient, never a credential rejection.

        Wrapping them as NanitAuthError forced users into reauth with a
        perfectly valid refresh token (observed live: a refresh timeout
        during a DNS outage produced a spurious reauth prompt).
        """
        mock_rest.async_refresh_token.side_effect = RuntimeError("network down")
        token_manager._expires_at = time.monotonic() - 1

        with pytest.raises(NanitConnectionError, match="Token refresh failed"):
            await token_manager.async_get_access_token()

    async def test_refresh_timeout_wrapped_in_connection_error(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        mock_rest.async_refresh_token.side_effect = TimeoutError()
        token_manager._expires_at = time.monotonic() - 1

        with pytest.raises(NanitConnectionError):
            await token_manager.async_get_access_token()

    async def test_connection_error_propagated(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        mock_rest.async_refresh_token.side_effect = NanitConnectionError("dns down")
        token_manager._expires_at = time.monotonic() - 1

        with pytest.raises(NanitConnectionError, match="dns down"):
            await token_manager.async_get_access_token()

    async def test_connection_error_not_wrapped_in_auth_error(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        """A network failure during refresh must not masquerade as an auth
        failure — callers map NanitAuthError to a reauth flow."""
        mock_rest.async_refresh_token.side_effect = NanitConnectionError("network down")
        token_manager._expires_at = time.monotonic() - 1

        with pytest.raises(NanitConnectionError, match="network down"):
            await token_manager.async_get_access_token()

    async def test_tokens_unchanged_after_failure(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        mock_rest.async_refresh_token.side_effect = NanitAuthError("expired")
        token_manager._expires_at = time.monotonic() - 1

        with pytest.raises(NanitAuthError):
            await token_manager.async_get_access_token()

        assert token_manager.access_token == "initial_access"
        assert token_manager.refresh_token == "initial_refresh"


class TestProactiveBuffer:
    async def test_refreshes_inside_five_minute_buffer(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        """The default buffer refreshes with retry headroom, not last-minute."""
        token_manager._expires_at = time.monotonic() + 200.0
        token = await token_manager.async_get_access_token()
        assert token == "new_access"
        mock_rest.async_refresh_token.assert_called_once()

    async def test_no_refresh_outside_buffer(
        self, token_manager: TokenManager, mock_rest: MagicMock
    ) -> None:
        token_manager._expires_at = time.monotonic() + 400.0
        token = await token_manager.async_get_access_token()
        assert token == "initial_access"
        mock_rest.async_refresh_token.assert_not_called()
