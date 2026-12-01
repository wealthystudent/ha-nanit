"""Fixtures for the end-to-end tests: Home Assistant against a simulated Nanit.

Each test gets a fresh simulated account (``fake_nanit``) holding what
``account`` puts on it, one camera unless a test module overrides that
fixture, and ``nanit_entry`` adds it the way a user does: the config flow
with the password, then the MFA code, then a normal entry setup. The
integration reaches the simulation through the only things these fixtures
swap: the aiohttp session it gets from Home Assistant, and
``websockets.connect``, which the Sound & Light transport uses for its own
relay socket.

The network stays blocked by pytest-homeassistant-custom-component even
under ``socket_enabled``: its guard only lets sockets connect to 127.0.0.1,
fails any DNS lookup, and ``verify_cleanup`` fails a test that tripped it.
``block_nanit_network`` adds nothing to that but a clearer message.
"""

from __future__ import annotations

import logging
import socket
import sys
from collections.abc import AsyncIterator, Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import websockets
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from zeroconf._history import QuestionHistory

from custom_components.nanit import sl_discovery
from custom_components.nanit.aionanit_sl import sound_light
from custom_components.nanit.const import CONF_MFA_CODE, DOMAIN

from .fake_nanit import EMAIL, MFA_CODE, PASSWORD, FakeCamera, FakeNanit
from .helpers import BABY_NAME, BABY_UID, CAMERA_UID

# HA's camera platform imports turbojpeg, a native library the test
# environment does not ship; the unit tests stub it the same way.
_ = sys.modules.setdefault("turbojpeg", MagicMock(TurboJPEG=MagicMock()))


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Load custom_components/nanit."""


@pytest.fixture(autouse=True)
def no_ffmpeg_binary() -> Iterator[None]:
    """Skip the ffmpeg integration's binary probe, which starts a process at setup."""
    with patch(
        "homeassistant.components.ffmpeg.FFmpegManager.async_get_version",
        AsyncMock(return_value=(None, None)),
    ):
        yield


@pytest.fixture(autouse=True)
def no_local_stream_receiver() -> Iterator[None]:
    """Keep the local stream receiver off: it binds a fixed port (not simulated yet)."""
    with patch("custom_components.nanit.async_setup_local_stream", AsyncMock(return_value=None)):
        yield


@pytest.fixture(autouse=True)
def no_speaker_on_the_lan(
    hass: HomeAssistant, mock_async_zeroconf: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Give the speaker's mDNS lookup a network with nothing on it.

    Home Assistant's zeroconf is phcc's mock, with an empty cache and no
    sockets, so ``sl_discovery`` checks the cache, browses, matches nothing
    and returns no address: the transport has no LAN socket to open and stays
    on the relay. The browse polls for about 3 s of real time for answers
    that cannot come; its interval is set to zero, the loop itself unchanged.
    """
    # The browser schedules its queries on the instance's loop, and its first
    # query (20 to 120 ms in, so only a slow browse or a later local
    # reconnect gets there) reads the instance's question history.
    mock_async_zeroconf.zeroconf.loop = hass.loop
    mock_async_zeroconf.zeroconf.question_history = QuestionHistory()
    monkeypatch.setattr(sl_discovery, "_BROWSE_POLL_INTERVAL", 0)


@pytest.fixture(autouse=True)
def quick_speaker_first_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Look for the speaker's first state every 10 ms instead of every 0.5 s.

    Setup polls for it in real time, up to 3 s, so entities don't start out
    unknown. The simulated speaker answers within milliseconds, so the first
    0.5 s poll would only add idle time to every speaker test. The 3 s cap
    stays.

    Setup publishes once, as soon as the speaker's settings arrive, so its
    battery, Wi-Fi and firmware replies may only show after the 30 s poll
    (with a 0.5 s interval too, on a slow relay). Tests check those after
    running the poll.
    """
    monkeypatch.setattr(sound_light, "_INITIAL_STATE_INTERVAL", 0.01)
    monkeypatch.setattr(sound_light, "_INITIAL_STATE_ATTEMPTS", 300)


@pytest.fixture(autouse=True)
def block_nanit_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Name a real lookup of a Nanit host plainly; phcc's guard already blocks it."""
    real_getaddrinfo = socket.getaddrinfo

    def guarded_getaddrinfo(host: object, *args: object, **kwargs: object) -> object:
        if isinstance(host, str) and "nanit.com" in host:
            raise AssertionError(f"Test tried to reach the real Nanit network ({host})")
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", guarded_getaddrinfo)


@pytest.fixture
def expected_errors() -> list[str]:
    """Errors a test expects to be logged, by a part of the message; each must show up."""
    return []


@pytest.fixture(autouse=True)
def no_errors_logged(
    caplog: pytest.LogCaptureFixture, expected_errors: list[str]
) -> Iterator[None]:
    """Fail a test that logs an error, such as an entity that raised while writing its state."""
    yield
    errors = [
        f"{r.name}: {r.getMessage()}"
        for when in ("setup", "call", "teardown")
        for r in caplog.get_records(when)
        if r.levelno >= logging.ERROR
    ]
    unexpected = [e for e in errors if not any(part in e for part in expected_errors)]
    missing = [part for part in expected_errors if not any(part in e for e in errors)]
    assert (unexpected, missing) == ([], [])


# Requests production makes today that the real API refuses, to be fixed on
# their own. Exact, so a fix fails here until its line goes, and a new gap
# fails too. hub._discover_speaker_uids fetches /babies without
# NANIT_API_HEADERS (its 400 is logged at debug), once at setup; it is the
# fallback for when no /babies row names a speaker.
KNOWN_REFUSED = ["GET /babies without nanit-api-version"]


@pytest.fixture
async def fake_nanit(
    tmp_path_factory: pytest.TempPathFactory, socket_enabled: None
) -> AsyncIterator[FakeNanit]:
    """Start an empty simulated account; fail on any request it does not serve."""
    fake = FakeNanit(tmp_path_factory.mktemp("tls"))
    await fake.start()
    with patch.object(websockets, "connect", fake.connect_speaker_relay):
        yield fake
    await fake.close()
    expected = [] if fake.speakers else KNOWN_REFUSED
    unserved = fake.unhandled
    assert unserved == expected, f"requests the simulation did not serve: {unserved}"


@pytest.fixture
def account(fake_nanit: FakeNanit) -> FakeNanit:
    """Put the devices on the simulated account: one camera.

    A test module overrides this fixture for an account with other devices.
    """
    fake_nanit.add_camera(CAMERA_UID, BABY_UID, BABY_NAME)
    return fake_nanit


@pytest.fixture
def camera(account: FakeNanit) -> FakeCamera:
    """Return the simulated camera."""
    return account.cameras[CAMERA_UID]


@pytest.fixture
async def nanit_entry(hass: HomeAssistant, account: FakeNanit) -> AsyncIterator[ConfigEntry]:
    """Add the account through the config flow (password, then MFA) and wait for setup."""
    session = account.client_session()
    try:
        with (
            patch("custom_components.nanit.async_get_clientsession", return_value=session),
            patch(
                "custom_components.nanit.config_flow.async_get_clientsession",
                return_value=session,
            ),
        ):
            result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
            assert result["step_id"] == "credentials"
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {CONF_EMAIL: EMAIL, CONF_PASSWORD: PASSWORD}
            )
            assert result["type"] is FlowResultType.FORM
            assert result["step_id"] == "mfa"
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {CONF_MFA_CODE: MFA_CODE}
            )
            assert result["type"] is FlowResultType.CREATE_ENTRY
            entry = result["result"]
            await hass.async_block_till_done()
            assert entry.state is ConfigEntryState.LOADED

            yield entry

            await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
    finally:
        await session.close()
