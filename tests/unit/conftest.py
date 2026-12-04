"""Shared fixtures for Nanit integration tests."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_EMAIL, CONF_PASSWORD
from homeassistant.util import dt as dt_util
from syrupy.assertion import SnapshotAssertion

from aionanit.models import BabiesFetch, Baby
from custom_components.nanit.const import (
    CARE_LOG_SEED_DAYS,
    CONF_BABY_NAME,
    CONF_BABY_UID,
    CONF_CAMERA_IP,
    CONF_CAMERA_UID,
    CONF_REFRESH_TOKEN,
    CONF_STORE_CREDENTIALS,
)
from custom_components.nanit.coordinator import CareLogData, CareLogRequestCoverage

from .harness import HomeAssistantSnapshotExtension

MOCK_EMAIL = "test@example.com"
MOCK_PASSWORD = "secret123"
MOCK_ACCESS_TOKEN = "mock_access_token"
MOCK_REFRESH_TOKEN = "mock_refresh_token"
MOCK_MFA_TOKEN = "mock_mfa_token"

MOCK_BABY_1 = Baby(uid="baby_1", name="Nursery", camera_uid="cam_1")
MOCK_BABY_2 = Baby(uid="baby_2", name="Bedroom", camera_uid="cam_2")
MOCK_BABY_3 = Baby(uid="baby_3", name="Playroom", camera_uid="cam_3")


def mock_entry_data_v2(
    *,
    legacy_stored_password: bool = False,
) -> dict:
    """Entry data in the current (v2.2) shape.

    legacy_stored_password=True produces the pre-2.2 shape with the
    store_credentials flag and a plaintext password, for migration tests.
    """
    data = {
        CONF_ACCESS_TOKEN: MOCK_ACCESS_TOKEN,
        CONF_REFRESH_TOKEN: MOCK_REFRESH_TOKEN,
        CONF_EMAIL: MOCK_EMAIL,
    }
    if legacy_stored_password:
        data[CONF_STORE_CREDENTIALS] = True
        data[CONF_PASSWORD] = MOCK_PASSWORD
    return data


def mock_entry_data_v1() -> dict:
    return {
        CONF_ACCESS_TOKEN: MOCK_ACCESS_TOKEN,
        CONF_REFRESH_TOKEN: MOCK_REFRESH_TOKEN,
        CONF_STORE_CREDENTIALS: True,
        CONF_EMAIL: MOCK_EMAIL,
        CONF_PASSWORD: MOCK_PASSWORD,
        CONF_BABY_UID: MOCK_BABY_1.uid,
        CONF_CAMERA_UID: MOCK_BABY_1.camera_uid,
        CONF_BABY_NAME: MOCK_BABY_1.name,
        CONF_CAMERA_IP: "192.168.1.10",
    }


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    yield


@pytest.fixture
def hass_config_dir(tmp_path: Path) -> str:
    """Give each test's Home Assistant its own config dir.

    The local stream keeps a TLS key there, and pytest-homeassistant would
    otherwise put it in tests/testing_config in the checkout.
    """
    return str(tmp_path)


@pytest.fixture(autouse=True)
def no_ffmpeg_binary():
    """Skip the ffmpeg integration's binary probe, which runs at setup.

    nanit depends on ffmpeg (for stills from the live stream). Without this,
    every entry setup starts an ffmpeg process, and logs an error wherever
    the binary is missing.
    """
    with patch(
        "homeassistant.components.ffmpeg.FFmpegManager.async_get_version",
        AsyncMock(return_value=(None, None)),
    ):
        yield


@pytest.fixture(autouse=True)
def block_nanit_network(monkeypatch):
    """Fail any attempt to resolve a Nanit host. Tests must use in-process fakes.

    A regression that accidentally opens a real socket fails loudly instead of
    poking a real device (which lives in a nursery) or the Nanit cloud.
    """
    import socket

    real_getaddrinfo = socket.getaddrinfo

    def guarded_getaddrinfo(host, *args, **kwargs):
        if isinstance(host, str) and "nanit.com" in host:
            raise AssertionError(
                f"Test tried to reach the real Nanit network ({host}). "
                "Use a fake/in-process server instead."
            )
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)


@pytest.fixture(autouse=True)
def _no_local_stream_receiver(request):
    """Keep the local stream receiver off unless a test opts in.

    Local streaming is on by default, and its receiver binds a real port.
    Tests that exercise it are marked ``local_stream_receiver``.
    """
    if request.node.get_closest_marker("local_stream_receiver"):
        yield
        return
    with patch("custom_components.nanit.async_setup_local_stream", AsyncMock(return_value=None)):
        yield


@pytest.fixture(autouse=True)
def _mock_card_registration():
    """Skip frontend card registration in unit tests."""
    with patch("custom_components.nanit.async_register_card", AsyncMock()):
        yield


@pytest.fixture
def snapshot(snapshot: SnapshotAssertion) -> SnapshotAssertion:
    """Return snapshot assertion fixture with the Home Assistant extension.

    Explicitly override to ensure consistent snapshot directory (``snapshots/``)
    regardless of plugin load order between syrupy and Home Assistant's
    test plugin.
    """
    return snapshot.use_extension(HomeAssistantSnapshotExtension)


@pytest.fixture
def mock_nanit_client():
    """Patch NanitClient and NanitCloudCoordinator for the entire integration."""
    with (
        patch("aionanit.client.NanitClient", autospec=True) as mock_cls,
        patch("custom_components.nanit.hub.NanitCloudCoordinator") as mock_cloud_cls,
        patch("custom_components.nanit.hub.NanitNetworkCoordinator") as mock_net_cls,
        patch("custom_components.nanit.hub.NanitCareLogCoordinator") as mock_care_cls,
    ):
        client = mock_cls.return_value

        mock_tm = MagicMock()
        mock_tm.on_tokens_refreshed.return_value = lambda: None
        mock_tm.async_get_access_token = AsyncMock(return_value=MOCK_ACCESS_TOKEN)
        mock_tm.async_wait_for_refresh = AsyncMock()
        client.token_manager = mock_tm

        client.restore_tokens = MagicMock()
        client.async_get_babies = AsyncMock(return_value=[MOCK_BABY_1])

        # What the hub fetches: the babies async_get_babies fakes, with no
        # row skipped. A test of skipped rows sets this one itself.
        async def get_babies_result() -> BabiesFetch:
            return BabiesFetch(babies=tuple(await client.async_get_babies()), dropped=0)

        client.async_get_babies_result = AsyncMock(side_effect=get_babies_result)
        client.async_get_speaker_candidates = AsyncMock(return_value=[])
        client.async_get_account_speakers = AsyncMock(return_value=[])
        client.async_close = AsyncMock()

        mock_camera = MagicMock()
        mock_camera.uid = MOCK_BABY_1.camera_uid
        mock_camera.baby_uid = MOCK_BABY_1.uid
        mock_camera.connected = True
        mock_camera.state = MagicMock()
        mock_camera.subscribe = MagicMock(return_value=lambda: None)
        mock_camera.async_start = AsyncMock()
        mock_camera.async_stop = AsyncMock()
        client.camera.return_value = mock_camera

        client.rest_client = MagicMock()
        client.rest_client.async_get_events = AsyncMock(return_value=[])

        # The hub's raw /babies read for speaker uids: an account with no speakers.
        babies_resp = MagicMock()
        babies_resp.raise_for_status = MagicMock()
        babies_resp.json = AsyncMock(return_value={"babies": []})
        babies_cm = MagicMock()
        babies_cm.__aenter__ = AsyncMock(return_value=babies_resp)
        babies_cm.__aexit__ = AsyncMock(return_value=False)
        client.rest_client.session.get = MagicMock(return_value=babies_cm)

        mock_cloud_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())
        mock_net_cls.return_value = MagicMock(async_config_entry_first_refresh=AsyncMock())

        # An account without Care Logs: its sensors register disabled. Each
        # coordinator belongs to the baby it was created for, as the real one
        # does, so its sensors land on that baby's camera device. Its data is
        # what a successful fetch with no entries publishes.
        async def through_the_hold(request):
            # Never held: Nanit has refused nothing.
            return await request()

        def care_log_coordinator(_hass, _entry, _hub, baby):
            now = dt_util.utcnow()
            return MagicMock(
                async_config_entry_first_refresh=AsyncMock(),
                async_refresh=AsyncMock(),
                async_shutdown=AsyncMock(),
                async_request=through_the_hold,
                refusals=0,
                refused_for_long=False,
                baby=baby,
                data=CareLogData(
                    latest={},
                    today=(),
                    day_start=dt_util.start_of_local_day(),
                    request_coverage=CareLogRequestCoverage(
                        start=int((now - timedelta(days=CARE_LOG_SEED_DAYS)).timestamp()),
                        end=int((now + timedelta(hours=1)).timestamp()),
                        dropped=0,
                    ),
                ),
            )

        mock_care_cls.side_effect = care_log_coordinator

        yield client


def _baby_coordinator(args: tuple, *, data: object) -> MagicMock:
    baby = next(a for a in args if isinstance(a, Baby))
    return MagicMock(
        async_config_entry_first_refresh=AsyncMock(),
        data=data,
        baby=baby,
        last_update_success=True,
    )


@pytest.fixture
def platform_client(mock_nanit_client):
    """mock_nanit_client for a setup that runs the real entity platforms.

    The cloud and network coordinators belong to their baby and hold what a
    fetch with nothing in it publishes, so their entities can be added.
    """
    with (
        patch(
            "custom_components.nanit.hub.NanitCloudCoordinator",
            side_effect=lambda *a, **_k: _baby_coordinator(a, data=[]),
        ),
        patch(
            "custom_components.nanit.hub.NanitNetworkCoordinator",
            side_effect=lambda *a, **_k: _baby_coordinator(a, data=None),
        ),
    ):
        yield mock_nanit_client


@pytest.fixture
def mock_config_flow_client():
    """Patch NanitClient for config flow tests (different import path)."""
    with (
        patch("custom_components.nanit.config_flow.NanitClient", autospec=True) as mock_cls,
        patch("custom_components.nanit.async_setup_entry", return_value=True),
        patch("custom_components.nanit.async_unload_entry", return_value=True),
    ):
        client = mock_cls.return_value
        client.async_login = AsyncMock(
            return_value={
                "access_token": MOCK_ACCESS_TOKEN,
                "refresh_token": MOCK_REFRESH_TOKEN,
            }
        )
        client.async_verify_mfa = AsyncMock(
            return_value={
                "access_token": MOCK_ACCESS_TOKEN,
                "refresh_token": MOCK_REFRESH_TOKEN,
            }
        )
        client.restore_tokens = MagicMock()
        client.token_manager = MagicMock(
            access_token=MOCK_ACCESS_TOKEN, refresh_token=MOCK_REFRESH_TOKEN
        )
        client.async_get_babies = AsyncMock(return_value=[MOCK_BABY_1])
        client.async_get_speaker_candidates = AsyncMock(return_value=[])
        client.async_get_account_speakers = AsyncMock(return_value=[])
        yield client
