"""Top-level entrypoint for the aionanit library."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import TypeVar

import aiohttp

from .auth import TokenManager
from .camera import NanitCamera
from .exceptions import NanitAuthError
from .models import (
    AccountSpeaker,
    ActivityEvent,
    ActivityFeed,
    BabiesFetch,
    Baby,
    CareLog,
    CareLogDetailFetch,
    CareLogFetch,
    CloudEvent,
    NewCareLog,
    SpeakerCandidate,
)
from .rest import NanitRestClient

_LOGGER = logging.getLogger(__name__)
_T = TypeVar("_T")


class NanitClient:
    """Top-level entrypoint. Creates/manages NanitCamera instances.

    Owns the REST client and TokenManager, delegates camera lifecycle
    to individual NanitCamera objects.

    The caller owns the aiohttp.ClientSession and must close it
    independently.
    """

    def __init__(self, session: aiohttp.ClientSession) -> None:
        self._session: aiohttp.ClientSession = session
        self._rest: NanitRestClient = NanitRestClient(session)
        self._token_manager: TokenManager | None = None
        self._cameras: dict[str, NanitCamera] = {}

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def token_manager(self) -> TokenManager | None:
        """Return the current token manager, or None if not authenticated."""
        return self._token_manager

    @property
    def rest_client(self) -> NanitRestClient:
        """Return the underlying REST client."""
        return self._rest

    @property
    def session(self) -> aiohttp.ClientSession:
        """Return the underlying aiohttp session."""
        return self._session

    # ------------------------------------------------------------------
    # Auth
    # ------------------------------------------------------------------

    async def async_login(self, email: str, password: str) -> dict[str, str]:
        """Login via REST API and create a TokenManager.

        Returns the raw token dict: {"access_token": ..., "refresh_token": ...}.

        Raises:
            NanitMfaRequiredError: If MFA is required.
            NanitAuthError: If credentials are invalid.
            NanitConnectionError: If the API is unreachable.

        """
        tokens = await self._rest.async_login(email, password)
        self._token_manager = TokenManager(
            self._rest,
            tokens["access_token"],
            tokens["refresh_token"],
        )
        return tokens

    async def async_verify_mfa(
        self,
        email: str,
        password: str,
        mfa_token: str,
        mfa_code: str,
    ) -> dict[str, str]:
        """Complete MFA verification and create a TokenManager.

        Returns the raw token dict: {"access_token": ..., "refresh_token": ...}.

        Raises:
            NanitAuthError: If MFA code is invalid.
            NanitConnectionError: If the API is unreachable.

        """
        tokens = await self._rest.async_login_mfa(email, password, mfa_token, mfa_code)
        self._token_manager = TokenManager(
            self._rest,
            tokens["access_token"],
            tokens["refresh_token"],
        )
        return tokens

    def restore_tokens(self, access_token: str, refresh_token: str) -> None:
        """Restore tokens from storage without a login call.

        Creates a TokenManager from previously persisted tokens.
        ``expires_in=0`` forces the first call to
        ``async_get_access_token`` to trigger a refresh, preventing use
        of a potentially expired access token after HA restarts.
        """
        self._token_manager = TokenManager(
            self._rest,
            access_token,
            refresh_token,
            expires_in=0,
        )

    # ------------------------------------------------------------------
    # Babies
    # ------------------------------------------------------------------

    async def async_get_babies(self) -> list[Baby]:
        """Fetch babies from the Nanit cloud API.

        Retries once on a mid-token-life 401 by refreshing the token.

        Raises:
            NanitAuthError: If not authenticated or token is invalid after retry.
            NanitConnectionError: If the API is unreachable.

        """
        return await self._async_with_retry(
            lambda token: self._rest.async_get_babies(token),
        )

    async def async_get_babies_result(self) -> BabiesFetch:
        """Fetch babies like ``async_get_babies``, with how many rows were skipped.

        A skipped row means the list is not the whole account. Retries once
        on a mid-token-life 401 by refreshing the token.
        """
        return await self._async_with_retry(
            lambda token: self._rest.async_get_babies_result(token),
        )

    async def async_get_events(self, baby_uid: str, limit: int = 20) -> list[CloudEvent]:
        """Fetch cloud events for a baby.

        Retries once on a mid-token-life 401 by refreshing the token.
        """
        return await self._async_with_retry(
            lambda token: self._rest.async_get_events(token, baby_uid, limit),
        )

    async def async_get_activity_events(
        self, baby_uid: str, limit: int = 25
    ) -> list[ActivityEvent]:
        """Fetch the newest entries of a baby's activity timeline, oldest first.

        Retries once on a mid-token-life 401 by refreshing the token.
        """
        return await self._async_with_retry(
            lambda token: self._rest.async_get_activity_events(token, baby_uid, limit),
        )

    async def async_get_activity_feed(self, baby_uid: str, start: int, end: int) -> ActivityFeed:
        """Fetch a baby's activity timeline entries between two Unix times, oldest first.

        Retries once on a mid-token-life 401 by refreshing the token.
        """
        return await self._async_with_retry(
            lambda token: self._rest.async_get_activity_feed(token, baby_uid, start, end),
        )

    async def async_get_calendar(self, baby_uid: str, start: int, end: int) -> list[CareLog]:
        """Fetch a baby's Care Logs and camera sleep sessions between two Unix times.

        Retries once on a mid-token-life 401 by refreshing the token.
        """
        return await self._async_with_retry(
            lambda token: self._rest.async_get_calendar(token, baby_uid, start, end),
        )

    async def async_get_calendar_result(self, baby_uid: str, start: int, end: int) -> CareLogFetch:
        """Fetch what ``async_get_calendar`` does, with the range and how many rows were skipped.

        Retries once on a mid-token-life 401 by refreshing the token.
        """
        return await self._async_with_retry(
            lambda token: self._rest.async_get_calendar_result(token, baby_uid, start, end),
        )

    async def async_get_calendar_details(
        self, baby_uid: str, start: int, end: int
    ) -> CareLogDetailFetch:
        """Fetch a baby's calendar keeping each entry's note and who logged it.

        Notes and names are personal data: use this only where they are
        meant to be shown, and ``async_get_calendar`` everywhere else.
        Retries once on a mid-token-life 401 by refreshing the token.
        """
        return await self._async_with_retry(
            lambda token: self._rest.async_get_calendar_details(token, baby_uid, start, end),
        )

    async def async_get_access_token(self) -> str:
        """Return a valid access token, renewing it when it is about to expire.

        For ``async_add_care_log``, so that a failed renewal can be told from
        a failed request.

        Raises:
            NanitAuthError: If not authenticated, or the sign-in was rejected.
            NanitConnectionError: If the token could not be renewed.

        """
        if self._token_manager is None:
            raise NanitAuthError("Not authenticated — call async_login first")
        return await self._token_manager.async_get_access_token()

    async def async_add_care_log(
        self, access_token: str, baby_uid: str, entry: NewCareLog
    ) -> CareLog | None:
        """Add one entry to a baby's Care Logs (see ``NanitRestClient.async_add_care_log``).

        Unlike the methods that read, this takes the token and is never
        retried, not even after a 401: a second request could add the entry
        twice. A rejected token is renewed by the next request instead.
        """
        try:
            return await self._rest.async_add_care_log(access_token, baby_uid, entry)
        except NanitAuthError:
            if self._token_manager is not None:
                self._token_manager.reject(access_token)
            raise

    async def async_get_speaker_candidates(self, baby_uid: str) -> list[SpeakerCandidate]:
        """List every Sound & Light Machine on the account with its pairing status.

        Retries once on a mid-token-life 401 by refreshing the token.
        """
        return await self._async_with_retry(
            lambda token: self._rest.async_get_speaker_candidates(token, baby_uid),
        )

    async def async_get_account_speakers(self) -> list[AccountSpeaker]:
        """List every Sound & Light Machine on the account, with no baby needed.

        Retries once on a mid-token-life 401 by refreshing the token.
        """
        return await self._async_with_retry(
            lambda token: self._rest.async_get_account_speakers(token),
        )

    async def async_get_device_token(self, speaker_uid: str) -> str:
        """Get a local device token for a Sound & Light speaker.

        Retries once on a mid-token-life 401 by refreshing the token.
        """
        return await self._async_with_retry(
            lambda token: self._rest.async_get_device_token(token, speaker_uid),
        )

    async def _async_with_retry(
        self,
        call: Callable[[str], Awaitable[_T]],
    ) -> _T:
        """Get a token, run a data call, and retry once on 401.

        Standard OAuth practice: a mid-token-life server-side revocation
        should trigger one refresh+retry before surfacing NanitAuthError.
        """
        if self._token_manager is None:
            raise NanitAuthError("Not authenticated — call async_login first")
        token = await self._token_manager.async_get_access_token()
        try:
            return await call(token)
        except NanitAuthError:
            _LOGGER.debug("Data call got 401; refreshing token and retrying once")
            await self._token_manager.async_force_refresh(failed_token=token)
            token = self._token_manager.access_token
            return await call(token)

    # ------------------------------------------------------------------
    # Camera management
    # ------------------------------------------------------------------

    def camera(
        self,
        uid: str,
        baby_uid: str,
        *,
        prefer_local: bool = True,
        local_ip: str | None = None,
    ) -> NanitCamera:
        """Get or create a NanitCamera instance (cached by camera uid).

        Raises:
            NanitAuthError: If not authenticated.

        """
        if self._token_manager is None:
            raise NanitAuthError("Not authenticated — call async_login first")

        if uid in self._cameras:
            return self._cameras[uid]

        cam = NanitCamera(
            uid=uid,
            baby_uid=baby_uid,
            token_manager=self._token_manager,
            rest_client=self._rest,
            session=self._session,
            prefer_local=prefer_local,
            local_ip=local_ip,
        )
        self._cameras[uid] = cam
        return cam

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def async_close(self) -> None:
        """Stop all cameras, clear the internal cache and let a token renewal finish.

        No other renewal starts after it: to use the client again, log in or
        restore tokens first.

        Does NOT close the aiohttp session — the caller owns it.
        """
        for cam in list(self._cameras.values()):
            try:
                await cam.async_stop()
            except Exception:
                _LOGGER.debug("Error stopping camera %s during close", cam.uid)
        self._cameras.clear()
        if self._token_manager is not None:
            await self._token_manager.async_close()
