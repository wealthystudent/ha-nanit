"""Tests for NanitRestClient — all endpoints with mocked HTTP."""

from __future__ import annotations

import contextlib
import gzip
import json
import threading
import traceback
from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime
from typing import Any
from unittest.mock import MagicMock

import pytest
from aiohttp import (
    ClientConnectionError,
    ClientResponse,
    ClientResponseError,
    ClientSession,
    RequestInfo,
    TooManyRedirects,
)
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from aionanit import rest as rest_module
from aionanit.client import NanitClient
from aionanit.exceptions import (
    NanitAuthError,
    NanitConnectionError,
    NanitMfaRequiredError,
    NanitRateLimited,
    NanitRequestRefused,
    NanitResponseTooLarge,
)
from aionanit.models import (
    AccountSpeaker,
    ActivityEvent,
    Baby,
    CareLog,
    CareLogDetail,
    CareLogDetailFetch,
    CareLogEntry,
    CareLogFetch,
    CloudEvent,
    NewBottleFeed,
    NewCareLog,
    NewDiaperChange,
    NewNursing,
    NewPumping,
    SpeakerCandidate,
)
from aionanit.rest import DEFAULT_BASE_URL, FEED_MAX_ROWS, NanitRestClient

from .fake_http import FakeSession, mock_api

LOGIN_URL = f"{DEFAULT_BASE_URL}/login"
REFRESH_URL = f"{DEFAULT_BASE_URL}/tokens/refresh"
BABIES_URL = f"{DEFAULT_BASE_URL}/babies"
EVENTS_URL = f"{DEFAULT_BASE_URL}/babies/baby123/messages?limit=20"
ACTIVITY_URL = f"{DEFAULT_BASE_URL}/babies/baby123/events?limit=25"
CALENDAR_URL = f"{DEFAULT_BASE_URL}/babies/baby123/calendar?start=1700000000&end=1700086400"
DIARY_URL = f"{DEFAULT_BASE_URL}/babies/baby123/diary/logs"
CANDIDATES_URL = f"{DEFAULT_BASE_URL}/babies/baby123/candidates/speakers"
ACCOUNT_SPEAKERS_URL = f"{DEFAULT_BASE_URL}/speakers"
DEVICE_TOKEN_URL = f"{DEFAULT_BASE_URL}/speakers/spk001/udtokens"


@pytest.fixture
async def session(request: pytest.FixtureRequest):
    # The Home Assistant test plugin blocks sockets, except connects to
    # 127.0.0.1 once a test asks for pytest-socket's socket_enabled. Run
    # standalone, without that plugin, sockets are open already.
    with contextlib.suppress(pytest.FixtureLookupError):
        request.getfixturevalue("socket_enabled")
    fake = FakeSession()
    await fake.start()
    try:
        yield fake
    finally:
        await fake.close()


@pytest.fixture
def client(session: FakeSession) -> NanitRestClient:
    return NanitRestClient(session)


class TestLogin:
    async def test_login_success(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(
                LOGIN_URL,
                payload={
                    "access_token": "acc123",
                    "refresh_token": "ref456",
                },
            )
            result = await client.async_login("user@test.com", "pass123")

        assert result == {
            "access_token": "acc123",
            "refresh_token": "ref456",
        }

    async def test_login_invalid_credentials(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(LOGIN_URL, status=401)

            with pytest.raises(NanitAuthError, match="Invalid credentials"):
                await client.async_login("user@test.com", "wrong")

    async def test_login_timeout_is_connection_error(self, client: NanitRestClient) -> None:
        """aiohttp's total timeout raises builtin TimeoutError, not ClientError."""
        with mock_api() as m:
            m.post(LOGIN_URL, exception=TimeoutError())

            with pytest.raises(NanitConnectionError):
                await client.async_login("user@test.com", "pass123")

    async def test_login_non_json_response_is_connection_error(
        self, client: NanitRestClient
    ) -> None:
        """A non-JSON body (e.g. an HTML error page) is transient, not auth."""
        with mock_api() as m:
            m.post(LOGIN_URL, status=200, body="<html>oops</html>", content_type="text/html")

            with pytest.raises(NanitConnectionError, match="Invalid login response"):
                await client.async_login("user@test.com", "pass123")

    async def test_login_mfa_required(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(
                LOGIN_URL,
                payload={"mfa_token": "mfa_abc"},
            )

            with pytest.raises(NanitMfaRequiredError) as exc_info:
                await client.async_login("user@test.com", "pass123")

            assert exc_info.value.mfa_token == "mfa_abc"

    async def test_login_mfa_required_http_482(self, client: NanitRestClient) -> None:
        """Nanit returns HTTP 482 for MFA — verify we parse it before raise_for_status."""
        with mock_api() as m:
            m.post(
                LOGIN_URL,
                status=482,
                payload={"mfa_token": "mfa_482"},
            )

            with pytest.raises(NanitMfaRequiredError) as exc_info:
                await client.async_login("user@test.com", "pass123")

            assert exc_info.value.mfa_token == "mfa_482"

    async def test_login_connection_error(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(LOGIN_URL, exception=ClientConnectionError("DNS failed"))

            with pytest.raises(NanitConnectionError):
                await client.async_login("user@test.com", "pass123")

    async def test_login_oauth2_error_with_description(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(
                LOGIN_URL,
                status=400,
                payload={
                    "error": "unauthorized_client",
                    "error_description": "Grant type 'implicit' not allowed for the client.",
                },
            )

            with pytest.raises(
                NanitAuthError,
                match=r"unauthorized_client: Grant type 'implicit' not allowed",
            ):
                await client.async_login("user@test.com", "pass123")

    async def test_login_oauth2_error_without_description(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(
                LOGIN_URL,
                status=400,
                payload={"error": "invalid_grant"},
            )

            with pytest.raises(NanitAuthError, match="invalid_grant"):
                await client.async_login("user@test.com", "pass123")

    async def test_login_api_message_error(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(
                LOGIN_URL,
                status=403,
                payload={"message": "account locked"},
            )

            with pytest.raises(NanitAuthError, match="account locked"):
                await client.async_login("user@test.com", "pass123")


class TestLoginMfa:
    async def test_login_mfa_success(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(
                LOGIN_URL,
                payload={
                    "access_token": "acc_mfa",
                    "refresh_token": "ref_mfa",
                },
            )
            result = await client.async_login_mfa(
                "user@test.com", "pass123", "mfa_token_abc", "123456"
            )

        assert result["access_token"] == "acc_mfa"
        assert result["refresh_token"] == "ref_mfa"


class TestRefreshToken:
    async def test_refresh_success(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(
                REFRESH_URL,
                payload={
                    "access_token": "new_acc",
                    "refresh_token": "new_ref",
                },
            )
            result = await client.async_refresh_token("old_acc", "old_ref")

        assert result == {
            "access_token": "new_acc",
            "refresh_token": "new_ref",
        }

    async def test_refresh_timeout_is_connection_error(self, client: NanitRestClient) -> None:
        """aiohttp's total timeout raises builtin TimeoutError, not ClientError.

        It must map to NanitConnectionError: a hung refresh is transient and
        must never read as an auth failure (which triggers reauth upstream).
        """
        with mock_api() as m:
            m.post(REFRESH_URL, exception=TimeoutError())

            with pytest.raises(NanitConnectionError):
                await client.async_refresh_token("acc", "ref")

    async def test_refresh_rate_limit_is_connection_error(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(REFRESH_URL, status=429, payload={"error": "too many requests"})

            with pytest.raises(NanitConnectionError):
                await client.async_refresh_token("acc", "ref")

    async def test_refresh_token_expired(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(REFRESH_URL, status=404)

            with pytest.raises(NanitAuthError, match="Refresh token expired"):
                await client.async_refresh_token("old_acc", "expired_ref")

    async def test_refresh_access_token_invalid(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(REFRESH_URL, status=401)

            with pytest.raises(NanitAuthError, match="Access token invalid"):
                await client.async_refresh_token("bad_acc", "ref")

    async def test_refresh_oauth2_error(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(
                REFRESH_URL,
                status=400,
                payload={
                    "error": "unauthorized_client",
                    "error_description": "Grant type 'implicit' not allowed for the client.",
                },
            )

            with pytest.raises(
                NanitAuthError,
                match=r"unauthorized_client: Grant type 'implicit' not allowed",
            ):
                await client.async_refresh_token("acc", "ref")

    async def test_refresh_api_message_error(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(
                REFRESH_URL,
                status=403,
                payload={"message": "token revoked"},
            )

            with pytest.raises(NanitAuthError, match="token revoked"):
                await client.async_refresh_token("acc", "ref")

    async def test_refresh_server_error_is_connection_error(self, client: NanitRestClient) -> None:
        """A 5xx during refresh is transient — must not trigger reauth."""
        with mock_api() as m:
            m.post(REFRESH_URL, status=502, body="<html>Bad Gateway</html>")

            with pytest.raises(NanitConnectionError, match="HTTP 502"):
                await client.async_refresh_token("acc", "ref")

    async def test_refresh_invalid_body_is_connection_error(self, client: NanitRestClient) -> None:
        """A non-JSON body on a 200 is transient — must not trigger reauth."""
        with mock_api() as m:
            m.post(
                REFRESH_URL,
                status=200,
                body="<html>gateway error</html>",
                content_type="text/html",
            )

            with pytest.raises(NanitConnectionError, match="Invalid token refresh response"):
                await client.async_refresh_token("acc", "ref")


class TestGetBabies:
    async def test_get_babies_success(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(
                BABIES_URL,
                payload={
                    "babies": [
                        {
                            "uid": "baby123",
                            "name": "Luna",
                            "camera_uid": "cam456",
                            "speaker": {"speaker": {"uid": "spk001"}},
                        },
                        {
                            "uid": "baby789",
                            "name": "Max",
                            "camera_uid": "cam012",
                        },
                    ]
                },
            )
            babies = await client.async_get_babies("token123")

        assert len(babies) == 2
        assert babies[0] == Baby(
            uid="baby123", name="Luna", camera_uid="cam456", speaker_uid="spk001"
        )
        assert babies[1] == Baby(uid="baby789", name="Max", camera_uid="cam012", speaker_uid=None)

    async def test_get_babies_speaker_or_camera_not_an_object(
        self, client: NanitRestClient
    ) -> None:
        """The shared row parser, which the hub's tolerant path reuses, never raises on them."""
        with mock_api() as m:
            m.get(
                BABIES_URL,
                payload={
                    "babies": [
                        {
                            "uid": "baby1",
                            "name": "Luna",
                            "speaker": "not-an-object",
                            "camera": "not-an-object",
                        },
                        {"uid": "baby2", "name": "Max", "speaker": {"speaker": "nope"}},
                    ]
                },
            )
            babies = await client.async_get_babies("token123")

        assert babies == [
            Baby(uid="baby1", name="Luna", camera_uid=""),
            Baby(uid="baby2", name="Max", camera_uid=""),
        ]

    async def test_get_babies_speaker_with_null_nested(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(
                BABIES_URL,
                payload={
                    "babies": [
                        {
                            "uid": "baby1",
                            "name": "Nora",
                            "camera_uid": "cam1",
                            "speaker": {"speaker": None},
                        },
                        {
                            "uid": "baby2",
                            "name": "Eli",
                            "camera_uid": "cam2",
                            "speaker": None,
                        },
                    ]
                },
            )
            babies = await client.async_get_babies("token123")

        assert babies[0].speaker_uid is None
        assert babies[1].speaker_uid is None

    async def test_get_babies_empty(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(BABIES_URL, payload={"babies": []})
            babies = await client.async_get_babies("token123")

        assert babies == []

    async def test_get_babies_skips_rows_without_a_usable_uid(
        self, client: NanitRestClient
    ) -> None:
        """A row whose uid can't be one, or can't go in a path, is skipped; its siblings parse."""
        with mock_api() as m:
            m.get(
                BABIES_URL,
                payload={
                    "babies": [
                        {"uid": 12345, "name": "Number", "camera_uid": "cam_n"},
                        {"uid": "", "name": "Empty"},
                        {"uid": None, "name": "Null"},
                        {"uid": ["baby1"], "name": "List"},
                        {"uid": "baby1/../baby2", "name": "Path"},
                        {"uid": "baby1?x=1", "name": "Query"},
                        {"uid": "b" * 65, "name": "Long"},
                        {"name": "Missing", "camera_uid": "cam_m"},
                        "not-an-object",
                        {"uid": "baby1", "name": "Luna", "camera_uid": "cam1"},
                    ]
                },
            )
            babies = await client.async_get_babies("token123")

        assert babies == [Baby(uid="baby1", name="Luna", camera_uid="cam1")]

    async def test_get_babies_skips_a_row_whose_camera_uid_is_not_a_string(
        self, client: NanitRestClient
    ) -> None:
        """A camera_uid that is there but not a string skips the row; a null one is ""."""
        with mock_api() as m:
            m.get(
                BABIES_URL,
                payload={
                    "babies": [
                        {"uid": "baby_o", "name": "Object", "camera_uid": {"uid": "cam_o"}},
                        {"uid": "baby_n", "name": "Number", "camera_uid": 7},
                        {"uid": "baby_f", "name": "False", "camera_uid": False},
                        {"uid": "baby_s", "name": "Speaker only", "camera_uid": None},
                        {"uid": "baby1", "name": "Luna", "camera_uid": "cam1"},
                    ]
                },
            )
            babies = await client.async_get_babies("token123")

        assert babies == [
            Baby(uid="baby_s", name="Speaker only", camera_uid=""),
            Baby(uid="baby1", name="Luna", camera_uid="cam1"),
        ]

    async def test_get_babies_result_counts_the_rows_it_skips(
        self, client: NanitRestClient
    ) -> None:
        """The result says how many rows were skipped, so a caller knows the list is partial."""
        with mock_api() as m:
            m.get(
                BABIES_URL,
                payload={"babies": [None, {"uid": 5}, {"uid": "baby1", "camera_uid": "cam1"}]},
            )
            partial = await client.async_get_babies_result("token123")
        with mock_api() as m:
            m.get(BABIES_URL, payload={"babies": [{"uid": "baby1", "camera_uid": "cam1"}]})
            whole = await client.async_get_babies_result("token123")

        assert partial.babies == (Baby(uid="baby1", name="", camera_uid="cam1"),)
        assert partial.dropped == 2
        assert whole.dropped == 0
        assert repr(partial) == "BabiesFetch(<1 babies>, dropped=2)"

    @pytest.mark.parametrize(
        "body", [{"babies": None}, {"babies": {"uid": "baby1"}}, {}, [], "babies"]
    )
    async def test_get_babies_without_a_list_of_babies_fails(
        self, client: NanitRestClient, body: object
    ) -> None:
        """An answer of another shape is a failed request, not an account without babies."""
        with mock_api() as m:
            m.get(BABIES_URL, payload=body)
            with pytest.raises(NanitConnectionError, match="no babies list"):
                await client.async_get_babies("token123")

    async def test_get_babies_null_name(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(
                BABIES_URL,
                payload={
                    "babies": [
                        {
                            "uid": "baby123",
                            "name": None,
                            "camera_uid": "cam456",
                        },
                    ]
                },
            )
            babies = await client.async_get_babies("token123")

        assert len(babies) == 1
        assert babies[0].name == ""

    async def test_get_babies_unauthorized(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(BABIES_URL, status=401)

            with pytest.raises(NanitAuthError):
                await client.async_get_babies("bad_token")

    async def test_get_babies_camera_connected_true(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(
                BABIES_URL,
                payload={
                    "babies": [
                        {
                            "uid": "baby1",
                            "name": "Ezra",
                            "camera_uid": "cam1",
                            "camera": {
                                "connected": True,
                                "last_seen": 1783109177,
                            },
                        }
                    ]
                },
            )
            babies = await client.async_get_babies("token123")

        assert babies[0].camera_connected is True
        assert babies[0].camera_last_seen == 1783109177

    async def test_get_babies_camera_connected_false(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(
                BABIES_URL,
                payload={
                    "babies": [
                        {
                            "uid": "baby1",
                            "name": "Ezra",
                            "camera_uid": "cam1",
                            "camera": {
                                "connected": False,
                                "last_seen": 1783000000,
                            },
                        }
                    ]
                },
            )
            babies = await client.async_get_babies("token123")

        assert babies[0].camera_connected is False
        assert babies[0].camera_last_seen == 1783000000

    async def test_get_babies_camera_connected_absent(self, client: NanitRestClient) -> None:
        """When the camera object is missing, camera_connected and camera_last_seen are None."""
        with mock_api() as m:
            m.get(
                BABIES_URL,
                payload={
                    "babies": [
                        {
                            "uid": "baby1",
                            "name": "Ezra",
                            "camera_uid": "cam1",
                        }
                    ]
                },
            )
            babies = await client.async_get_babies("token123")

        assert babies[0].camera_connected is None
        assert babies[0].camera_last_seen is None

    async def test_get_babies_timeout_is_connection_error(self, client: NanitRestClient) -> None:
        """aiohttp's total timeout raises builtin TimeoutError, not ClientError."""
        with mock_api() as m:
            m.get(BABIES_URL, exception=TimeoutError())

            with pytest.raises(NanitConnectionError):
                await client.async_get_babies("token123")

    async def test_get_babies_camera_less_row(self, client: NanitRestClient) -> None:
        """A speaker-only baby has no camera_uid; mixed accounts must parse."""
        with mock_api() as m:
            m.get(
                BABIES_URL,
                payload={
                    "babies": [
                        {"uid": "baby1", "name": "Ezra", "camera_uid": "cam1"},
                        {
                            "uid": "baby2",
                            "name": "Mae",
                            "speaker": {"speaker": {"uid": "spk9"}},
                        },
                    ]
                },
            )
            babies = await client.async_get_babies("token123")

        assert babies[0].camera_uid == "cam1"
        assert babies[1].camera_uid == ""
        assert babies[1].speaker_uid == "spk9"

    async def test_get_babies_null_camera_uid_and_missing_name(
        self, client: NanitRestClient
    ) -> None:
        """Explicit null camera_uid and an absent name both parse defensively."""
        with mock_api() as m:
            m.get(
                BABIES_URL,
                payload={"babies": [{"uid": "baby3", "camera_uid": None}]},
            )
            babies = await client.async_get_babies("token123")

        assert babies[0].camera_uid == ""
        assert babies[0].name == ""


class TestGetBabyDates:
    """The birth date and record creation date, used only to pick where history starts."""

    async def _baby(self, client: NanitRestClient, **fields: object) -> Baby:
        with mock_api() as m:
            m.get(
                BABIES_URL,
                payload={
                    "babies": [{"uid": "baby123", "name": "Test", "camera_uid": "c1", **fields}]
                },
            )
            (baby,) = await client.async_get_babies("token123")
        return baby

    async def test_parses_both_dates(self, client: NanitRestClient) -> None:
        baby = await self._baby(
            client, birthdate="2023-10-01", created_at="2023-11-14T22:13:20.000Z"
        )

        assert baby.birth_date == date(2023, 10, 1)
        assert baby.created_at == 1700000000.0

    async def test_absent_dates(self, client: NanitRestClient) -> None:
        baby = await self._baby(client)

        assert baby == Baby(uid="baby123", name="Test", camera_uid="c1")
        assert baby.birth_date is None
        assert baby.created_at is None

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("2023-10-01", date(2023, 10, 1)),
            ("2023-10-01T00:00:00Z", date(2023, 10, 1)),
            ("2023-10-01T23:30:00-05:00", date(2023, 10, 1)),
            ("2023-10-01T08:00:00", date(2023, 10, 1)),
            ("2023-02-30", None),
            ("1969-12-31", None),
            ("2286-01-01", None),
            ("10/01/2023", None),
            ("soon", None),
            ("", None),
            ("2023-10-01" + " " * 40, None),
            (1696118400, None),
            (True, None),
            (None, None),
        ],
    )
    async def test_birth_date(
        self, client: NanitRestClient, raw: object, expected: date | None
    ) -> None:
        baby = await self._baby(client, birthdate=raw)

        assert baby.birth_date == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("2023-11-14T22:13:20Z", 1700000000.0),
            ("2023-11-14T23:13:20+01:00", 1700000000.0),
            (1700000000, 1700000000.0),
            ("2023-11-14T22:13:20", None),  # no offset: not guessed at
            ("2023-11-14", None),
            ("never", None),
            (1700000000000, None),
            (-1, None),
            (False, None),
            (None, None),
        ],
    )
    async def test_created_at(
        self, client: NanitRestClient, raw: object, expected: float | None
    ) -> None:
        baby = await self._baby(client, created_at=raw)

        assert baby.created_at == expected

    async def test_repr_never_shows_the_dates(self, client: NanitRestClient) -> None:
        baby = await self._baby(client, birthdate="2023-10-01", created_at=1700000000)

        assert baby.birth_date is not None
        assert "2023" not in repr(baby)
        assert "1700000000" not in repr(baby)


class TestGetBabySleepWindow:
    """How many days of sleep history the baby's plan shows, from its subscription."""

    async def _baby(self, client: NanitRestClient, **fields: object) -> Baby:
        with mock_api() as m:
            m.get(
                BABIES_URL,
                payload={
                    "babies": [{"uid": "baby123", "name": "Test", "camera_uid": "c1", **fields}]
                },
            )
            (baby,) = await client.async_get_babies("token123")
        return baby

    async def test_lapsed_plan_is_zero(self, client: NanitRestClient) -> None:
        """A row as a lapsed account sends it: no level, no plan name, no status."""
        baby = await self._baby(
            client,
            subscription={
                "level": None,
                "plan": {"name": None},
                "limits": {"view_sleep_segments": 0, "history": 0},
            },
        )

        assert baby.sleep_window_days == 0
        assert baby.subscription_status is None
        assert baby.subscription_level is None

    async def test_paid_plan_keeps_its_days(self, client: NanitRestClient) -> None:
        baby = await self._baby(
            client,
            subscription={
                "status": "active",
                "level": "INSIGHTS_BASIC",
                "limits": {"view_sleep_segments": 2, "history": 2},
            },
        )

        assert baby.sleep_window_days == 2
        assert baby.subscription_status == "active"
        assert baby.subscription_level == "INSIGHTS_BASIC"

    async def test_without_a_subscription_block_it_is_none(self, client: NanitRestClient) -> None:
        baby = await self._baby(client)

        assert baby.sleep_window_days is None

    @pytest.mark.parametrize(
        "subscription",
        [
            None,
            "active",
            [],
            {},
            {"limits": None},
            {"limits": []},
            {"limits": ["view_sleep_segments"]},
            {"limits": "x"},
            {"limits": {}},
            {"limits": {"history": 2}},
            {"limits": {"view_sleep_segments": None}},
            {"limits": {"view_sleep_segments": True}},
            {"limits": {"view_sleep_segments": False}},
            {"limits": {"view_sleep_segments": -1}},
            {"limits": {"view_sleep_segments": 2.0}},
            {"limits": {"view_sleep_segments": "2"}},
        ],
    )
    async def test_an_unusable_value_is_none(
        self, client: NanitRestClient, subscription: object
    ) -> None:
        """A malformed block never fails the row: the window is just not known."""
        baby = await self._baby(client, subscription=subscription)

        assert baby.uid == "baby123"
        assert baby.sleep_window_days is None

    async def test_a_status_or_level_of_64_characters_is_kept(
        self, client: NanitRestClient
    ) -> None:
        baby = await self._baby(client, subscription={"status": "s" * 64, "level": "l" * 64})

        assert baby.subscription_status == "s" * 64
        assert baby.subscription_level == "l" * 64

    @pytest.mark.parametrize("value", [None, "", 1, True, ["active"], {"a": 1}, "x" * 65])
    async def test_an_unusable_status_or_level_is_none(
        self, client: NanitRestClient, value: object
    ) -> None:
        baby = await self._baby(client, subscription={"status": value, "level": value})

        assert baby.subscription_status is None
        assert baby.subscription_level is None


class TestGetEvents:
    async def test_get_events_success(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(
                EVENTS_URL,
                payload={
                    "messages": [
                        {"type": "MOTION", "time": 1700000000.0},
                        {"type": "SOUND", "time": 1700000060.0},
                    ]
                },
            )
            events = await client.async_get_events("token123", "baby123")

        assert len(events) == 2
        assert events[0] == CloudEvent(
            event_type="MOTION", timestamp=1700000000.0, baby_uid="baby123"
        )
        assert events[1] == CloudEvent(
            event_type="SOUND", timestamp=1700000060.0, baby_uid="baby123"
        )

    async def test_get_events_empty(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(EVENTS_URL, payload={"messages": []})
            events = await client.async_get_events("token123", "baby123")

        assert events == []

    async def test_get_events_unauthorized(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(EVENTS_URL, status=401)

            with pytest.raises(NanitAuthError):
                await client.async_get_events("bad_token", "baby123")

    async def test_get_events_connection_error(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(EVENTS_URL, exception=ClientConnectionError("timeout"))

            with pytest.raises(NanitConnectionError):
                await client.async_get_events("token123", "baby123")

    async def test_get_events_timeout_is_connection_error(self, client: NanitRestClient) -> None:
        """aiohttp's total timeout raises builtin TimeoutError, not ClientError."""
        with mock_api() as m:
            m.get(EVENTS_URL, exception=TimeoutError())

            with pytest.raises(NanitConnectionError):
                await client.async_get_events("token123", "baby123")

    async def test_get_events_non_json_response_is_connection_error(
        self, client: NanitRestClient
    ) -> None:
        with mock_api() as m:
            m.get(EVENTS_URL, status=200, body="<html>oops</html>", content_type="text/html")

            with pytest.raises(NanitConnectionError, match="Invalid events response"):
                await client.async_get_events("token123", "baby123")


def _activity_row(uid: object, key: str, time: object, **extra: object) -> dict[str, object]:
    """A row shaped like a live /events response, with made-up values."""
    row: dict[str, object] = {
        "uid": uid,
        "baby_uid": "baby123",
        "camera_uid": "cam123",
        "key": key,
        "internal_key": key,
        "time": time,
        "begin_ts": 1699999975.0,
        "end_ts": 1700000050.0,
        "last_state_duration": 600,
        "obsolete": False,
        "deleted_at": None,
        "is_hidden": None,
        "clip": True,
        "clip_url": "https://media.example/clip.mp4?signature=SECRET",
        "url": "https://media.example/v.m3u8?signature=SECRET",
        "media_urls": {"thumb": "https://media.example/t.jpg?signature=SECRET"},
        "raw_videos": {"a": "https://media.example/raw?signature=SECRET"},
    }
    row.update(extra)
    return row


class TestGetActivityEvents:
    async def test_parses_and_sorts_oldest_first(self, client: NanitRestClient) -> None:
        rows = [
            _activity_row("e3", "WOKE_UP", 1700000300.0),
            _activity_row("e1", "MOTION", 1700000100.0, last_state_duration=None),
            _activity_row("e2", "VISIT", 1700000200.0, internal_key="VISIT_FELL_ASLEEP"),
        ]
        with mock_api() as m:
            m.get(ACTIVITY_URL, payload={"events": rows})
            events = await client.async_get_activity_events("token123", "baby123")

        assert events == [
            ActivityEvent("e1", "MOTION", "MOTION", 1700000100.0, "baby123", None),
            ActivityEvent("e2", "VISIT", "VISIT_FELL_ASLEEP", 1700000200.0, "baby123", 600.0),
            ActivityEvent("e3", "WOKE_UP", "WOKE_UP", 1700000300.0, "baby123", 600.0),
        ]
        # The signed media URLs are never kept.
        assert "SECRET" not in repr(events)

    async def test_sends_the_limit(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(f"{DEFAULT_BASE_URL}/babies/baby123/events?limit=5", payload={"events": []})
            assert await client.async_get_activity_events("token123", "baby123", 5) == []

    @pytest.mark.parametrize(
        "row",
        [
            _activity_row("x", "WOKE_UP", 1700000000.0, obsolete=True),
            _activity_row("x", "WOKE_UP", 1700000000.0, deleted_at="2023-11-14T22:13:20Z"),
            _activity_row("x", "WOKE_UP", 1700000000.0, is_hidden=True),
            _activity_row("x", "woke_up", 1700000000.0),
            _activity_row("x", "WOKE UP<script>", 1700000000.0),
            _activity_row("x", "WOKE_UP", 1700000000000.0),
            _activity_row("x", "WOKE_UP", "yesterday"),
            _activity_row("x", "WOKE_UP", True),
            _activity_row("", "WOKE_UP", 1700000000.0),
            _activity_row(7, "WOKE_UP", 1700000000.0),
            {"key": "WOKE_UP", "time": 1700000000.0},
            "not a row",
        ],
    )
    async def test_skips_withdrawn_and_malformed_rows(
        self, client: NanitRestClient, row: object
    ) -> None:
        good = _activity_row("ok", "FELL_ASLEEP", 1700000100.0)
        with mock_api() as m:
            m.get(ACTIVITY_URL, payload={"events": [row, good]})
            events = await client.async_get_activity_events("token123", "baby123")

        assert [event.uid for event in events] == ["ok"]

    @pytest.mark.parametrize("value", [-1, 8 * 24 * 3600, "600", float("nan"), True])
    async def test_unusable_duration_reads_as_none(
        self, client: NanitRestClient, value: object
    ) -> None:
        row = _activity_row("e1", "WOKE_UP", 1700000000.0, last_state_duration=value)
        with mock_api() as m:
            m.get(ACTIVITY_URL, payload={"events": [row]})
            (event,) = await client.async_get_activity_events("token123", "baby123")

        assert event.last_state_duration_s is None

    async def test_bad_internal_key_falls_back_to_key(self, client: NanitRestClient) -> None:
        row = _activity_row("e1", "VISIT", 1700000000.0, internal_key="<b>")
        with mock_api() as m:
            m.get(ACTIVITY_URL, payload={"events": [row]})
            (event,) = await client.async_get_activity_events("token123", "baby123")

        assert event.detail_key == "VISIT"

    async def test_unauthorized(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(ACTIVITY_URL, status=401)
            with pytest.raises(NanitAuthError):
                await client.async_get_activity_events("bad", "baby123")

    async def test_forbidden_is_a_refusal_without_the_url(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(ACTIVITY_URL, status=403, body="baby123 is not yours")
            with pytest.raises(NanitRequestRefused) as err:
                await client.async_get_activity_events("token123", "baby123")

        assert err.value.status == 403
        assert err.value.__cause__ is None
        assert err.value.__context__ is None
        assert str(err.value) == "Activity events fetch failed with HTTP 403"

    async def test_throttled(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(ACTIVITY_URL, status=429, headers={"Retry-After": "120"})
            with pytest.raises(NanitRateLimited) as err:
                await client.async_get_activity_events("token123", "baby123")

        assert err.value.retry_after == 120

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"status": 200, "body": "{", "content_type": "application/json"}, "JSONDecodeError"),
            ({"payload": {"messages": []}}, "no events list"),
            ({"payload": ["not", "an", "object"]}, "no events list"),
            ({"status": 200, "body": "<html/>", "content_type": "text/html"}, "ContentTypeError"),
        ],
    )
    async def test_invalid_response(
        self, client: NanitRestClient, kwargs: dict[str, Any], message: str
    ) -> None:
        with mock_api() as m:
            m.get(ACTIVITY_URL, **kwargs)
            with pytest.raises(NanitConnectionError) as err:
                await client.async_get_activity_events("token123", "baby123")

        assert str(err.value) == f"Invalid activity events response: {message}"

    async def test_too_large_is_not_read(
        self, client: NanitRestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(rest_module, "MAX_EVENTS_BYTES", 100)
        rows = [_activity_row(f"e{i}", "MOTION", 1700000000.0 + i) for i in range(5)]
        with mock_api() as m:
            m.get(ACTIVITY_URL, payload={"events": rows})
            with pytest.raises(NanitResponseTooLarge):
                await client.async_get_activity_events("token123", "baby123")

    async def test_client_retries_once_after_refreshing_the_token(
        self, session: FakeSession
    ) -> None:
        client = NanitClient(session)
        client.restore_tokens("old_acc", "old_ref")
        tokens = {"access_token": "new_acc", "refresh_token": "new_ref"}
        row = _activity_row("e1", "FELL_ASLEEP", 1700000000.0)
        with mock_api() as m:
            m.post(REFRESH_URL, payload=tokens)
            m.get(ACTIVITY_URL, status=401)
            m.post(REFRESH_URL, payload=tokens)
            m.get(ACTIVITY_URL, payload={"events": [row]})
            events = await client.async_get_activity_events("baby123")

        assert [event.key for event in events] == ["FELL_ASLEEP"]


FEED_URL = f"{DEFAULT_BASE_URL}/babies/baby123/feed?start=1700000000&end=1700003600"


class TestGetActivityFeed:
    async def test_parses_a_range_oldest_first(self, client: NanitRestClient) -> None:
        # Live /feed answers come newest first.
        rows = [
            _activity_row("e2", "WOKE_UP", 1700000300.0),
            _activity_row("w", "WOKE_UP", 1700000200.0, obsolete=True),
            _activity_row("e1", "FELL_ASLEEP", 1700000100.0),
        ]
        with mock_api() as m:
            m.get(FEED_URL, payload={"feed": rows})
            feed = await client.async_get_activity_feed(
                "token123", "baby123", 1700000000, 1700003600
            )

        assert [event.uid for event in feed.events] == ["e1", "e2"]
        # The withdrawn row is skipped but still counted.
        assert feed.rows == 3
        assert "SECRET" not in repr(feed)

    async def test_counts_every_row_nanit_sent(self, client: NanitRestClient) -> None:
        rows: list[Any] = [
            _activity_row(f"m{i}", "MOTION", 1700000000.0 + i) for i in range(FEED_MAX_ROWS - 2)
        ]
        rows.append(_activity_row("h", "WOKE_UP", 1700003000.0, is_hidden=True))
        rows.append("not a row")
        with mock_api() as m:
            m.get(FEED_URL, payload={"feed": rows})
            feed = await client.async_get_activity_feed(
                "token123", "baby123", 1700000000, 1700003600
            )

        assert len(feed.events) == FEED_MAX_ROWS - 2
        assert feed.rows == FEED_MAX_ROWS

    async def test_forbidden_is_a_refusal(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(FEED_URL, status=403)
            with pytest.raises(NanitRequestRefused) as err:
                await client.async_get_activity_feed("token123", "baby123", 1700000000, 1700003600)

        assert str(err.value) == "Activity feed fetch failed with HTTP 403"

    async def test_invalid_response(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(FEED_URL, payload={"events": []})
            with pytest.raises(NanitConnectionError) as err:
                await client.async_get_activity_feed("token123", "baby123", 1700000000, 1700003600)

        assert str(err.value) == "Invalid activity feed response: no feed list"

    async def test_client_retries_once_after_refreshing_the_token(
        self, session: FakeSession
    ) -> None:
        client = NanitClient(session)
        client.restore_tokens("old_acc", "old_ref")
        tokens = {"access_token": "new_acc", "refresh_token": "new_ref"}
        row = _activity_row("e1", "FELL_ASLEEP", 1700000100.0)
        with mock_api() as m:
            m.post(REFRESH_URL, payload=tokens)
            m.get(FEED_URL, status=401)
            m.post(REFRESH_URL, payload=tokens)
            m.get(FEED_URL, payload={"feed": [row]})
            feed = await client.async_get_activity_feed("baby123", 1700000000, 1700003600)

        assert [event.key for event in feed.events] == ["FELL_ASLEEP"]


def _record_responses(
    session: FakeSession, monkeypatch: pytest.MonkeyPatch, method: str = "get"
) -> list[ClientResponse]:
    """Keep every response the session hands the client, to check it was released."""
    responses: list[ClientResponse] = []
    real_request = getattr(session, method)

    async def request(url: str, **kwargs: Any) -> ClientResponse:
        resp = await real_request(url, **kwargs)
        responses.append(resp)
        return resp

    monkeypatch.setattr(session, method, request)
    return responses


def _record_posts(
    session: FakeSession, monkeypatch: pytest.MonkeyPatch
) -> list[tuple[str, dict[str, Any]]]:
    """Keep the address and arguments of every POST."""
    posts: list[tuple[str, dict[str, Any]]] = []
    real_post = session.post

    async def post(url: str, **kwargs: Any) -> ClientResponse:
        posts.append((url, kwargs))
        return await real_post(url, **kwargs)

    monkeypatch.setattr(session, "post", post)
    return posts


class TestGetCalendar:
    """Rows are shaped like a live /calendar response, with made-up values."""

    async def _fetch(self, client: NanitRestClient) -> list[CareLog]:
        return await client.async_get_calendar("token123", "baby123", 1700000000, 1700086400)

    async def test_get_calendar_parses_each_type(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(
                CALENDAR_URL,
                payload={
                    "calendar": [
                        {
                            "uid": "d1",
                            "type": "diaper_change",
                            "change_type": "mixed",
                            "time": 1700000100,
                            "status": "eligible",
                            "comment": "",
                            "user": {"name": "Parent", "relation": "dad"},
                        },
                        {
                            "uid": "b1",
                            "type": "bottle_feed",
                            "time": 1700000200,
                            "feed_amount": 118.294,
                        },
                        {
                            "uid": "n1",
                            "type": "nursing",
                            "time": 1700000300,
                            "left_duration": 610,
                            "right_duration": 893,
                        },
                        {
                            "uid": "p1",
                            "type": "pumping",
                            "time": 1700000400,
                            "duration": 900,
                            "left_amount": 7.39,
                            "right_amount": 7.39,
                        },
                        {
                            "uid": "s1",
                            "type": "auto_sleep",
                            "time": 1700000500,
                            "begin_ts": 1700000500,
                            "end_ts": 1700000965,
                            "duration": 465,
                        },
                    ]
                },
            )
            logs = await self._fetch(client)

        assert logs == [
            CareLog(
                uid="d1",
                log_type="diaper_change",
                timestamp=1700000100.0,
                baby_uid="baby123",
                change_type="mixed",
                status="eligible",
            ),
            CareLog(
                uid="b1",
                log_type="bottle_feed",
                timestamp=1700000200.0,
                baby_uid="baby123",
                feed_amount_ml=118.294,
            ),
            CareLog(
                uid="n1",
                log_type="nursing",
                timestamp=1700000300.0,
                baby_uid="baby123",
                left_duration_s=610.0,
                right_duration_s=893.0,
            ),
            CareLog(
                uid="p1",
                log_type="pumping",
                timestamp=1700000400.0,
                baby_uid="baby123",
                left_amount_ml=7.39,
                right_amount_ml=7.39,
                duration_s=900.0,
            ),
            CareLog(
                uid="s1",
                log_type="auto_sleep",
                timestamp=1700000500.0,
                baby_uid="baby123",
                duration_s=465.0,
                end_timestamp=1700000965.0,
            ),
        ]

    async def test_get_calendar_skips_malformed_rows(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(
                CALENDAR_URL,
                payload={
                    "calendar": [
                        "not a row",
                        {"type": "diaper_change", "time": 1700000100},
                        {"uid": "x", "time": 1700000100},
                        {"uid": "x", "type": "diaper_change", "time": "soon"},
                        {"uid": "x", "type": "diaper_change", "time": True},
                        {
                            "uid": "ok",
                            "type": "bottle_feed",
                            "time": 1700000100,
                            "feed_amount": "lots",
                        },
                    ]
                },
            )
            logs = await self._fetch(client)

        assert logs == [
            CareLog(
                uid="ok",
                log_type="bottle_feed",
                timestamp=1700000100.0,
                baby_uid="baby123",
                invalid_fields=frozenset({"feed_amount_ml"}),
            )
        ]

    async def test_get_calendar_skips_rows_without_a_time_in_seconds(
        self, client: NanitRestClient
    ) -> None:
        with mock_api() as m:
            m.get(
                CALENDAR_URL,
                payload={
                    "calendar": [
                        {"uid": "ms", "type": "diaper_change", "time": 1700000100000},
                        {"uid": "neg", "type": "diaper_change", "time": -1700000100},
                        {"uid": "zero", "type": "diaper_change", "time": 0},
                        {"uid": "", "type": "diaper_change", "time": 1700000100},
                        {"uid": "ok", "type": "diaper_change", "time": 1700000100},
                    ]
                },
            )
            logs = await self._fetch(client)

        assert logs == [
            CareLog(uid="ok", log_type="diaper_change", timestamp=1700000100.0, baby_uid="baby123")
        ]

    async def test_get_calendar_huge_number_keeps_the_rows_around_it(
        self, client: NanitRestClient
    ) -> None:
        """An integer too large for a float is not a number, and never fails the fetch."""
        huge = 10**400
        with mock_api() as m:
            m.get(
                CALENDAR_URL,
                payload={
                    "calendar": [
                        {"uid": "d1", "type": "diaper_change", "time": 1700000100},
                        {"uid": "bad", "type": "diaper_change", "time": huge},
                        {
                            "uid": "b1",
                            "type": "bottle_feed",
                            "time": 1700000200,
                            "feed_amount": huge,
                        },
                    ]
                },
            )
            logs = await self._fetch(client)

        assert logs == [
            CareLog(uid="d1", log_type="diaper_change", timestamp=1700000100.0, baby_uid="baby123"),
            CareLog(
                uid="b1",
                log_type="bottle_feed",
                timestamp=1700000200.0,
                baby_uid="baby123",
                invalid_fields=frozenset({"feed_amount_ml"}),
            ),
        ]

    async def test_get_calendar_negative_amounts_read_as_not_logged(
        self, client: NanitRestClient
    ) -> None:
        with mock_api() as m:
            m.get(
                CALENDAR_URL,
                payload={
                    "calendar": [
                        {
                            "uid": "b1",
                            "type": "bottle_feed",
                            "time": 1700000200,
                            "feed_amount": -120,
                        },
                        {
                            "uid": "n1",
                            "type": "nursing",
                            "time": 1700000300,
                            "left_duration": -610,
                            "right_duration": 0,
                        },
                        {
                            "uid": "p1",
                            "type": "pumping",
                            "time": 1700000400,
                            "duration": -900,
                            "left_amount": -7.39,
                            "right_amount": 7.39,
                        },
                    ]
                },
            )
            logs = await self._fetch(client)

        assert logs == [
            CareLog(
                uid="b1",
                log_type="bottle_feed",
                timestamp=1700000200.0,
                baby_uid="baby123",
                invalid_fields=frozenset({"feed_amount_ml"}),
            ),
            CareLog(
                uid="n1",
                log_type="nursing",
                timestamp=1700000300.0,
                baby_uid="baby123",
                right_duration_s=0.0,
                invalid_fields=frozenset({"left_duration_s"}),
            ),
            CareLog(
                uid="p1",
                log_type="pumping",
                timestamp=1700000400.0,
                baby_uid="baby123",
                right_amount_ml=7.39,
                invalid_fields=frozenset({"duration_s", "left_amount_ml"}),
            ),
        ]

    async def test_get_calendar_measurements_above_a_ceiling_read_as_not_logged(
        self, client: NanitRestClient
    ) -> None:
        """100,000 mL and 7 days are kept; anything above is rejected like a negative value."""
        week = 7 * 24 * 3600
        with mock_api() as m:
            m.get(
                CALENDAR_URL,
                payload={
                    "calendar": [
                        {
                            "uid": "b1",
                            "type": "bottle_feed",
                            "time": 1700000200,
                            "feed_amount": 100_000,
                        },
                        {
                            "uid": "b2",
                            "type": "bottle_feed",
                            "time": 1700000250,
                            "feed_amount": 100_000.5,
                        },
                        {
                            "uid": "n1",
                            "type": "nursing",
                            "time": 1700000300,
                            "left_duration": week,
                            "right_duration": week + 1,
                        },
                        {
                            # Each finite, but their sum is not.
                            "uid": "p1",
                            "type": "pumping",
                            "time": 1700000400,
                            "left_amount": 1e308,
                            "right_amount": 1e308,
                            "duration": 1e308,
                        },
                        {
                            "uid": "s1",
                            "type": "sleep",
                            "time": 1700000500,
                            "duration": 1e300,
                            "net_duration": week + 0.5,
                        },
                    ]
                },
            )
            logs = await self._fetch(client)

        assert logs == [
            CareLog(
                uid="b1",
                log_type="bottle_feed",
                timestamp=1700000200.0,
                baby_uid="baby123",
                feed_amount_ml=100_000.0,
            ),
            CareLog(
                uid="b2",
                log_type="bottle_feed",
                timestamp=1700000250.0,
                baby_uid="baby123",
                invalid_fields=frozenset({"feed_amount_ml"}),
            ),
            CareLog(
                uid="n1",
                log_type="nursing",
                timestamp=1700000300.0,
                baby_uid="baby123",
                left_duration_s=float(week),
                invalid_fields=frozenset({"right_duration_s"}),
            ),
            CareLog(
                uid="p1",
                log_type="pumping",
                timestamp=1700000400.0,
                baby_uid="baby123",
                invalid_fields=frozenset({"left_amount_ml", "right_amount_ml", "duration_s"}),
            ),
            CareLog(
                uid="s1",
                log_type="sleep",
                timestamp=1700000500.0,
                baby_uid="baby123",
                invalid_fields=frozenset({"duration_s", "net_duration_s"}),
            ),
        ]

    async def test_get_calendar_parses_sleep_fields(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(
                CALENDAR_URL,
                payload={
                    "calendar": [
                        {
                            "uid": "s1",
                            "baby_uid": "baby123",
                            "type": "sleep",
                            "time": 1700000100,
                            "created_at": "2023-11-14T22:30:00.000Z",
                            "status": "logged",
                            "duration": 3600,
                            "end_time": 1700003700,
                            "net_duration": 3300,
                        },
                        {
                            "uid": "s2",
                            "type": "semi_auto_sleep",
                            "time": 1700010000,
                            "created_at": "2023-11-15T03:00:00+01:00",
                            "duration": 1800,
                            "end_time": 1700011800,
                            "net_duration": 1700,
                            "start_source": "camera",
                            "end_source": "user",
                        },
                        {
                            "uid": "s3",
                            "type": "auto_sleep",
                            "time": 1700020000,
                            "begin_ts": 1700020000,
                            "end_ts": 1700020600,
                            "duration": 600,
                            "status": "not_eligible",
                        },
                    ]
                },
            )
            logs = await self._fetch(client)

        assert logs == [
            CareLog(
                uid="s1",
                log_type="sleep",
                timestamp=1700000100.0,
                baby_uid="baby123",
                duration_s=3600.0,
                end_timestamp=1700003700.0,
                net_duration_s=3300.0,
                status="logged",
                logged_at=1700001000.0,
            ),
            CareLog(
                uid="s2",
                log_type="semi_auto_sleep",
                timestamp=1700010000.0,
                baby_uid="baby123",
                duration_s=1800.0,
                end_timestamp=1700011800.0,
                net_duration_s=1700.0,
                logged_at=1700013600.0,
                start_source="camera",
                end_source="user",
            ),
            CareLog(
                uid="s3",
                log_type="auto_sleep",
                timestamp=1700020000.0,
                baby_uid="baby123",
                duration_s=600.0,
                end_timestamp=1700020600.0,
                status="not_eligible",
            ),
        ]

    @pytest.mark.parametrize(
        ("ends", "expected"),
        [
            ({"end_ts": 1700000500, "end_time": 1700000900}, 1700000500.0),
            ({"end_time": 1700000900}, 1700000900.0),
            ({"end_ts": None, "end_time": 1700000900}, 1700000900.0),
            # The first end the row carries decides, even when it is unusable.
            ({"end_ts": "later", "end_time": 1700000900}, None),
            ({"end_ts": 1700000000000, "end_time": 1700000900}, None),
            ({"end_ts": 1699999999}, None),  # before the start
            ({"end_ts": 1700000000}, 1700000000.0),  # zero length
            ({"end_time": True}, None),
            ({"end_time": -5}, None),
            ({"end_time": float("nan")}, None),
            ({}, None),
            ({"duration": 600}, None),  # never worked out from a duration
        ],
    )
    async def test_get_calendar_end_timestamp(
        self, client: NanitRestClient, ends: dict[str, object], expected: float | None
    ) -> None:
        row = {"uid": "s1", "type": "sleep", "time": 1700000000, **ends}
        with mock_api() as m:
            m.get(CALENDAR_URL, payload={"calendar": [row]})
            (log,) = await self._fetch(client)

        assert log.end_timestamp == expected

    @pytest.mark.parametrize(
        ("created_at", "expected"),
        [
            ("2023-11-14T22:30:00Z", 1700001000.0),
            ("2023-11-14T22:30:00.250+00:00", 1700001000.25),
            ("2023-11-14T23:30:00+01:00", 1700001000.0),
            (1700001000, 1700001000.0),
            (1700001000.5, 1700001000.5),
            ("2023-11-14T22:30:00", None),  # no offset: not guessed at
            ("2023-11-14", None),
            ("yesterday", None),
            ("", None),
            ("2023-11-14T22:30:00Z" + " " * 40, None),
            ("1700001000", None),
            ("1969-12-31T23:59:59Z", None),
            ("2300-01-01T00:00:00Z", None),
            (1700001000000, None),
            (True, None),
            (None, None),
            ({"at": 1}, None),
        ],
    )
    async def test_get_calendar_logged_at(
        self, client: NanitRestClient, created_at: object, expected: float | None
    ) -> None:
        row = {"uid": "d1", "type": "diaper_change", "time": 1700000000, "created_at": created_at}
        with mock_api() as m:
            m.get(CALENDAR_URL, payload={"calendar": [row]})
            (log,) = await self._fetch(client)

        assert log.logged_at == expected

    async def test_get_calendar_logged_at_absent(self, client: NanitRestClient) -> None:
        row = {"uid": "d1", "type": "diaper_change", "time": 1700000000}
        with mock_api() as m:
            m.get(CALENDAR_URL, payload={"calendar": [row]})
            (log,) = await self._fetch(client)

        assert log.logged_at is None

    async def test_get_calendar_invalid_measurements_differ_from_absent_ones(
        self, client: NanitRestClient
    ) -> None:
        with mock_api() as m:
            m.get(
                CALENDAR_URL,
                payload={
                    "calendar": [
                        {"uid": "absent", "type": "sleep", "time": 1700000000},
                        {
                            "uid": "null",
                            "type": "sleep",
                            "time": 1700000000,
                            "duration": None,
                            "net_duration": None,
                        },
                        {
                            "uid": "invalid",
                            "type": "sleep",
                            "time": 1700000000,
                            "duration": "an hour",
                            "net_duration": -1,
                            "feed_amount": True,
                            "left_duration": [60],
                            "right_duration": 10**400,
                            "left_amount": {"ml": 5},
                        },
                        {
                            "uid": "valid",
                            "type": "sleep",
                            "time": 1700000000,
                            "duration": 0,
                            "net_duration": 0.5,
                        },
                    ]
                },
            )
            absent, null, invalid, valid = await self._fetch(client)

        assert absent.invalid_fields == frozenset()
        assert null.invalid_fields == frozenset()
        assert invalid.invalid_fields == frozenset(
            {
                "duration_s",
                "net_duration_s",
                "feed_amount_ml",
                "left_duration_s",
                "right_duration_s",
                "left_amount_ml",
            }
        )
        assert invalid.duration_s is None
        assert invalid.net_duration_s is None
        assert valid.invalid_fields == frozenset()
        assert (valid.duration_s, valid.net_duration_s) == (0.0, 0.5)

    @pytest.mark.parametrize(
        "value",
        [
            "Eligible",
            "not eligible",
            "camera<script>",
            "x" * 33,
            "1camera",
            "_camera",
            "camera\n",
            "camëra",
            "",
            7,
            None,
            ["camera"],
        ],
    )
    async def test_get_calendar_tokens_that_are_not_safe_become_absent(
        self, client: NanitRestClient, value: object
    ) -> None:
        row = {
            "uid": "s1",
            "type": "semi_auto_sleep",
            "time": 1700000000,
            "status": value,
            "start_source": value,
            "end_source": value,
            "change_type": value,
        }
        with mock_api() as m:
            m.get(CALENDAR_URL, payload={"calendar": [row]})
            (log,) = await self._fetch(client)

        assert log == CareLog(
            uid="s1", log_type="semi_auto_sleep", timestamp=1700000000.0, baby_uid="baby123"
        )

    async def test_get_calendar_drops_rows_whose_type_is_not_a_token(
        self, client: NanitRestClient
    ) -> None:
        with mock_api() as m:
            m.get(
                CALENDAR_URL,
                payload={
                    "calendar": [
                        {"uid": "a", "type": "Diaper_Change", "time": 1700000000},
                        {"uid": "b", "type": "diaper change", "time": 1700000000},
                        {"uid": "c", "type": "<b>nap</b>", "time": 1700000000},
                        {"uid": "d", "type": "x" * 33, "time": 1700000000},
                        {"uid": "e", "type": "", "time": 1700000000},
                        {"uid": "f", "type": "tummy_time2", "time": 1700000000},
                        {"uid": "g", "type": "x" * 32, "time": 1700000000},
                    ]
                },
            )
            logs = await self._fetch(client)

        # Unknown but well-formed kinds are kept.
        assert [log.log_type for log in logs] == ["tummy_time2", "x" * 32]

    async def test_get_calendar_never_keeps_notes_or_names(self, client: NanitRestClient) -> None:
        row = {
            "uid": "d1",
            "baby_uid": "baby123",
            "type": "diaper_change",
            "change_type": "pee",
            "time": 1700000000,
            "created_at": "2023-11-14T22:13:20Z",
            "status": "logged",
            "comment": "MARKER-NOTE-7f3a",
            "user": {"name": "MARKER-NAME-7f3a", "relation": "MARKER-RELATION-7f3a"},
            "source_uid": "MARKER-SOURCE-7f3a",
        }
        with mock_api() as m:
            m.get(CALENDAR_URL, payload={"calendar": [row]})
            (log,) = await self._fetch(client)

        assert "MARKER" not in repr(log)
        assert all("MARKER" not in str(value) for value in vars(log).values())

    async def test_get_calendar_result_counts_dropped_rows(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(
                CALENDAR_URL,
                payload={
                    "calendar": [
                        "not a row",
                        None,
                        {"type": "diaper_change", "time": 1700000100},
                        {"uid": "x", "type": "Diaper", "time": 1700000100},
                        {"uid": "x", "type": "diaper_change", "time": 1700000100000},
                        {"uid": "ok", "type": "diaper_change", "time": 1700000100},
                        # Kept: an unusable amount is not a malformed row.
                        {"uid": "b1", "type": "bottle_feed", "time": 1700000200, "feed_amount": -1},
                    ]
                },
            )
            result = await client.async_get_calendar_result(
                "token123", "baby123", 1700000000, 1700086400
            )

        assert result == CareLogFetch(
            logs=(
                CareLog(
                    uid="ok", log_type="diaper_change", timestamp=1700000100.0, baby_uid="baby123"
                ),
                CareLog(
                    uid="b1",
                    log_type="bottle_feed",
                    timestamp=1700000200.0,
                    baby_uid="baby123",
                    invalid_fields=frozenset({"feed_amount_ml"}),
                ),
            ),
            start=1700000000,
            end=1700086400,
            dropped=5,
        )

    async def test_get_calendar_result_empty(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(CALENDAR_URL, payload={"calendar": []})
            result = await client.async_get_calendar_result(
                "token123", "baby123", 1700000000, 1700086400
            )

        assert result == CareLogFetch(logs=(), start=1700000000, end=1700086400, dropped=0)

    async def test_get_calendar_result_without_list_is_connection_error(
        self, client: NanitRestClient
    ) -> None:
        with mock_api() as m:
            m.get(CALENDAR_URL, payload={"calendar": None})

            with pytest.raises(NanitConnectionError, match="no calendar list"):
                await client.async_get_calendar_result(
                    "token123", "baby123", 1700000000, 1700086400
                )

    async def test_get_calendar_result_unauthorized(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(CALENDAR_URL, status=401)

            with pytest.raises(NanitAuthError):
                await client.async_get_calendar_result(
                    "token123", "baby123", 1700000000, 1700086400
                )

    async def test_get_calendar_empty(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(CALENDAR_URL, payload={"calendar": []})
            assert await self._fetch(client) == []

    async def test_get_calendar_without_list_is_connection_error(
        self, client: NanitRestClient
    ) -> None:
        with mock_api() as m:
            m.get(CALENDAR_URL, payload={"start": "must be a number"})

            with pytest.raises(NanitConnectionError, match="no calendar list"):
                await self._fetch(client)

    async def test_get_calendar_unauthorized(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(CALENDAR_URL, status=401)

            with pytest.raises(NanitAuthError):
                await self._fetch(client)

    async def test_get_calendar_forbidden_is_a_refusal(self, client: NanitRestClient) -> None:
        """Still a NanitConnectionError, with the status kept apart and nothing else."""
        with mock_api() as m:
            m.get(CALENDAR_URL, status=403, body="baby123 is not yours")

            with pytest.raises(NanitRequestRefused) as err:
                await self._fetch(client)

        assert isinstance(err.value, NanitConnectionError)
        assert not isinstance(err.value, NanitRateLimited)
        assert err.value.status == 403
        # aiohttp's own error would quote the URL, and with it the baby's uid:
        # it is not chained.
        assert err.value.__cause__ is None
        assert err.value.__context__ is None
        assert str(err.value) == "Calendar fetch failed with HTTP 403"

    @pytest.mark.parametrize(
        ("header", "expected"),
        [
            (None, None),
            ("120", 120),
            (" 7 ", 7),
            ("0", 0),
            ("99999999", NanitRateLimited.MAX_RETRY_AFTER),
            ("99999999999", NanitRateLimited.MAX_RETRY_AFTER),
            ("1" + "0" * 63, NanitRateLimited.MAX_RETRY_AFTER),
            # Digits only: any length, even past the length limit for dates.
            ("9" * 65, NanitRateLimited.MAX_RETRY_AFTER),
            ("0" * 70 + "7", 7),
            ("  " + "9" * 65 + "  ", NanitRateLimited.MAX_RETRY_AFTER),
            ("  120  ", 120),
            ("-5", None),
            ("+5", None),
            ("1.5", None),
            ("", None),
            ("soon", None),
            ("x" * 100, None),
            ("Wed, 21 Oct 2015 07:28:00 GMT", 0),
            ("Fri, 31 Dec 9999 23:59:59 GMT", NanitRateLimited.MAX_RETRY_AFTER),
            # An HTTP date is GMT: "-0000" is read as GMT, and asctime as UTC.
            ("Wed, 21 Oct 2015 07:28:00 -0000", 0),
            ("Fri, 31 Dec 9999 23:59:59 -0000", NanitRateLimited.MAX_RETRY_AFTER),
            ("Sun Nov  6 08:49:37 1994", 0),
            ("Fri Dec 31 23:59:59 9999", NanitRateLimited.MAX_RETRY_AFTER),
            # An unknown zone is not a usable date, whatever follows it.
            ("Sun, 06 Nov 1994 08:49:37 XYZ", None),
            ("Fri, 31 Dec 9999 23:59:59 XYZ", None),
            ("Fri, 31 Dec 9999 23:59:59 XYZ -0000", None),
            ("Fri, 31 Dec 9999 23:59:59 XYZ GMT", None),
        ],
    )
    async def test_get_calendar_throttled_keeps_a_bounded_retry_after(
        self, client: NanitRestClient, header: str | None, expected: int | None
    ) -> None:
        headers = {"Retry-After": header} if header is not None else None
        with mock_api() as m:
            m.get(CALENDAR_URL, status=429, body="slow down baby123", headers=headers)

            with pytest.raises(NanitRateLimited) as err:
                await self._fetch(client)

        assert isinstance(err.value, NanitRequestRefused)
        assert err.value.status == 429
        assert err.value.retry_after == expected
        assert err.value.__cause__ is None
        assert err.value.__context__ is None
        assert str(err.value) == "Calendar fetch failed with HTTP 429"

    async def test_get_calendar_throttled_counts_an_http_date_from_now(
        self, client: NanitRestClient
    ) -> None:
        moment = datetime.now(UTC) + timedelta(seconds=600)
        with mock_api() as m:
            m.get(CALENDAR_URL, status=429, headers={"Retry-After": format_datetime(moment, True)})

            with pytest.raises(NanitRateLimited) as err:
                await self._fetch(client)

        assert err.value.retry_after is not None
        assert 590 <= err.value.retry_after <= 601

    async def test_get_calendar_throttled_counts_an_asctime_date_from_now_as_utc(
        self, client: NanitRestClient
    ) -> None:
        """The asctime form, such as "Sun Nov  6 08:49:37 1994", has no zone: it is GMT."""
        moment = datetime.now(UTC) + timedelta(seconds=600)
        header = f"{moment:%a %b} {moment.day:2d} {moment:%H:%M:%S %Y}"
        with mock_api() as m:
            m.get(CALENDAR_URL, status=429, headers={"Retry-After": header})

            with pytest.raises(NanitRateLimited) as err:
                await self._fetch(client)

        assert err.value.retry_after is not None
        assert 590 <= err.value.retry_after <= 601

    async def test_get_calendar_throttled_reads_no_wait_from_a_future_date_in_an_unknown_zone(
        self, client: NanitRestClient
    ) -> None:
        moment = datetime.now(UTC) + timedelta(seconds=600)
        header = format_datetime(moment, True).replace("GMT", "XYZ")
        with mock_api() as m:
            m.get(CALENDAR_URL, status=429, headers={"Retry-After": header})

            with pytest.raises(NanitRateLimited) as err:
                await self._fetch(client)

        assert err.value.retry_after is None

    @pytest.mark.parametrize(
        "value",
        # Arabic-Indic digits, a fullwidth digit, and an ASCII digit before an Arabic-Indic one.
        [chr(0x661) + chr(0x662), chr(0xFF15), "1" + chr(0x660)],
        ids=["arabic_indic", "fullwidth", "mixed"],
    )
    def test_retry_after_reads_non_ascii_digits_as_no_wait(self, value: str) -> None:
        assert rest_module._retry_after(value) is None

    @pytest.mark.parametrize(
        "method", ["async_get_calendar", "async_get_calendar_result", "async_get_calendar_details"]
    )
    @pytest.mark.parametrize("compressed", [False, True], ids=["plain", "gzip"])
    async def test_get_calendar_refuses_an_answer_over_the_size_limit_unread(
        self,
        client: NanitRestClient,
        session: FakeSession,
        monkeypatch: pytest.MonkeyPatch,
        method: str,
        compressed: bool,
    ) -> None:
        """Counted after decompression: a small gzip body can hold a large answer."""
        monkeypatch.setattr(rest_module, "MAX_CALENDAR_BYTES", 10_000)
        parsed: list[object] = []
        monkeypatch.setattr(rest_module, "_calendar_rows", lambda body: parsed.append(body))
        responses = _record_responses(session, monkeypatch)
        rows = [{"uid": f"d{i}", "type": "diaper_change", "time": 1700000000} for i in range(500)]
        raw = json.dumps({"calendar": rows}).encode()
        assert len(raw) > 10_000
        with mock_api() as m:
            if compressed:
                body = gzip.compress(raw)
                assert len(body) < 10_000
                m.get(CALENDAR_URL, body=body, headers={"Content-Encoding": "gzip"})
            else:
                m.get(CALENDAR_URL, body=raw)

            with pytest.raises(NanitResponseTooLarge) as err:
                await getattr(client, method)("token123", "baby123", 1700000000, 1700086400)

        assert isinstance(err.value, NanitConnectionError)
        assert str(err.value) == "Calendar response larger than 10000 bytes"
        assert err.value.__cause__ is None
        assert err.value.__context__ is None
        assert parsed == []
        (resp,) = responses
        assert resp.closed

    async def test_get_calendar_reads_an_answer_just_under_the_size_limit(
        self, client: NanitRestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        raw = json.dumps({"calendar": [{"uid": "d1", "type": "diaper_change", "time": 1}]})
        monkeypatch.setattr(rest_module, "MAX_CALENDAR_BYTES", len(raw))
        with mock_api() as m:
            m.get(CALENDAR_URL, body=raw)
            fetch = await client.async_get_calendar_result(
                "token123", "baby123", 1700000000, 1700086400
            )
        assert len(fetch.logs) == 1

    async def test_read_at_most_stops_a_streamed_body_without_a_length(self) -> None:
        class Content:
            def __init__(self) -> None:
                self.chunks_read = 0

            async def iter_chunked(self, _size: int) -> Any:
                for _ in range(100):
                    self.chunks_read += 1
                    yield b"x" * 1000

        resp = MagicMock(content_length=None, content=Content())
        assert await rest_module._async_read_at_most(resp, 4500) is None
        assert resp.content.chunks_read == 5
        resp = MagicMock(content_length=None, content=Content())
        assert await rest_module._async_read_at_most(resp, 100_000) == b"x" * 100_000

    @pytest.mark.parametrize("details", [False, True], ids=["result", "details"])
    @pytest.mark.parametrize("large", [False, True], ids=["small", "large"])
    async def test_get_calendar_parses_a_large_answer_off_the_event_loop(
        self, client: NanitRestClient, monkeypatch: pytest.MonkeyPatch, details: bool, large: bool
    ) -> None:
        rows = [
            {"uid": f"b{i}", "type": "bottle_feed", "time": 1700000000 + i, "feed_amount": 90}
            for i in range(50)
        ]
        raw = json.dumps({"calendar": rows})
        monkeypatch.setattr(
            rest_module, "OFF_LOOP_CALENDAR_BYTES", len(raw) - 1 if large else len(raw)
        )
        loop_thread = threading.get_ident()
        threads: list[int] = []
        real_rows = rest_module._calendar_rows

        def rows_in(body: bytes) -> list[Any]:
            threads.append(threading.get_ident())
            return real_rows(body)

        monkeypatch.setattr(rest_module, "_calendar_rows", rows_in)
        with mock_api() as m:
            m.get(CALENDAR_URL, body=raw)
            method = (
                client.async_get_calendar_details if details else client.async_get_calendar_result
            )
            fetch = await method("token123", "baby123", 1700000000, 1700086400)

        count = len(fetch.entries) if isinstance(fetch, CareLogDetailFetch) else len(fetch.logs)
        assert count == 50
        assert fetch.dropped == 0
        (thread,) = threads
        assert (thread != loop_thread) is large

    async def test_get_calendar_invalid_json_off_the_loop_is_fixed_text(
        self, client: NanitRestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(rest_module, "OFF_LOOP_CALENDAR_BYTES", 0)
        with mock_api() as m:
            m.get(CALENDAR_URL, body='{"calendar": [baby123')

            with pytest.raises(NanitConnectionError) as err:
                await self._fetch(client)

        assert str(err.value) == "Invalid calendar response: JSONDecodeError"
        assert err.value.__cause__ is None
        assert err.value.__context__ is None

    @pytest.mark.parametrize("status", [400, 404, 422, 500, 503])
    async def test_get_calendar_other_failures_are_not_refusals(
        self, client: NanitRestClient, status: int
    ) -> None:
        with mock_api() as m:
            m.get(CALENDAR_URL, status=status)

            with pytest.raises(NanitConnectionError) as err:
                await self._fetch(client)

        assert not isinstance(err.value, NanitRequestRefused)

    async def test_get_calendar_timeout_is_connection_error(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(CALENDAR_URL, exception=TimeoutError())

            with pytest.raises(NanitConnectionError) as err:
                await self._fetch(client)

        assert str(err.value) == "Calendar fetch failed: TimeoutError"

    async def test_get_calendar_client_error_never_repeats_the_url(
        self, client: NanitRestClient
    ) -> None:
        """aiohttp's redirect-loop error quotes the request URL, which carries the baby's uid."""
        url = URL(CALENDAR_URL)
        redirect_loop = TooManyRedirects(
            RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url), ()
        )
        assert "baby123" in str(redirect_loop)
        with mock_api() as m:
            m.get(CALENDAR_URL, exception=redirect_loop)

            with pytest.raises(NanitConnectionError) as err:
                await self._fetch(client)

        assert str(err.value) == "Calendar fetch failed: TooManyRedirects"

    async def test_get_calendar_non_json_is_connection_error(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(CALENDAR_URL, status=200, body="<html>oops</html>", content_type="text/html")

            with pytest.raises(NanitConnectionError) as err:
                await self._fetch(client)

        # aiohttp's own error would quote the URL, and with it the baby's uid:
        # it is not chained.
        assert err.value.__cause__ is None
        assert err.value.__context__ is None
        assert str(err.value) == "Invalid calendar response: ContentTypeError"

    @pytest.mark.parametrize(
        ("status", "content_type", "error"),
        [
            (401, "application/json", NanitAuthError),
            (403, "application/json", NanitRequestRefused),
            (429, "application/json", NanitRateLimited),
            (500, "application/json", NanitConnectionError),
            (200, "text/html", NanitConnectionError),
        ],
        ids=["unauthorized", "forbidden", "throttled", "server_error", "not_json"],
    )
    async def test_get_calendar_releases_the_response_on_every_error(
        self,
        client: NanitRestClient,
        session: FakeSession,
        monkeypatch: pytest.MonkeyPatch,
        status: int,
        content_type: str,
        error: type[Exception],
    ) -> None:
        """An error body left unread would keep its connection out of the pool."""
        responses = _record_responses(session, monkeypatch)
        # Too long to arrive with the headers, so only a release frees it.
        body = "x" * (4 * 1024 * 1024)
        with mock_api() as m:
            m.get(CALENDAR_URL, status=status, body=body, content_type=content_type)

            with pytest.raises(error) as err:
                await self._fetch(client)

        (resp,) = responses
        assert resp.closed
        assert resp.connection is None
        assert err.value.__cause__ is None
        assert err.value.__context__ is None

    async def test_get_calendar_transport_error_leaves_no_response_open(
        self, client: NanitRestClient, session: FakeSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        responses = _record_responses(session, monkeypatch)
        with mock_api() as m:
            m.get(CALENDAR_URL, exception=ClientConnectionError("down"))

            with pytest.raises(NanitConnectionError):
                await self._fetch(client)

        # No response was ever handed over, so there is nothing to release.
        assert responses == []

    async def test_get_calendar_releases_the_response_it_read(
        self, client: NanitRestClient, session: FakeSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        responses = _record_responses(session, monkeypatch)
        with mock_api() as m:
            m.get(CALENDAR_URL, payload={"calendar": []})
            assert await self._fetch(client) == []

        (resp,) = responses
        assert resp.closed
        assert resp.connection is None

    @pytest.mark.parametrize(
        "method", ["async_get_calendar", "async_get_calendar_result", "async_get_calendar_details"]
    )
    @pytest.mark.parametrize(
        "failure", ["redirect_loop", "forbidden", "throttled", "server_error", "not_json"]
    )
    async def test_no_calendar_error_traceback_holds_the_baby_uid(
        self, client: NanitRestClient, method: str, failure: str
    ) -> None:
        """The whole traceback a coordinator would log, not just the outer text."""
        url = URL(CALENDAR_URL)
        with mock_api() as m:
            if failure == "redirect_loop":
                redirect_loop = TooManyRedirects(
                    RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url), ()
                )
                assert "baby123" in str(redirect_loop)
                m.get(CALENDAR_URL, exception=redirect_loop)
            elif failure == "forbidden":
                m.get(CALENDAR_URL, status=403)
            elif failure == "throttled":
                m.get(CALENDAR_URL, status=429, headers={"Retry-After": "60"})
            elif failure == "server_error":
                m.get(CALENDAR_URL, status=500)
            else:
                m.get(CALENDAR_URL, status=200, body="<html>oops</html>", content_type="text/html")

            # A name, not the literal, so the traceback's own source lines don't hold it.
            baby_uid = "baby123"
            with pytest.raises(NanitConnectionError) as err:
                await getattr(client, method)("token123", baby_uid, 1700000000, 1700086400)

        shown = "".join(traceback.format_exception(err.value))
        assert "Calendar fetch failed" in shown or "Invalid calendar response" in shown
        assert "baby123" not in shown


class TestClientCalendarErrors:
    """The client's own calendar methods, through a token refresh and the 401 retry."""

    @pytest.mark.parametrize(
        "method", ["async_get_calendar", "async_get_calendar_result", "async_get_calendar_details"]
    )
    async def test_no_traceback_holds_the_baby_uid(self, session: FakeSession, method: str) -> None:
        url = URL(CALENDAR_URL)
        redirect_loop = TooManyRedirects(
            RequestInfo(url, "GET", CIMultiDictProxy(CIMultiDict()), url), ()
        )
        client = NanitClient(session)
        client.restore_tokens("old_acc", "old_ref")
        tokens = {"access_token": "new_acc", "refresh_token": "new_ref"}
        with mock_api() as m:
            m.post(REFRESH_URL, payload=tokens)
            m.get(CALENDAR_URL, status=401)
            m.post(REFRESH_URL, payload=tokens)
            m.get(CALENDAR_URL, exception=redirect_loop)

            # A name, not the literal, so the traceback's own source lines don't hold it.
            baby_uid = "baby123"
            with pytest.raises(NanitConnectionError) as err:
                await getattr(client, method)(baby_uid, 1700000000, 1700086400)

        shown = "".join(traceback.format_exception(err.value))
        assert "Calendar fetch failed: TooManyRedirects" in shown
        assert "baby123" not in shown


class TestGetCalendarDetails:
    """The one path that keeps notes and names. All text here is made up."""

    async def _fetch(self, client: NanitRestClient, rows: list[object]) -> CareLogDetailFetch:
        with mock_api() as m:
            m.get(CALENDAR_URL, payload={"calendar": rows})
            return await client.async_get_calendar_details(
                "token123", "baby123", 1700000000, 1700086400
            )

    @staticmethod
    def _row(**fields: object) -> dict[str, object]:
        return {"uid": "d1", "type": "diaper_change", "time": 1700000100, **fields}

    async def test_keeps_the_entry_with_its_note_and_logger(self, client: NanitRestClient) -> None:
        result = await self._fetch(
            client,
            [
                self._row(
                    change_type="pee",
                    status="logged",
                    comment="Before the walk",
                    user={"name": "Sam Example", "relation": "guardian"},
                ),
                {"uid": "bad", "time": 1700000100},
            ],
        )

        assert result == CareLogDetailFetch(
            entries=(
                CareLogEntry(
                    log=CareLog(
                        uid="d1",
                        log_type="diaper_change",
                        timestamp=1700000100.0,
                        baby_uid="baby123",
                        change_type="pee",
                        status="logged",
                    ),
                    detail=CareLogDetail(
                        comment="Before the walk",
                        user_name="Sam Example",
                        user_relation="guardian",
                    ),
                ),
            ),
            start=1700000000,
            end=1700086400,
            dropped=1,
        )

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("  two\t\tspaces \n and\r\nlines  ", "two spaces and lines"),
            ("bell\x07 and nul\x00 and del\x7f", "bell and nul and del"),
            ("c1\x85next\x9bcsi", "c1 nextcsi"),
            ("right\u202eto left\u202c", "rightto left"),
            ("zero\u200bwidth\u2060joiner\ufeff", "zerowidthjoiner"),
            ("line\u2028sep\u2029para", "line sep para"),
            ("lone \ud800 surrogate", "lone surrogate"),
            ("<b>bold</b> & <script>alert(1)</script>", "<b>bold</b> & <script>alert(1)</script>"),
            ("Café, naïve, 日本語, emoji 🍼", "Café, naïve, 日本語, emoji 🍼"),
            ("", None),
            ("   \t\n ", None),
            ("\u200b\u202e", None),
            (42, None),
            (None, None),
            (["a note"], None),
            ({"text": "a note"}, None),
        ],
    )
    async def test_cleans_the_note(
        self, client: NanitRestClient, raw: object, expected: str | None
    ) -> None:
        result = await self._fetch(client, [self._row(comment=raw)])

        assert result.entries[0].detail.comment == expected

    async def test_caps_oversized_text(self, client: NanitRestClient) -> None:
        result = await self._fetch(
            client,
            [
                self._row(
                    comment="n" * 10_000,
                    user={"name": "a" * 99 + " bcd", "relation": "r" * 51},
                ),
            ],
        )

        detail = result.entries[0].detail
        assert detail.comment == "n" * 500
        # Cut at the cap, then trimmed: no trailing space is left.
        assert detail.user_name == "a" * 99
        assert detail.user_relation == "r" * 50

    @pytest.mark.parametrize(
        "user",
        [
            None,
            "Sam Example",
            ["Sam Example"],
            {},
            {"name": None, "relation": 3},
        ],
    )
    async def test_missing_or_malformed_user(self, client: NanitRestClient, user: object) -> None:
        result = await self._fetch(client, [self._row(user=user)])

        assert result.entries[0].detail == CareLogDetail()

    async def test_row_without_user_or_comment(self, client: NanitRestClient) -> None:
        result = await self._fetch(client, [self._row()])

        assert result.entries[0].detail == CareLogDetail()

    async def test_repr_never_shows_the_text(self, client: NanitRestClient) -> None:
        result = await self._fetch(
            client,
            [
                self._row(
                    comment="MARKER-NOTE-7f3a",
                    user={"name": "MARKER-NAME-7f3a", "relation": "MARKER-RELATION-7f3a"},
                )
            ],
        )

        assert result.entries[0].detail.comment == "MARKER-NOTE-7f3a"
        for shown in (repr(result), str(result), f"{result.entries[0].detail}"):
            assert "MARKER" not in shown

    async def test_fetch_reprs_show_only_counts(self, client: NanitRestClient) -> None:
        """No entry id, baby uid, time or measurement in either fetch's printed form."""
        rows = [
            {
                "uid": "zqentry4417",
                "type": "bottle_feed",
                "time": 1700000123,
                "feed_amount": 87.5,
                "created_at": 1700000456,
            },
            {"uid": "zqentry4418", "type": "nursing", "time": 1700000789, "left_duration": 613},
            {"type": "diaper_change", "time": 1700000100},
        ]
        detail_fetch = await self._fetch(client, rows)
        with mock_api() as m:
            m.get(CALENDAR_URL, payload={"calendar": rows})
            numbers_fetch = await client.async_get_calendar_result(
                "token123", "baby123", 1700000000, 1700086400
            )

        assert len(detail_fetch.entries) == len(numbers_fetch.logs) == 2
        shown = [
            repr(numbers_fetch),
            str(numbers_fetch),
            repr(detail_fetch),
            str(detail_fetch),
            repr(detail_fetch.entries),
            f"{detail_fetch.entries[0]}",
        ]
        for text in shown:
            for planted in ("zqentry", "baby123", "1700000", "87.5", "613"):
                assert planted not in text, (planted, text)
        assert repr(numbers_fetch) == "CareLogFetch(<2 entries>, dropped=1)"
        assert repr(detail_fetch) == "CareLogDetailFetch(<2 entries>, dropped=1)"
        assert repr(detail_fetch.entries[0]) == "CareLogEntry(<bottle_feed>)"

    async def test_skips_malformed_rows_like_the_numbers_only_fetch(
        self, client: NanitRestClient
    ) -> None:
        result = await self._fetch(
            client,
            [
                "not a row",
                {"uid": "x", "type": "Bad Type", "time": 1700000100, "comment": "kept?"},
                self._row(comment="kept"),
            ],
        )

        assert [entry.detail.comment for entry in result.entries] == ["kept"]
        assert result.dropped == 2

    async def test_unauthorized(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(CALENDAR_URL, status=401)

            with pytest.raises(NanitAuthError):
                await client.async_get_calendar_details(
                    "token123", "baby123", 1700000000, 1700086400
                )

    async def test_timeout_error_names_only_its_type(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(CALENDAR_URL, exception=TimeoutError())

            with pytest.raises(NanitConnectionError) as err:
                await client.async_get_calendar_details(
                    "token123", "baby123", 1700000000, 1700086400
                )

        assert str(err.value) == "Calendar fetch failed: TimeoutError"

    async def test_numbers_only_fetches_never_build_the_detail(
        self, client: NanitRestClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def forbidden(*args: object, **kwargs: object) -> CareLogDetail:
            raise AssertionError("the numbers-only path built a CareLogDetail")

        monkeypatch.setattr("aionanit.rest.CareLogDetail", forbidden)
        row = self._row(comment="MARKER-NOTE-7f3a", user={"name": "MARKER-NAME-7f3a"})
        with mock_api() as m:
            m.get(CALENDAR_URL, payload={"calendar": [row]})
            m.get(CALENDAR_URL, payload={"calendar": [row]})
            logs = await client.async_get_calendar("token123", "baby123", 1700000000, 1700086400)
            result = await client.async_get_calendar_result(
                "token123", "baby123", 1700000000, 1700086400
            )

        assert [type(log) for log in (*logs, *result.logs)] == [CareLog, CareLog]
        assert "MARKER" not in repr((logs, result))


class TestAddCareLog:
    """Answers are shaped like the live one to a new entry, with made-up values."""

    _DIAPER = NewDiaperChange(time=1700000000, change_type="pee")

    @staticmethod
    def _saved(**changes: object) -> dict[str, object]:
        """Return Nanit's answer to ``_DIAPER``, with some fields changed."""
        entry: dict[str, object] = {
            "uid": "log_1-A",
            "baby_uid": "baby123",
            "type": "diaper_change",
            "time": 1700000000,
            "change_type": "pee",
            "comment": "",
            "created_at": "2023-11-14T22:13:25.123Z",
            "user": {"name": "Sam Example", "relation": "dad"},
        }
        return {"diary_log": {**entry, **changes}}

    async def _add(self, client: NanitRestClient, entry: NewCareLog = _DIAPER) -> CareLog | None:
        return await client.async_add_care_log("token123", "baby123", entry)

    @pytest.mark.parametrize(
        ("entry", "body"),
        [
            (
                NewDiaperChange(time=1700000000, change_type="mixed"),
                {"type": "diaper_change", "comment": "", "change_type": "mixed"},
            ),
            (
                NewDiaperChange(time=1700000000, change_type="dry", comment="all good"),
                {"type": "diaper_change", "comment": "all good", "change_type": "dry"},
            ),
            (
                NewBottleFeed(time=1700000000, amount_ml=118.29),
                {"type": "bottle_feed", "comment": "", "feed_amount": 118.29},
            ),
            (
                NewNursing(time=1700000000, left_duration_s=480, right_duration_s=0),
                {"type": "nursing", "comment": "", "left_duration": 480, "right_duration": 0},
            ),
            (
                NewPumping(
                    time=1700000000, left_amount_ml=60.5, right_amount_ml=0.0, duration_s=900
                ),
                {
                    "type": "pumping",
                    "comment": "",
                    "left_amount": 60.5,
                    "right_amount": 0,
                    "duration": 900,
                },
            ),
        ],
        ids=["diaper", "note", "bottle", "nursing", "pumping"],
    )
    async def test_sends_one_flat_body(
        self,
        client: NanitRestClient,
        session: FakeSession,
        monkeypatch: pytest.MonkeyPatch,
        entry: NewCareLog,
        body: dict[str, object],
    ) -> None:
        sent = _record_posts(session, monkeypatch)
        with mock_api() as m:
            m.post(DIARY_URL, status=201, payload={})
            await self._add(client, entry)

        ((url, kwargs),) = sent
        assert url == DIARY_URL
        assert kwargs["json"] == {**body, "time": 1700000000}
        assert kwargs["headers"]["Authorization"] == "token123"
        assert kwargs["headers"]["nanit-api-version"] == "1"
        # A reload waits for an entry on its way, so for no longer than this.
        assert kwargs["timeout"].total == 15

    @pytest.mark.parametrize("uid", ["", "baby123/../baby456", "baby123?x=1", "b" * 65])
    async def test_nothing_is_sent_for_a_malformed_baby_uid(
        self, client: NanitRestClient, uid: str
    ) -> None:
        with mock_api(), pytest.raises(ValueError, match="Not a baby uid") as err:
            await client.async_add_care_log("token123", uid, self._DIAPER)
        assert str(err.value) == "Not a baby uid"

    async def test_a_whole_amount_is_sent_as_a_whole_number(
        self, client: NanitRestClient, session: FakeSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """As the app sends it: 120, not 120.0."""
        sent = _record_posts(session, monkeypatch)
        with mock_api() as m:
            m.post(DIARY_URL, status=201, payload={})
            await self._add(client, NewBottleFeed(time=1700000000, amount_ml=120.0))

        ((_url, kwargs),) = sent
        assert json.dumps(kwargs["json"]["feed_amount"]) == "120"

    @pytest.mark.parametrize("status", [200, 201, 202])
    async def test_returns_the_entry_nanit_saved(
        self, client: NanitRestClient, status: int
    ) -> None:
        with mock_api() as m:
            m.post(DIARY_URL, status=status, payload=self._saved())
            saved = await self._add(client)

        assert saved == CareLog(
            uid="log_1-A",
            log_type="diaper_change",
            timestamp=1700000000.0,
            baby_uid="baby123",
            change_type="pee",
            logged_at=datetime(2023, 11, 14, 22, 13, 25, 123000, tzinfo=UTC).timestamp(),
        )

    async def test_an_answer_without_the_baby_is_used(self, client: NanitRestClient) -> None:
        answer = self._saved()
        entry = answer["diary_log"]
        assert isinstance(entry, dict)
        del entry["baby_uid"]
        with mock_api() as m:
            m.post(DIARY_URL, status=201, payload=answer)
            saved = await self._add(client)

        assert saved is not None
        assert saved.baby_uid == "baby123"

    @pytest.mark.parametrize(
        "changes",
        [
            {"baby_uid": "baby456"},
            {"baby_uid": 7},
            {"type": "bottle_feed"},
            {"type": None},
            {"uid": None},
            {"uid": ""},
            {"uid": "a/../b"},
            {"uid": "x" * 65},
            {"time": "2023-11-14"},
        ],
    )
    async def test_an_entry_that_is_not_the_one_sent_is_not_returned(
        self, client: NanitRestClient, changes: dict[str, object]
    ) -> None:
        """Accepted all the same: None, never an error."""
        with mock_api() as m:
            m.post(DIARY_URL, status=201, payload=self._saved(**changes))
            assert await self._add(client) is None

    @pytest.mark.parametrize(
        "body",
        [
            b"",
            b"<html>ok</html>",
            b"\xff\xfe\xff",
            b"null",
            b"[]",
            b"{}",
            b'{"diary_log": null}',
            b'{"diary_log": []}',
            b"[" * 60_000,
            b'{"diary_log": ' + b"1" * 6_000 + b"}",
        ],
        ids=[
            "empty",
            "html",
            "not_text",
            "null",
            "list",
            "no_entry",
            "null_entry",
            "entry_not_an_object",
            "nested_too_deep",
            "huge_number",
        ],
    )
    async def test_an_unreadable_answer_is_still_a_yes(
        self, client: NanitRestClient, body: bytes
    ) -> None:
        with mock_api() as m:
            m.post(DIARY_URL, status=201, body=body)
            assert await self._add(client) is None

    @pytest.mark.parametrize(
        "body",
        [
            {"message": "Validation failed: spit up"},
            {"error": "spit up"},
            {"error": {"code": 7}, "diary_log": None},
        ],
    )
    async def test_an_error_in_place_of_the_entry_is_not_a_yes(
        self,
        client: NanitRestClient,
        session: FakeSession,
        monkeypatch: pytest.MonkeyPatch,
        body: dict[str, object],
    ) -> None:
        """Nor a no: Nanit may have saved the entry."""
        responses = _record_responses(session, monkeypatch, "post")
        with mock_api() as m:
            m.post(DIARY_URL, status=200, payload=body)

            with pytest.raises(NanitConnectionError) as err:
                await self._add(client)

        assert not isinstance(err.value, NanitRequestRefused)
        assert str(err.value) == "Care log entry answered with an error"
        (resp,) = responses
        assert resp.closed

    async def test_a_message_next_to_the_entry_is_a_yes(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(DIARY_URL, status=201, payload={**self._saved(), "message": "Created"})
            assert await self._add(client) is not None

    async def test_an_answer_over_the_size_limit_is_still_a_yes(
        self, client: NanitRestClient, session: FakeSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        responses = _record_responses(session, monkeypatch, "post")
        answer = self._saved(comment="x" * rest_module.MAX_ADDED_ENTRY_BYTES)
        with mock_api() as m:
            m.post(DIARY_URL, status=201, payload=answer)
            assert await self._add(client) is None

        (resp,) = responses
        assert resp.closed
        assert resp.connection is None

    @pytest.mark.parametrize("error", [TimeoutError(), ClientConnectionError("cut")])
    async def test_an_answer_cut_short_is_still_a_yes(
        self, client: NanitRestClient, monkeypatch: pytest.MonkeyPatch, error: Exception
    ) -> None:
        async def cut(resp: ClientResponse, limit: int) -> bytes | None:
            raise error

        monkeypatch.setattr(rest_module, "_async_read_at_most", cut)
        with mock_api() as m:
            m.post(DIARY_URL, status=201, payload=self._saved())
            assert await self._add(client) is None

    async def test_unauthorized(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(DIARY_URL, status=401)

            with pytest.raises(NanitAuthError):
                await self._add(client)

    @pytest.mark.parametrize("status", [403, 422])
    async def test_a_refusal_keeps_only_its_status(
        self, client: NanitRestClient, status: int
    ) -> None:
        """A 422 is a refusal here: Nanit checked the entry and didn't save it."""
        with mock_api() as m:
            m.post(DIARY_URL, status=status, body="baby123: spit up")

            with pytest.raises(NanitRequestRefused) as err:
                await self._add(client)

        assert err.value.status == status
        assert not isinstance(err.value, NanitRateLimited)
        assert str(err.value) == f"Care log entry failed with HTTP {status}"

    async def test_throttled(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(DIARY_URL, status=429, headers={"Retry-After": "120"})

            with pytest.raises(NanitRateLimited) as err:
                await self._add(client)

        assert err.value.retry_after == 120

    @pytest.mark.parametrize(
        ("status", "error"),
        [
            (401, NanitAuthError),
            (403, NanitRequestRefused),
            (422, NanitRequestRefused),
            (429, NanitRateLimited),
        ],
    )
    async def test_a_session_that_raises_for_errors_changes_nothing(
        self,
        client: NanitRestClient,
        session: FakeSession,
        monkeypatch: pytest.MonkeyPatch,
        status: int,
        error: type[Exception],
    ) -> None:
        async with ClientSession(raise_for_status=True) as strict:
            monkeypatch.setattr(session, "_session", strict)
            with mock_api() as m:
                m.post(DIARY_URL, status=status)

                with pytest.raises(error):
                    await self._add(client)
            monkeypatch.undo()

    @pytest.mark.parametrize("status", [400, 404, 409, 500, 502, 503])
    async def test_any_other_answer_is_not_a_refusal(
        self, client: NanitRestClient, status: int
    ) -> None:
        """Nanit may have saved the entry, so it must not read as "not saved"."""
        with mock_api() as m:
            m.post(DIARY_URL, status=status)

            with pytest.raises(NanitConnectionError) as err:
                await self._add(client)

        assert not isinstance(err.value, NanitRequestRefused)
        assert str(err.value) == f"Care log entry failed with HTTP {status}"

    @pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
    async def test_a_redirect_is_not_followed(self, client: NanitRestClient, status: int) -> None:
        """Following one could send the entry a second time."""
        with mock_api() as m:
            # Followed, this would ask the test server for an address it doesn't have.
            m.post(DIARY_URL, status=status, headers={"Location": "/elsewhere"})

            with pytest.raises(NanitConnectionError) as err:
                await self._add(client)

        assert not isinstance(err.value, NanitRequestRefused)
        assert str(err.value) == f"Care log entry failed with HTTP {status}"

    @pytest.mark.parametrize(
        "error", [TimeoutError(), ClientConnectionError("baby123"), ValueError("baby123")]
    )
    async def test_no_usable_answer_is_a_connection_error(
        self, client: NanitRestClient, error: Exception
    ) -> None:
        """The caller's session can raise a ValueError: Home Assistant's reads a redirect's URL."""
        with mock_api() as m:
            m.post(DIARY_URL, exception=error)

            with pytest.raises(NanitConnectionError) as err:
                await self._add(client)

        assert not isinstance(err.value, NanitRequestRefused)
        assert str(err.value) == f"Care log entry failed: {type(error).__name__}"

    @pytest.mark.parametrize("status", [401, 403, 422, 429, 500, 302])
    async def test_every_error_releases_the_response_and_holds_nothing_personal(
        self,
        client: NanitRestClient,
        session: FakeSession,
        monkeypatch: pytest.MonkeyPatch,
        status: int,
    ) -> None:
        """The whole traceback Home Assistant could log, not just the outer text."""
        responses = _record_responses(session, monkeypatch, "post")
        # Names, not literals, so the traceback's own source lines don't hold them.
        baby_uid, note = "baby123", "spit up"
        entry = NewBottleFeed(time=1700000000, amount_ml=118.29, comment=note)
        with mock_api() as m:
            m.post(DIARY_URL, status=status, body=note * 1_000_000)

            with pytest.raises((NanitAuthError, NanitConnectionError)) as err:
                await client.async_add_care_log("token123", baby_uid, entry)

        (resp,) = responses
        assert resp.closed
        assert resp.connection is None
        assert err.value.__cause__ is None
        assert err.value.__context__ is None
        shown = "".join(traceback.format_exception(err.value))
        for private in (baby_uid, note, "118.29", "1700000000"):
            assert private not in shown

    def test_a_new_entry_prints_only_its_kind(self) -> None:
        entry = NewBottleFeed(time=1700000000, amount_ml=118.29, comment="spit up")
        assert repr(entry) == str(entry) == "NewBottleFeed(...)"


class TestGetDeviceToken:
    async def test_get_device_token_success(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(
                DEVICE_TOKEN_URL,
                payload={"user_device_token": {"token": "dev_tok_abc"}},
            )
            token = await client.async_get_device_token("acc123", "spk001")

        assert token == "dev_tok_abc"

    async def test_get_device_token_unauthorized(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(DEVICE_TOKEN_URL, status=401)

            with pytest.raises(NanitAuthError, match="Access token invalid"):
                await client.async_get_device_token("bad_token", "spk001")

    async def test_get_device_token_connection_error(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(DEVICE_TOKEN_URL, exception=ClientConnectionError("timeout"))

            with pytest.raises(NanitConnectionError):
                await client.async_get_device_token("acc123", "spk001")

    async def test_get_device_token_empty_response(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(DEVICE_TOKEN_URL, payload={"user_device_token": {}})

            with pytest.raises(NanitConnectionError, match="No token"):
                await client.async_get_device_token("acc123", "spk001")

    async def test_get_device_token_timeout_is_connection_error(
        self, client: NanitRestClient
    ) -> None:
        """aiohttp's total timeout raises builtin TimeoutError, not ClientError."""
        with mock_api() as m:
            m.get(DEVICE_TOKEN_URL, exception=TimeoutError())

            with pytest.raises(NanitConnectionError):
                await client.async_get_device_token("acc123", "spk001")

    async def test_get_device_token_malformed_body_is_connection_error(
        self, client: NanitRestClient
    ) -> None:
        with mock_api() as m:
            m.get(DEVICE_TOKEN_URL, status=200, body="not json", content_type="text/html")

            with pytest.raises(NanitConnectionError, match="Invalid udtokens response"):
                await client.async_get_device_token("acc123", "spk001")


class TestHttpErrorClassification:
    """Statuses the explicit checks don't catch must still classify.

    Everything maps to NanitConnectionError: the explicit checks that run
    first already cover every real credential rejection, and Nanit uses
    403 for subscription gating (per the probe tooling), not credentials,
    so auth mapping here would raise a reauth prompt that can never
    succeed. Nothing may escape as a raw aiohttp exception: an
    unclassified 4xx used to hard-fail setup with no retry (or spam
    tracebacks from the events poll).
    """

    async def test_login_forbidden_is_connection_error(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(LOGIN_URL, status=403, payload={})
            with pytest.raises(NanitConnectionError, match="HTTP 403"):
                await client.async_login("user@test.com", "pass123")

    async def test_login_unexpected_4xx_is_connection_error(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(LOGIN_URL, status=418, payload={})
            with pytest.raises(NanitConnectionError, match="HTTP 418"):
                await client.async_login("user@test.com", "pass123")

    async def test_refresh_forbidden_is_connection_error(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.post(REFRESH_URL, status=403, payload={})
            with pytest.raises(NanitConnectionError, match="HTTP 403"):
                await client.async_refresh_token("acc", "ref")

    async def test_refresh_unexpected_4xx_is_connection_error(
        self, client: NanitRestClient
    ) -> None:
        with mock_api() as m:
            m.post(REFRESH_URL, status=400, payload={})
            with pytest.raises(NanitConnectionError, match="HTTP 400"):
                await client.async_refresh_token("acc", "ref")

    async def test_get_babies_forbidden_is_connection_error(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(BABIES_URL, status=403)
            with pytest.raises(NanitConnectionError, match="HTTP 403"):
                await client.async_get_babies("token")

    async def test_get_babies_unexpected_4xx_is_connection_error(
        self, client: NanitRestClient
    ) -> None:
        with mock_api() as m:
            m.get(BABIES_URL, status=404)
            with pytest.raises(NanitConnectionError, match="HTTP 404") as excinfo:
                await client.async_get_babies("token")

        assert isinstance(excinfo.value.__cause__, ClientResponseError)

    async def test_get_events_forbidden_is_connection_error(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(EVENTS_URL, status=403)
            with pytest.raises(NanitConnectionError, match="HTTP 403"):
                await client.async_get_events("token", "baby123")

    async def test_get_events_unexpected_4xx_is_connection_error(
        self, client: NanitRestClient
    ) -> None:
        with mock_api() as m:
            m.get(EVENTS_URL, status=404)
            with pytest.raises(NanitConnectionError, match="HTTP 404"):
                await client.async_get_events("token", "baby123")

    async def test_get_device_token_forbidden_is_connection_error(
        self, client: NanitRestClient
    ) -> None:
        with mock_api() as m:
            m.get(DEVICE_TOKEN_URL, status=403)
            with pytest.raises(NanitConnectionError, match="HTTP 403"):
                await client.async_get_device_token("token", "spk001")

    async def test_get_device_token_unexpected_4xx_is_connection_error(
        self, client: NanitRestClient
    ) -> None:
        with mock_api() as m:
            m.get(DEVICE_TOKEN_URL, status=404)
            with pytest.raises(NanitConnectionError, match="HTTP 404"):
                await client.async_get_device_token("token", "spk001")


class TestGetSpeakerCandidates:
    async def test_parses_every_status(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(
                CANDIDATES_URL,
                payload={
                    "speakers": [
                        {"uid": "spk_a", "name": "Bedroom", "status": "currently-coupled"},
                        {"uid": "spk_b", "name": "Living Room", "status": "available"},
                        {"uid": "spk_c", "name": None, "status": "already-coupled"},
                    ]
                },
            )
            candidates = await client.async_get_speaker_candidates("token123", "baby123")

        assert candidates == [
            SpeakerCandidate(uid="spk_a", name="Bedroom", status="currently-coupled"),
            SpeakerCandidate(uid="spk_b", name="Living Room", status="available"),
            SpeakerCandidate(uid="spk_c", name="", status="already-coupled"),
        ]

    async def test_skips_rows_without_a_uid(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(
                CANDIDATES_URL,
                payload={"speakers": [{"name": "x"}, {"uid": ""}, "junk", {"uid": "spk_b"}]},
            )
            candidates = await client.async_get_speaker_candidates("token123", "baby123")

        assert candidates == [SpeakerCandidate(uid="spk_b", name="", status="")]

    async def test_empty_list_is_authoritative(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(CANDIDATES_URL, payload={"speakers": []})
            candidates = await client.async_get_speaker_candidates("token123", "baby123")

        assert candidates == []

    @pytest.mark.parametrize("payload", [{"speakers": None}, {"devices": []}, ["x"]])
    async def test_unexpected_shape_is_connection_error(
        self, client: NanitRestClient, payload: object
    ) -> None:
        with mock_api() as m:
            m.get(CANDIDATES_URL, payload=payload)

            with pytest.raises(NanitConnectionError):
                await client.async_get_speaker_candidates("token123", "baby123")

    async def test_unauthorized(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(CANDIDATES_URL, status=401)

            with pytest.raises(NanitAuthError):
                await client.async_get_speaker_candidates("bad_token", "baby123")

    async def test_not_found_is_connection_error(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(CANDIDATES_URL, status=404)

            with pytest.raises(NanitConnectionError):
                await client.async_get_speaker_candidates("token123", "baby123")


def _account_speaker_row(uid: str, name: str | None, attached: object, **extra: object) -> dict:
    """A /speakers row shaped like the real response (a Sound + Light-only account)."""
    return {
        "uid": uid,
        "name": name,
        "deleted_at": None,
        "baby": {"attached_to_baby": attached, "baby": None},
        "subscription": None,
        "feature_flags": ["smart_routines_ok_to_wake"],
        **extra,
    }


class TestGetAccountSpeakers:
    async def test_parses_attached_and_unattached(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(
                ACCOUNT_SPEAKERS_URL,
                payload={
                    "speakers": [
                        _account_speaker_row("L151ABC1234567", "Nursery", False),
                        _account_speaker_row("spk_b", "Bedroom", True),
                    ]
                },
            )
            speakers = await client.async_get_account_speakers("token123")

        assert speakers == [
            AccountSpeaker(uid="L151ABC1234567", name="Nursery", attached_to_baby=False),
            AccountSpeaker(uid="spk_b", name="Bedroom", attached_to_baby=True),
        ]

    async def test_skips_deleted_and_rows_without_a_uid(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(
                ACCOUNT_SPEAKERS_URL,
                payload={
                    "speakers": [
                        _account_speaker_row("spk_gone", "Old", False, deleted_at="2026-01-01"),
                        {"name": "no uid"},
                        "junk",
                        _account_speaker_row("spk_b", None, False),
                    ]
                },
            )
            speakers = await client.async_get_account_speakers("token123")

        assert speakers == [AccountSpeaker(uid="spk_b", name="", attached_to_baby=False)]

    @pytest.mark.parametrize("baby", [None, {}, {"attached_to_baby": None}, "x"])
    async def test_unclear_attachment_counts_as_attached(
        self, client: NanitRestClient, baby: object
    ) -> None:
        """Only an explicit false makes a machine unattached."""
        with mock_api() as m:
            row = {"uid": "spk_a", "name": "A", "baby": baby}
            m.get(ACCOUNT_SPEAKERS_URL, payload={"speakers": [row]})
            speakers = await client.async_get_account_speakers("token123")

        assert speakers == [AccountSpeaker(uid="spk_a", name="A", attached_to_baby=True)]

    @pytest.mark.parametrize("payload", [{"speakers": None}, {"devices": []}, ["x"]])
    async def test_unexpected_shape_is_connection_error(
        self, client: NanitRestClient, payload: object
    ) -> None:
        with mock_api() as m:
            m.get(ACCOUNT_SPEAKERS_URL, payload=payload)

            with pytest.raises(NanitConnectionError):
                await client.async_get_account_speakers("token123")

    async def test_unauthorized(self, client: NanitRestClient) -> None:
        with mock_api() as m:
            m.get(ACCOUNT_SPEAKERS_URL, status=401)

            with pytest.raises(NanitAuthError):
                await client.async_get_account_speakers("bad_token")
