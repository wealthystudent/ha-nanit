from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    CONF_ACCESS_TOKEN,
    CONF_EMAIL,
    CONF_PASSWORD,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from aionanit.models import Baby
from aionanit.rest import NanitRestClient
from custom_components.nanit import config_flow as nanit_config_flow
from custom_components.nanit.const import (
    CONF_CAMERA_IPS,
    CONF_MANUAL_SPEAKER_NAME,
    CONF_MANUAL_SPEAKERS,
    CONF_MFA_CODE,
    CONF_REFRESH_TOKEN,
    CONF_SPEAKER_IP,
    CONF_SPEAKER_IPS,
    CONF_SPEAKER_UID,
    CONF_STORE_CREDENTIALS,
    DOMAIN,
)

from .harness import MockConfigEntry


def _as_dict(result: Any) -> dict[str, Any]:
    return cast(dict[str, Any], result)


async def _resolve_hass(hass: Any) -> HomeAssistant:
    if hasattr(hass, "__anext__"):
        return await hass.__anext__()
    return cast(HomeAssistant, hass)


from .conftest import (
    MOCK_ACCESS_TOKEN,
    MOCK_BABY_1,
    MOCK_BABY_3,
    MOCK_EMAIL,
    MOCK_MFA_TOKEN,
    MOCK_PASSWORD,
    MOCK_REFRESH_TOKEN,
    mock_entry_data_v2,
)

pytestmark = [
    pytest.mark.asyncio,
]


@pytest.fixture(autouse=True)
def _auto_enable_custom_integrations(
    enable_custom_integrations,
) -> Iterator[None]:
    yield


@pytest.fixture(autouse=True)
def _ensure_repo_on_syspath() -> Iterator[None]:
    repo_root = Path(__file__).resolve().parents[1]
    repo_root_str = str(repo_root)
    if repo_root_str not in sys.path:
        sys.path.insert(0, repo_root_str)
    yield


async def test_async_step_user_redirects_to_credentials(hass: HomeAssistant) -> None:
    hass = await _resolve_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "user"},
    )

    assert result.get("type") is FlowResultType.FORM
    assert result.get("step_id") == "credentials"


async def test_credentials_valid_login_creates_entry(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    hass = await _resolve_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "user"},
    )

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.CREATE_ENTRY
    assert result_data["result"].version == 2
    assert result_data["result"].unique_id == MOCK_EMAIL
    assert result_data["data"][CONF_EMAIL] == MOCK_EMAIL
    assert CONF_PASSWORD not in result_data["data"]
    assert CONF_STORE_CREDENTIALS not in result_data["data"]


async def test_credentials_mfa_required_goes_to_mfa(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    hass = await _resolve_hass(hass)
    mock_config_flow_client.async_login.side_effect = nanit_config_flow.NanitMfaRequiredError(
        mfa_token=MOCK_MFA_TOKEN
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "user"},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )

    assert result.get("type") is FlowResultType.FORM
    assert result.get("step_id") == "mfa"


async def test_credentials_invalid_auth_shows_error(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    hass = await _resolve_hass(hass)
    mock_config_flow_client.async_login.side_effect = nanit_config_flow.NanitAuthError(
        "bad credentials"
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "user"},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.FORM
    assert result_data.get("step_id") == "credentials"
    assert _as_dict(result_data.get("errors")).get("base") == "invalid_auth"


async def test_credentials_connection_error_shows_error(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    hass = await _resolve_hass(hass)
    mock_config_flow_client.async_login.side_effect = nanit_config_flow.NanitConnectionError(
        "offline"
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "user"},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.FORM
    assert result_data.get("step_id") == "credentials"
    assert _as_dict(result_data.get("errors")).get("base") == "cannot_connect"


async def test_credentials_unknown_error_shows_error(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    hass = await _resolve_hass(hass)
    mock_config_flow_client.async_login.side_effect = Exception("boom")

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "user"},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.FORM
    assert result_data.get("step_id") == "credentials"
    assert _as_dict(result_data.get("errors")).get("base") == "unknown"


async def test_mfa_valid_code_creates_entry(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    hass = await _resolve_hass(hass)
    mock_config_flow_client.async_login.side_effect = nanit_config_flow.NanitMfaRequiredError(
        mfa_token=MOCK_MFA_TOKEN
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "user"},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )
    assert result.get("step_id") == "mfa"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_MFA_CODE: "123456"},
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.CREATE_ENTRY
    assert result_data["result"].unique_id == MOCK_EMAIL


async def test_mfa_invalid_code_shows_error(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    hass = await _resolve_hass(hass)
    mock_config_flow_client.async_login.side_effect = nanit_config_flow.NanitMfaRequiredError(
        mfa_token=MOCK_MFA_TOKEN
    )
    mock_config_flow_client.async_verify_mfa.side_effect = nanit_config_flow.NanitAuthError(
        "bad mfa"
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "user"},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_MFA_CODE: "000000"},
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.FORM
    assert result_data.get("step_id") == "mfa"
    assert _as_dict(result_data.get("errors")).get("base") == "invalid_mfa_code"


async def test_mfa_connection_error_shows_error(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    hass = await _resolve_hass(hass)
    mock_config_flow_client.async_login.side_effect = nanit_config_flow.NanitMfaRequiredError(
        mfa_token=MOCK_MFA_TOKEN
    )
    mock_config_flow_client.async_verify_mfa.side_effect = nanit_config_flow.NanitConnectionError(
        "offline"
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "user"},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_MFA_CODE: "000000"},
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.FORM
    assert result_data.get("step_id") == "mfa"
    assert _as_dict(result_data.get("errors")).get("base") == "cannot_connect"


async def test_mfa_unknown_error_shows_error(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    hass = await _resolve_hass(hass)
    mock_config_flow_client.async_login.side_effect = nanit_config_flow.NanitMfaRequiredError(
        mfa_token=MOCK_MFA_TOKEN
    )
    mock_config_flow_client.async_verify_mfa.side_effect = Exception("boom")

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "user"},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_MFA_CODE: "000000"},
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.FORM
    assert result_data.get("step_id") == "mfa"
    assert _as_dict(result_data.get("errors")).get("base") == "unknown"


async def test_duplicate_email_aborts(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    hass = await _resolve_hass(hass)
    existing = MockConfigEntry(domain=DOMAIN, unique_id=MOCK_EMAIL)
    existing.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "user"},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )

    assert result.get("type") is FlowResultType.ABORT
    assert result.get("reason") == "already_configured"


async def test_duplicate_email_aborts_before_login(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    """A duplicate add must not burn a login attempt (or an MFA code)."""
    hass = await _resolve_hass(hass)
    existing = MockConfigEntry(domain=DOMAIN, unique_id=MOCK_EMAIL)
    existing.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "user"},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )

    assert result.get("type") is FlowResultType.ABORT
    assert result.get("reason") == "already_configured"
    mock_config_flow_client.async_login.assert_not_called()


async def test_duplicate_legacy_entry_aborts_before_login(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    """A migrated v1 entry with a camera uid as unique_id still blocks
    the duplicate before login, matched via its stored email."""
    hass = await _resolve_hass(hass)
    existing = MockConfigEntry(
        domain=DOMAIN,
        unique_id="N123LEGACYCAM",
        data={CONF_EMAIL: MOCK_EMAIL},
    )
    existing.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "user"},
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )

    assert result.get("type") is FlowResultType.ABORT
    assert result.get("reason") == "already_configured"
    mock_config_flow_client.async_login.assert_not_called()


async def test_reauth_valid_login_success_updates_entry(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ACCESS_TOKEN: "old_access",
            CONF_REFRESH_TOKEN: "old_refresh",
            CONF_STORE_CREDENTIALS: True,
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: "old_password",
        },
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reauth", "entry_id": entry.entry_id},
        data=entry.data,
    )
    assert result.get("type") is FlowResultType.FORM
    assert result.get("step_id") == "reauth_confirm"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )

    assert result.get("type") is FlowResultType.ABORT
    assert result.get("reason") == "reauth_successful"
    assert entry.data[CONF_ACCESS_TOKEN] == MOCK_ACCESS_TOKEN
    assert entry.data[CONF_REFRESH_TOKEN] == MOCK_REFRESH_TOKEN
    assert entry.data[CONF_EMAIL] == MOCK_EMAIL
    assert CONF_PASSWORD not in entry.data
    assert CONF_STORE_CREDENTIALS not in entry.data


async def test_reauth_mfa_success_updates_entry(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ACCESS_TOKEN: "old_access",
            CONF_REFRESH_TOKEN: "old_refresh",
            CONF_STORE_CREDENTIALS: False,
            CONF_EMAIL: MOCK_EMAIL,
        },
    )
    entry.add_to_hass(hass)
    mock_config_flow_client.async_login.side_effect = nanit_config_flow.NanitMfaRequiredError(
        mfa_token=MOCK_MFA_TOKEN
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reauth", "entry_id": entry.entry_id},
        data=entry.data,
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )
    assert result.get("type") is FlowResultType.FORM
    assert result.get("step_id") == "reauth_mfa"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_MFA_CODE: "123456"},
    )

    assert result.get("type") is FlowResultType.ABORT
    assert result.get("reason") == "reauth_successful"
    assert entry.data[CONF_ACCESS_TOKEN] == MOCK_ACCESS_TOKEN
    assert entry.data[CONF_REFRESH_TOKEN] == MOCK_REFRESH_TOKEN
    assert entry.data[CONF_EMAIL] == MOCK_EMAIL
    assert CONF_PASSWORD not in entry.data
    assert CONF_STORE_CREDENTIALS not in entry.data


class _OpaqueTokenCloud:
    """A Nanit cloud that hands out opaque (non-JWT) tokens.

    Each refresh rotates the pair and retires the old refresh token, as
    Nanit does, so an entry stored with a retired pair cannot set up.
    """

    def __init__(self) -> None:
        self.issued = 0
        self.refreshes = 0
        self.reject_next_babies_call = False
        self.access_token, self.refresh_token = self._issue()

    def _issue(self) -> tuple[str, str]:
        self.issued += 1
        return f"opaque-access-{self.issued}", f"opaque-refresh-{self.issued}"

    def _pair(self) -> dict[str, str]:
        return {"access_token": self.access_token, "refresh_token": self.refresh_token}

    async def login(self, email: str, password: str) -> dict[str, str]:
        self.access_token, self.refresh_token = self._issue()
        return self._pair()

    async def login_mfa(
        self, email: str, password: str, mfa_token: str, mfa_code: str
    ) -> dict[str, str]:
        return await self.login(email, password)

    async def refresh(self, access_token: str, refresh_token: str) -> dict[str, str]:
        if refresh_token != self.refresh_token:
            raise nanit_config_flow.NanitAuthError("Refresh token expired")
        self.refreshes += 1
        self.access_token, self.refresh_token = self._issue()
        return self._pair()

    async def babies(self, access_token: str) -> list[Baby]:
        if self.reject_next_babies_call:
            self.reject_next_babies_call = False
            raise nanit_config_flow.NanitAuthError("401")
        if access_token != self.access_token:
            raise nanit_config_flow.NanitAuthError("401")
        return [MOCK_BABY_1]


@pytest.fixture
def opaque_cloud() -> Iterator[_OpaqueTokenCloud]:
    """Run the config flow's real NanitClient against an opaque-token cloud."""
    cloud = _OpaqueTokenCloud()
    with (
        patch.object(NanitRestClient, "async_login", AsyncMock(side_effect=cloud.login)),
        patch.object(NanitRestClient, "async_login_mfa", AsyncMock(side_effect=cloud.login_mfa)),
        patch.object(NanitRestClient, "async_refresh_token", AsyncMock(side_effect=cloud.refresh)),
        patch.object(NanitRestClient, "async_get_babies", AsyncMock(side_effect=cloud.babies)),
        patch("custom_components.nanit.async_setup_entry", return_value=True),
        patch("custom_components.nanit.async_unload_entry", return_value=True),
    ):
        yield cloud


async def test_opaque_tokens_entry_stores_the_live_pair(
    hass: HomeAssistant, opaque_cloud: _OpaqueTokenCloud
) -> None:
    hass = await _resolve_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: MOCK_EMAIL, CONF_PASSWORD: MOCK_PASSWORD}
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.CREATE_ENTRY
    assert result_data["title"] == "Nursery"
    # The title lookup must not spend the login's refresh token.
    assert opaque_cloud.refreshes == 0
    assert result_data["data"][CONF_ACCESS_TOKEN] == opaque_cloud.access_token
    assert result_data["data"][CONF_REFRESH_TOKEN] == opaque_cloud.refresh_token


async def test_opaque_tokens_mfa_entry_stores_the_live_pair(
    hass: HomeAssistant, opaque_cloud: _OpaqueTokenCloud
) -> None:
    hass = await _resolve_hass(hass)
    with patch.object(
        NanitRestClient,
        "async_login",
        AsyncMock(side_effect=nanit_config_flow.NanitMfaRequiredError(mfa_token=MOCK_MFA_TOKEN)),
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: MOCK_EMAIL, CONF_PASSWORD: MOCK_PASSWORD}
        )
    assert result.get("step_id") == "mfa"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_MFA_CODE: "123456"}
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.CREATE_ENTRY
    assert result_data["title"] == "Nursery"  # the MFA step's client did the lookup
    assert opaque_cloud.refreshes == 0
    assert result_data["data"][CONF_ACCESS_TOKEN] == opaque_cloud.access_token
    assert result_data["data"][CONF_REFRESH_TOKEN] == opaque_cloud.refresh_token


async def test_title_lookup_refresh_stores_the_rotated_pair(
    hass: HomeAssistant, opaque_cloud: _OpaqueTokenCloud
) -> None:
    hass = await _resolve_hass(hass)
    opaque_cloud.reject_next_babies_call = True

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: MOCK_EMAIL, CONF_PASSWORD: MOCK_PASSWORD}
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.CREATE_ENTRY
    assert result_data["title"] == "Nursery"
    # The 401 retry rotated the pair: the entry keeps the new one.
    assert opaque_cloud.refreshes == 1
    assert result_data["data"][CONF_ACCESS_TOKEN] == opaque_cloud.access_token
    assert result_data["data"][CONF_REFRESH_TOKEN] == opaque_cloud.refresh_token


async def test_opaque_tokens_reauth_stores_the_live_pair(
    hass: HomeAssistant, opaque_cloud: _OpaqueTokenCloud
) -> None:
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ACCESS_TOKEN: "old_access",
            CONF_REFRESH_TOKEN: "old_refresh",
            CONF_EMAIL: MOCK_EMAIL,
        },
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reauth", "entry_id": entry.entry_id},
        data=entry.data,
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_EMAIL: MOCK_EMAIL, CONF_PASSWORD: MOCK_PASSWORD}
    )

    assert result.get("reason") == "reauth_successful"
    assert opaque_cloud.refreshes == 0
    assert entry.data[CONF_ACCESS_TOKEN] == opaque_cloud.access_token
    assert entry.data[CONF_REFRESH_TOKEN] == opaque_cloud.refresh_token


async def test_reauth_invalid_auth_shows_error(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ACCESS_TOKEN: "old_access",
            CONF_REFRESH_TOKEN: "old_refresh",
            CONF_STORE_CREDENTIALS: True,
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )
    entry.add_to_hass(hass)
    mock_config_flow_client.async_login.side_effect = nanit_config_flow.NanitAuthError(
        "bad credentials"
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reauth", "entry_id": entry.entry_id},
        data=entry.data,
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.FORM
    assert result_data.get("step_id") == "reauth_confirm"
    assert _as_dict(result_data.get("errors")).get("base") == "invalid_auth"


async def test_reauth_connection_error_shows_error(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ACCESS_TOKEN: "old_access",
            CONF_REFRESH_TOKEN: "old_refresh",
            CONF_STORE_CREDENTIALS: True,
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )
    entry.add_to_hass(hass)
    mock_config_flow_client.async_login.side_effect = nanit_config_flow.NanitConnectionError(
        "offline"
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reauth", "entry_id": entry.entry_id},
        data=entry.data,
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.FORM
    assert result_data.get("step_id") == "reauth_confirm"
    assert _as_dict(result_data.get("errors")).get("base") == "cannot_connect"


async def test_reauth_unknown_error_shows_error(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ACCESS_TOKEN: "old_access",
            CONF_REFRESH_TOKEN: "old_refresh",
            CONF_STORE_CREDENTIALS: True,
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )
    entry.add_to_hass(hass)
    mock_config_flow_client.async_login.side_effect = Exception("boom")

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reauth", "entry_id": entry.entry_id},
        data=entry.data,
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.FORM
    assert result_data.get("step_id") == "reauth_confirm"
    assert _as_dict(result_data.get("errors")).get("base") == "unknown"


async def test_reauth_mfa_invalid_code_shows_error(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ACCESS_TOKEN: "old_access",
            CONF_REFRESH_TOKEN: "old_refresh",
            CONF_STORE_CREDENTIALS: True,
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )
    entry.add_to_hass(hass)
    mock_config_flow_client.async_login.side_effect = nanit_config_flow.NanitMfaRequiredError(
        mfa_token=MOCK_MFA_TOKEN
    )
    mock_config_flow_client.async_verify_mfa.side_effect = nanit_config_flow.NanitAuthError(
        "bad mfa"
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reauth", "entry_id": entry.entry_id},
        data=entry.data,
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_MFA_CODE: "000000"},
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.FORM
    assert result_data.get("step_id") == "reauth_mfa"
    assert _as_dict(result_data.get("errors")).get("base") == "invalid_mfa_code"


async def test_reauth_mfa_connection_error_shows_error(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ACCESS_TOKEN: "old_access",
            CONF_REFRESH_TOKEN: "old_refresh",
            CONF_STORE_CREDENTIALS: True,
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )
    entry.add_to_hass(hass)
    mock_config_flow_client.async_login.side_effect = nanit_config_flow.NanitMfaRequiredError(
        mfa_token=MOCK_MFA_TOKEN
    )
    mock_config_flow_client.async_verify_mfa.side_effect = nanit_config_flow.NanitConnectionError(
        "offline"
    )

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reauth", "entry_id": entry.entry_id},
        data=entry.data,
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_EMAIL: MOCK_EMAIL,
            CONF_PASSWORD: MOCK_PASSWORD,
        },
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_MFA_CODE: "000000"},
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.FORM
    assert result_data.get("step_id") == "reauth_mfa"
    assert _as_dict(result_data.get("errors")).get("base") == "cannot_connect"


async def _open_device_options(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    """Open the options flow and pick the device-IP branch of the menu."""
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result.get("type") is FlowResultType.MENU
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "device"}
    )


_BABY_WITH_SPEAKER = Baby(uid="baby_1", name="Nursery", camera_uid="cam_1", speaker_uid="spk_1")
_BABY_2_WITH_SPEAKER = Baby(uid="baby_2", name="Playroom", camera_uid="cam_2", speaker_uid="spk_2")


async def test_options_flow_no_speakers_offers_manual_entry(hass: HomeAssistant) -> None:
    """With no speaker reported by the cloud, the IP branch offers to add one by uid."""
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, options={})
    entry.runtime_data = SimpleNamespace(
        hub=SimpleNamespace(babies=[MOCK_BABY_1], speaker_uid_map={}, unpaired_speakers={})
    )
    entry.add_to_hass(hass)

    result = await _open_device_options(hass, entry)

    assert result.get("type") is FlowResultType.FORM
    assert result.get("step_id") == "manual_speaker"


async def _open_manual_options(hass: HomeAssistant, entry: MockConfigEntry) -> Any:
    result = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "manual_speaker"}
    )


async def test_options_flow_manual_speaker_is_added_with_its_ip(hass: HomeAssistant) -> None:
    """A router's "Nanit-" prefix is dropped from the typed ID."""
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, options={"read_only": True})
    entry.add_to_hass(hass)

    result = await _open_manual_options(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_SPEAKER_UID: " Nanit-L151ABC1234567 ",
            CONF_MANUAL_SPEAKER_NAME: "Nursery",
            CONF_SPEAKER_IP: "192.168.1.72",
        },
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.CREATE_ENTRY
    assert result_data["data"] == {
        "read_only": True,
        CONF_MANUAL_SPEAKERS: {"L151ABC1234567": "Nursery"},
        CONF_SPEAKER_IPS: {"L151ABC1234567": "192.168.1.72"},
    }


async def test_options_flow_manual_speaker_form_starts_empty(hass: HomeAssistant) -> None:
    """Adding a second machine never inherits the first one's name or IP."""
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            CONF_MANUAL_SPEAKERS: {"SPK_M": "Den"},
            CONF_SPEAKER_IPS: {"SPK_M": "192.168.1.5"},
        },
    )
    entry.add_to_hass(hass)

    result = await _open_manual_options(hass, entry)
    for key in _as_dict(result)["data_schema"].schema:
        assert not (key.description or {}).get("suggested_value")
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SPEAKER_UID: "spk_n"}
    )

    result_data = _as_dict(result)
    assert result_data["data"][CONF_MANUAL_SPEAKERS] == {"SPK_M": "Den", "SPK_N": ""}
    assert result_data["data"][CONF_SPEAKER_IPS] == {"SPK_M": "192.168.1.5"}


async def test_options_flow_manual_speaker_rename_keeps_saved_ip(hass: HomeAssistant) -> None:
    """Re-entering an added machine (any case) renames it; an empty IP field keeps its IP."""
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            CONF_MANUAL_SPEAKERS: {"SPK_M": "Den"},
            CONF_SPEAKER_IPS: {"SPK_M": "192.168.1.5"},
        },
    )
    entry.add_to_hass(hass)

    result = await _open_manual_options(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SPEAKER_UID: "spk_m", CONF_MANUAL_SPEAKER_NAME: "Study"}
    )

    result_data = _as_dict(result)
    assert result_data["data"][CONF_MANUAL_SPEAKERS] == {"SPK_M": "Study"}
    assert result_data["data"][CONF_SPEAKER_IPS] == {"SPK_M": "192.168.1.5"}


async def test_options_flow_manual_speaker_reentry_updates_ip(hass: HomeAssistant) -> None:
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, options={CONF_MANUAL_SPEAKERS: {"SPK_M": "Den"}})
    entry.add_to_hass(hass)

    result = await _open_manual_options(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SPEAKER_UID: "spk_m", CONF_SPEAKER_IP: "192.168.1.9"}
    )

    result_data = _as_dict(result)
    assert result_data["data"][CONF_MANUAL_SPEAKERS] == {"SPK_M": "Den"}
    assert result_data["data"][CONF_SPEAKER_IPS] == {"SPK_M": "192.168.1.9"}


@pytest.mark.parametrize(
    ("typed", "error"),
    [("nanit-spk_1", "speaker_already_paired"), ("SPK_9", "speaker_already_found")],
)
async def test_options_flow_manual_speaker_rejects_a_machine_the_cloud_reports(
    hass: HomeAssistant, typed: str, error: str
) -> None:
    """A reported machine is refused, so its IP override set elsewhere survives."""
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, options={CONF_SPEAKER_IPS: {"spk_1": "192.168.1.6"}})
    entry.runtime_data = SimpleNamespace(
        hub=SimpleNamespace(
            babies=[_BABY_WITH_SPEAKER],
            speaker_uid_map={"baby_1": "spk_1"},
            unpaired_speakers={"spk_9": "Living Room"},
        )
    )
    entry.add_to_hass(hass)

    result = await _open_manual_options(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SPEAKER_UID: typed}
    )

    assert result.get("type") is FlowResultType.FORM
    assert _as_dict(result.get("errors")) == {CONF_SPEAKER_UID: error}
    assert entry.options[CONF_SPEAKER_IPS] == {"spk_1": "192.168.1.6"}


async def test_options_flow_hand_added_machine_keeps_its_ip_editable_once_discovered(
    hass: HomeAssistant,
) -> None:
    """A machine added by hand that is now found automatically can still change its IP."""
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={
            CONF_MANUAL_SPEAKERS: {"L151ABC1234567": "Nursery"},
            CONF_SPEAKER_IPS: {"L151ABC1234567": "192.168.1.72"},
        },
    )
    entry.runtime_data = SimpleNamespace(
        hub=SimpleNamespace(
            babies=[], speaker_uid_map={}, unpaired_speakers={"L151ABC1234567": "Nursery"}
        )
    )
    entry.add_to_hass(hass)

    result = await _open_manual_options(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_SPEAKER_UID: "l151abc1234567", CONF_SPEAKER_IP: "192.168.1.80"},
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.CREATE_ENTRY
    assert result_data["data"][CONF_SPEAKER_IPS] == {"L151ABC1234567": "192.168.1.80"}


async def test_options_flow_only_unpaired_machines_keeps_the_found_automatically_message(
    hass: HomeAssistant,
) -> None:
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, options={})
    entry.runtime_data = SimpleNamespace(
        hub=SimpleNamespace(
            babies=[MOCK_BABY_1], speaker_uid_map={}, unpaired_speakers={"spk_9": "Den"}
        )
    )
    entry.add_to_hass(hass)

    result = await _open_device_options(hass, entry)

    assert result.get("type") is FlowResultType.ABORT
    assert result.get("reason") == "no_speakers"


@pytest.mark.parametrize(
    ("user_input", "field", "error"),
    [
        ({CONF_SPEAKER_UID: "../etc"}, CONF_SPEAKER_UID, "invalid_speaker_uid"),
        ({CONF_SPEAKER_UID: "spk_1", CONF_SPEAKER_IP: "nope"}, CONF_SPEAKER_IP, "invalid_ip"),
    ],
)
async def test_options_flow_manual_speaker_rejects_bad_input(
    hass: HomeAssistant, user_input: dict[str, str], field: str, error: str
) -> None:
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, options={})
    entry.add_to_hass(hass)

    result = await _open_manual_options(hass, entry)
    result = await hass.config_entries.options.async_configure(result["flow_id"], user_input)

    assert result.get("type") is FlowResultType.FORM
    assert _as_dict(result.get("errors")) == {field: error}


async def test_options_flow_single_speaker_goes_to_ip_step(hass: HomeAssistant) -> None:
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, options={})
    entry.runtime_data = SimpleNamespace(
        hub=SimpleNamespace(babies=[_BABY_WITH_SPEAKER], speaker_uid_map={"baby_1": "spk_1"})
    )
    entry.add_to_hass(hass)

    result = await _open_device_options(hass, entry)

    assert result.get("type") is FlowResultType.FORM
    assert result.get("step_id") == "camera_ip"
    schema_keys = {str(key) for key in _as_dict(result)["data_schema"].schema}
    assert schema_keys == {CONF_SPEAKER_IP}


async def test_options_flow_ip_step_escapes_markdown_in_the_description(
    hass: HomeAssistant,
) -> None:
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, options={})
    baby = Baby(
        uid="baby_1",
        name="Emma ![x](https://attacker.example/p.png)",
        camera_uid="cam_1",
        speaker_uid="spk_1",
    )
    entry.runtime_data = SimpleNamespace(
        hub=SimpleNamespace(babies=[baby], speaker_uid_map={"baby_1": "spk_1"})
    )
    entry.add_to_hass(hass)

    result = await _open_device_options(hass, entry)

    assert result.get("step_id") == "camera_ip"
    # The title renders as text, the description as Markdown.
    assert _as_dict(result)["description_placeholders"] == {
        "camera_name": "Emma ![x](https://attacker.example/p.png)",
        "camera_name_markdown": r"Emma \!\[x\]\(https\:\/\/attacker\.example\/p\.png\)",
    }


async def test_options_flow_selector_lists_only_babies_with_a_speaker(
    hass: HomeAssistant,
) -> None:
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, options={})
    entry.runtime_data = SimpleNamespace(
        hub=SimpleNamespace(
            babies=[_BABY_WITH_SPEAKER, MOCK_BABY_3, _BABY_2_WITH_SPEAKER],
            speaker_uid_map={"baby_1": "spk_1", "baby_2": "spk_2"},
        )
    )
    entry.add_to_hass(hass)

    result = await _open_device_options(hass, entry)
    assert result.get("type") is FlowResultType.FORM
    assert result.get("step_id") == "device"
    selector = _as_dict(result)["data_schema"].schema["device"]
    assert set(selector.container) == {"baby_1", "baby_2"}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device": "baby_2"}
    )
    assert result.get("step_id") == "camera_ip"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SPEAKER_IP: "192.168.1.26"}
    )
    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.CREATE_ENTRY
    assert result_data["data"][CONF_SPEAKER_IPS] == {"spk_2": "192.168.1.26"}


async def test_options_flow_ip_branch_aborts_when_the_entry_is_not_loaded(
    hass: HomeAssistant,
) -> None:
    """An entry that failed setup or is retrying has no hub, so the IP branch aborts."""
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, options={})
    entry.add_to_hass(hass)

    result = await _open_device_options(hass, entry)

    assert result.get("type") is FlowResultType.ABORT
    assert result.get("reason") == "not_loaded"


async def test_options_flow_ip_step_aborts_when_the_entry_unloads_meanwhile(
    hass: HomeAssistant,
) -> None:
    """The entry unloading between opening the IP form and saving it aborts the flow."""
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, options={})
    entry.runtime_data = SimpleNamespace(
        hub=SimpleNamespace(babies=[_BABY_WITH_SPEAKER], speaker_uid_map={"baby_1": "spk_1"})
    )
    entry.add_to_hass(hass)

    result = await _open_device_options(hass, entry)
    assert result.get("step_id") == "camera_ip"
    del entry.runtime_data
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SPEAKER_IP: "192.168.1.26"}
    )

    assert result.get("type") is FlowResultType.ABORT
    assert result.get("reason") == "not_loaded"
    assert CONF_SPEAKER_IPS not in entry.options


async def test_options_flow_selector_skips_a_camera_only_baby(hass: HomeAssistant) -> None:
    """With one speaker baby among camera-only ones, the selector is skipped."""
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, options={})
    entry.runtime_data = SimpleNamespace(
        hub=SimpleNamespace(
            babies=[MOCK_BABY_3, _BABY_WITH_SPEAKER], speaker_uid_map={"baby_1": "spk_1"}
        )
    )
    entry.add_to_hass(hass)

    result = await _open_device_options(hass, entry)
    assert result.get("step_id") == "camera_ip"


async def test_options_flow_speaker_only_baby_shows_speaker_field_only(
    hass: HomeAssistant,
) -> None:
    """A baby without a camera gets only the speaker IP field, saved by speaker_uid."""
    hass = await _resolve_hass(hass)
    speaker_only_baby = Baby(uid="baby_9", name="Den", camera_uid="", speaker_uid="spk_9")
    entry = MockConfigEntry(domain=DOMAIN, options={})
    entry.runtime_data = SimpleNamespace(
        hub=SimpleNamespace(babies=[speaker_only_baby], speaker_uid_map={"baby_9": "spk_9"})
    )
    entry.add_to_hass(hass)

    result = await _open_device_options(hass, entry)
    assert result.get("type") is FlowResultType.FORM
    assert result.get("step_id") == "camera_ip"
    schema_keys = {str(key) for key in _as_dict(result)["data_schema"].schema}
    assert schema_keys == {CONF_SPEAKER_IP}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_SPEAKER_IP: "192.168.1.40"},
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.CREATE_ENTRY
    assert result_data["data"][CONF_SPEAKER_IPS] == {"spk_9": "192.168.1.40"}
    assert CONF_CAMERA_IPS not in result_data["data"]


async def test_options_flow_speaker_ip_saved_by_speaker_uid_and_legacy_key_dropped(
    hass: HomeAssistant,
) -> None:
    """Saving re-keys the speaker IP by speaker_uid and drops a legacy camera_uid key."""
    hass = await _resolve_hass(hass)
    baby = Baby(uid="baby_1", name="Nursery", camera_uid="cam_1", speaker_uid="spk_1")
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={CONF_SPEAKER_IPS: {"cam_1": "192.168.1.50"}},
    )
    entry.runtime_data = SimpleNamespace(
        hub=SimpleNamespace(babies=[baby], speaker_uid_map={"baby_1": "spk_1"})
    )
    entry.add_to_hass(hass)

    result = await _open_device_options(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_SPEAKER_IP: "192.168.1.51"},
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.CREATE_ENTRY
    assert result_data["data"][CONF_SPEAKER_IPS] == {"spk_1": "192.168.1.51"}


async def test_options_flow_clearing_speaker_ip_also_drops_legacy_key(
    hass: HomeAssistant,
) -> None:
    """Clearing the speaker IP removes both the speaker_uid and legacy keys."""
    hass = await _resolve_hass(hass)
    baby = Baby(uid="baby_1", name="Nursery", camera_uid="cam_1", speaker_uid="spk_1")
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={CONF_SPEAKER_IPS: {"cam_1": "192.168.1.50", "spk_1": "192.168.1.51"}},
    )
    entry.runtime_data = SimpleNamespace(
        hub=SimpleNamespace(babies=[baby], speaker_uid_map={"baby_1": "spk_1"})
    )
    entry.add_to_hass(hass)

    result = await _open_device_options(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_SPEAKER_IP: ""},
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.CREATE_ENTRY
    assert result_data["data"][CONF_SPEAKER_IPS] == {}


async def test_options_flow_unresolved_speaker_leaves_options_alone(
    hass: HomeAssistant,
) -> None:
    """A baby whose speaker can't be resolved gets the manual form and keeps its legacy IP."""
    hass = await _resolve_hass(hass)
    baby = Baby(uid="baby_1", name="Nursery", camera_uid="cam_1", speaker_uid=None)
    entry = MockConfigEntry(
        domain=DOMAIN,
        options={CONF_SPEAKER_IPS: {"cam_1": "192.168.1.90"}},
    )
    entry.runtime_data = SimpleNamespace(
        hub=SimpleNamespace(babies=[baby], speaker_uid_map={}, unpaired_speakers={})
    )
    entry.add_to_hass(hass)

    result = await _open_device_options(hass, entry)

    assert result.get("step_id") == "manual_speaker"
    assert entry.options[CONF_SPEAKER_IPS] == {"cam_1": "192.168.1.90"}


async def test_credentials_duplicate_email_different_case_aborts(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    """Re-adding the account with different email casing must not duplicate."""
    hass = await _resolve_hass(hass)
    existing = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ACCESS_TOKEN: MOCK_ACCESS_TOKEN,
            CONF_REFRESH_TOKEN: MOCK_REFRESH_TOKEN,
            CONF_EMAIL: MOCK_EMAIL,
        },
        unique_id=MOCK_EMAIL,
    )
    existing.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_EMAIL: "  Test@Example.COM ", CONF_PASSWORD: MOCK_PASSWORD},
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.ABORT
    assert result_data.get("reason") == "already_configured"


async def test_credentials_duplicate_of_legacy_mixed_case_unique_id_aborts(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    """Entries created before normalization keep mixed-case unique_ids."""
    hass = await _resolve_hass(hass)
    existing = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ACCESS_TOKEN: MOCK_ACCESS_TOKEN,
            CONF_REFRESH_TOKEN: MOCK_REFRESH_TOKEN,
            CONF_EMAIL: "Test@Example.com",
        },
        unique_id="Test@Example.com",
    )
    existing.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_EMAIL: MOCK_EMAIL, CONF_PASSWORD: MOCK_PASSWORD},
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.ABORT
    assert result_data.get("reason") == "already_configured"


async def test_mfa_rechallenge_adopts_fresh_token(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    """A server re-challenge mid-MFA swaps in the fresh token for the retry.

    NanitMfaRequiredError subclasses NanitAuthError; before the fix the MFA
    handler swallowed the re-challenge as invalid_mfa_code and every retry
    verified against the stale token forever.
    """
    hass = await _resolve_hass(hass)
    mock_config_flow_client.async_login.side_effect = nanit_config_flow.NanitMfaRequiredError(
        mfa_token=MOCK_MFA_TOKEN
    )
    mock_config_flow_client.async_verify_mfa.side_effect = [
        nanit_config_flow.NanitMfaRequiredError(mfa_token="fresh_mfa_token"),
        {"access_token": MOCK_ACCESS_TOKEN, "refresh_token": MOCK_REFRESH_TOKEN},
    ]

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_EMAIL: MOCK_EMAIL, CONF_PASSWORD: MOCK_PASSWORD},
    )
    assert result.get("step_id") == "mfa"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_MFA_CODE: "111111"},
    )
    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.FORM
    assert _as_dict(result_data.get("errors")).get("base") == "invalid_mfa_code"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_MFA_CODE: "222222"},
    )
    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.CREATE_ENTRY

    second_call = mock_config_flow_client.async_verify_mfa.call_args_list[1]
    assert second_call.args[2] == "fresh_mfa_token"


async def test_reauth_entry_without_stored_email_succeeds_and_adopts(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    """Reauth on an entry with no stored email must not KeyError."""
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ACCESS_TOKEN: "old_access",
            CONF_REFRESH_TOKEN: "old_refresh",
        },
        unique_id="cam_legacy",
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reauth", "entry_id": entry.entry_id},
        data=entry.data,
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_EMAIL: MOCK_EMAIL, CONF_PASSWORD: MOCK_PASSWORD},
    )

    assert result.get("type") is FlowResultType.ABORT
    assert result.get("reason") == "reauth_successful"
    assert entry.data[CONF_EMAIL] == MOCK_EMAIL
    assert entry.data[CONF_ACCESS_TOKEN] == MOCK_ACCESS_TOKEN


async def test_reauth_of_loaded_entry_reloads_once_without_report(
    hass: HomeAssistant,
    mock_nanit_client,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """HA reports async_update_reload_and_abort on an entry with an update listener."""
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(
        domain=DOMAIN, data=mock_entry_data_v2(), version=2, minor_version=3, unique_id=MOCK_EMAIL
    )
    entry.add_to_hass(hass)
    with patch.object(
        hass.config_entries, "async_forward_entry_setups", AsyncMock(return_value=True)
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.update_listeners

    with (
        patch("custom_components.nanit.config_flow.NanitClient") as client_cls,
        patch.object(hass.config_entries, "async_reload", AsyncMock(return_value=True)) as reload,
    ):
        client_cls.return_value.async_login = AsyncMock(
            return_value={"access_token": "new_access", "refresh_token": "new_refresh"}
        )
        result = await entry.start_reauth_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_EMAIL: MOCK_EMAIL, CONF_PASSWORD: MOCK_PASSWORD}
        )
        await hass.async_block_till_done()

    assert result.get("type") is FlowResultType.ABORT
    assert result.get("reason") == "reauth_successful"
    assert entry.data[CONF_ACCESS_TOKEN] == "new_access"
    # The update listener ignores a data change, so this is the only reload.
    reload.assert_awaited_once_with(entry.entry_id)
    assert "has an update listener and should use it for scheduling a reload" not in caplog.text
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_options_flow_preserves_unrelated_options(hass: HomeAssistant) -> None:
    """An IP edit must merge into existing options, not replace them."""
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, options={"future_option": "keep-me"})
    entry.runtime_data = SimpleNamespace(
        hub=SimpleNamespace(babies=[_BABY_WITH_SPEAKER], speaker_uid_map={"baby_1": "spk_1"})
    )
    entry.add_to_hass(hass)

    result = await _open_device_options(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_SPEAKER_IP: "192.168.1.42"},
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.CREATE_ENTRY
    assert result_data["data"]["future_option"] == "keep-me"
    assert result_data["data"][CONF_SPEAKER_IPS] == {"spk_1": "192.168.1.42"}


async def test_credentials_duplicate_of_legacy_camera_uid_entry_aborts(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    """A migrated v1 entry can still carry a camera uid as its unique_id.

    Neither unique_id comparison can see it, so the guard must also match
    the entry's stored email.
    """
    hass = await _resolve_hass(hass)
    existing = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ACCESS_TOKEN: MOCK_ACCESS_TOKEN,
            CONF_REFRESH_TOKEN: MOCK_REFRESH_TOKEN,
            CONF_EMAIL: "Test@Example.com",
        },
        unique_id="cam_legacy_uid",
    )
    existing.add_to_hass(hass)

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_EMAIL: MOCK_EMAIL, CONF_PASSWORD: MOCK_PASSWORD},
    )

    result_data = _as_dict(result)
    assert result_data.get("type") is FlowResultType.ABORT
    assert result_data.get("reason") == "already_configured"


def _reauth_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_ACCESS_TOKEN: "old_access",
            CONF_REFRESH_TOKEN: "old_refresh",
            CONF_EMAIL: MOCK_EMAIL,
        },
        unique_id=MOCK_EMAIL,
    )
    entry.add_to_hass(hass)
    return entry


async def test_reauth_with_another_account_aborts_and_keeps_the_tokens(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    """Signing in to a different account must not swap this entry's account."""
    hass = await _resolve_hass(hass)
    entry = _reauth_entry(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reauth", "entry_id": entry.entry_id},
        data=entry.data,
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_EMAIL: "other@example.com", CONF_PASSWORD: MOCK_PASSWORD},
    )

    assert result.get("type") is FlowResultType.ABORT
    assert result.get("reason") == "reauth_email_mismatch"
    assert entry.data[CONF_ACCESS_TOKEN] == "old_access"
    assert entry.data[CONF_REFRESH_TOKEN] == "old_refresh"
    assert entry.data[CONF_EMAIL] == MOCK_EMAIL


async def test_reauth_email_matches_regardless_of_case_and_spaces(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    hass = await _resolve_hass(hass)
    entry = _reauth_entry(hass)

    result = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": "reauth", "entry_id": entry.entry_id},
        data=entry.data,
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_EMAIL: " Test@Example.COM ", CONF_PASSWORD: MOCK_PASSWORD},
    )

    assert result.get("type") is FlowResultType.ABORT
    assert result.get("reason") == "reauth_successful"
    assert entry.data[CONF_ACCESS_TOKEN] == MOCK_ACCESS_TOKEN
    assert entry.data[CONF_EMAIL] == MOCK_EMAIL


async def test_entry_added_during_login_aborts_the_flow(
    hass: HomeAssistant,
    mock_config_flow_client,
) -> None:
    """The duplicate check runs again after login, for a flow that finished meanwhile."""
    hass = await _resolve_hass(hass)
    login_result = mock_config_flow_client.async_login.return_value

    async def login_while_another_flow_finishes(*_args: Any) -> dict[str, str]:
        MockConfigEntry(
            domain=DOMAIN, data={CONF_EMAIL: MOCK_EMAIL}, unique_id="cam_legacy_uid"
        ).add_to_hass(hass)
        return login_result

    mock_config_flow_client.async_login.side_effect = login_while_another_flow_finishes

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_EMAIL: MOCK_EMAIL, CONF_PASSWORD: MOCK_PASSWORD},
    )

    assert result.get("type") is FlowResultType.ABORT
    assert result.get("reason") == "already_configured"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


@pytest.mark.parametrize(
    ("babies", "title"),
    [
        ([MOCK_BABY_1, MOCK_BABY_3], "Nanit (2 cameras)"),
        ([], "Nanit"),
        (RuntimeError("babies unavailable"), "Nanit"),
    ],
)
async def test_entry_title(
    hass: HomeAssistant,
    mock_config_flow_client,
    babies: list[Baby] | Exception,
    title: str,
) -> None:
    hass = await _resolve_hass(hass)
    if isinstance(babies, Exception):
        mock_config_flow_client.async_get_babies.side_effect = babies
    else:
        mock_config_flow_client.async_get_babies.return_value = babies

    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_EMAIL: MOCK_EMAIL, CONF_PASSWORD: MOCK_PASSWORD},
    )

    assert result.get("type") is FlowResultType.CREATE_ENTRY
    assert result.get("title") == title


async def test_options_flow_baby_gone_since_the_selector_aborts(hass: HomeAssistant) -> None:
    """A reload while the dialog is open can drop the baby the user then picks."""
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, options={})
    entry.runtime_data = SimpleNamespace(
        hub=SimpleNamespace(
            babies=[_BABY_WITH_SPEAKER, _BABY_2_WITH_SPEAKER],
            speaker_uid_map={"baby_1": "spk_1", "baby_2": "spk_2"},
        )
    )
    entry.add_to_hass(hass)

    result = await _open_device_options(hass, entry)
    assert result.get("step_id") == "device"
    baby_3 = Baby(uid="baby_3", name="Den", camera_uid="cam_3", speaker_uid="spk_3")
    entry.runtime_data.hub = SimpleNamespace(
        babies=[_BABY_WITH_SPEAKER, baby_3],
        speaker_uid_map={"baby_1": "spk_1", "baby_3": "spk_3"},
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"device": "baby_2"}
    )

    assert result.get("type") is FlowResultType.ABORT
    assert result.get("reason") == "no_speakers"
    assert entry.options == {}


async def test_options_flow_speaker_ip_must_be_an_ip_address(hass: HomeAssistant) -> None:
    hass = await _resolve_hass(hass)
    entry = MockConfigEntry(domain=DOMAIN, options={})
    entry.runtime_data = SimpleNamespace(
        hub=SimpleNamespace(babies=[_BABY_WITH_SPEAKER], speaker_uid_map={"baby_1": "spk_1"})
    )
    entry.add_to_hass(hass)

    result = await _open_device_options(hass, entry)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_SPEAKER_IP: "nursery.local"}
    )

    assert result.get("type") is FlowResultType.FORM
    assert result.get("step_id") == "camera_ip"
    assert _as_dict(result.get("errors")) == {CONF_SPEAKER_IP: "invalid_ip"}
    assert entry.options == {}


def test_config_flow_minor_version_matches_the_latest_migration() -> None:
    """HA only runs async_migrate_entry when this differs from the entry's minor."""
    assert nanit_config_flow.NanitConfigFlow.MINOR_VERSION == 3


def test_options_flow_reasons_are_translated() -> None:
    """Abort and error keys the options flow uses exist under options in both files."""
    base = Path(nanit_config_flow.__file__).parent
    for name in ("strings.json", "translations/en.json"):
        options = json.loads((base / name).read_text())["options"]
        assert "no_speakers" in options["abort"]
        assert "invalid_ip" in options["error"]
        assert "invalid_speaker_uid" in options["error"]
        assert "speaker_already_paired" in options["error"]
        assert "speaker_already_found" in options["error"]


def test_translations_match_strings_byte_for_byte() -> None:
    """translations/en.json is a copy of strings.json and must not drift."""
    base = Path(nanit_config_flow.__file__).parent
    assert (base / "translations" / "en.json").read_bytes() == (base / "strings.json").read_bytes()


def test_every_flow_field_has_a_data_description() -> None:
    """Each field of every config and options flow step is explained under its label."""
    base = Path(nanit_config_flow.__file__).parent
    strings = json.loads((base / "strings.json").read_text(encoding="utf-8"))
    missing = [
        f"{flow}.{step_id}.{field}"
        for flow in ("config", "options")
        for step_id, step in strings[flow]["step"].items()
        for field in step.get("data", {})
        if field not in step.get("data_description", {})
    ]
    assert missing == []


def _texts_in(value: Any) -> Iterator[str]:
    """Every string in a block of a translation file."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _texts_in(item)


def test_no_entity_state_text_holds_a_placeholder() -> None:
    """hassfest refuses a {placeholder} in an entity's state or state attribute texts.

    Placeholders are allowed in an entity's name only.
    """
    base = Path(nanit_config_flow.__file__).parent
    entities = json.loads((base / "strings.json").read_text(encoding="utf-8"))["entity"]
    found = [
        (platform, key, block, text)
        for platform, keys in entities.items()
        for key, entity in keys.items()
        for block in ("state", "state_attributes")
        for text in _texts_in(entity.get(block, {}))
        if re.search(r"\{[^{}]*\}", text)
    ]
    assert found == []
