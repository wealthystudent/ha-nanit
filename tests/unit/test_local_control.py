"""Unit tests for local (LAN) night-light control.

Covers the per-camera uc_token mint + cache, the night-light frames sent over
the camera's local socket, and the retry/raise behaviour when the camera's
local slot is busy (HTTP 403) or the token is rejected (401). aiohttp is
mocked, so these are fast and need no loopback server or real device.
"""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest

from aionanit.proto import ControlNightLight, MessageType, RequestType
from aionanit.ws.protocol import decode_message
from custom_components.nanit import local_control
from custom_components.nanit.local_control import (
    NanitLocalControlError,
    async_mint_uc_token,
    async_set_night_light,
)

BASE = "https://api.nanit.com"
TOKEN = "acct-token"
UID = "N301CAMERATEST"
IP = "192.168.0.7"


@pytest.fixture(autouse=True)
def _clear_token_cache():
    local_control._UC_TOKEN_CACHE.clear()
    yield
    local_control._UC_TOKEN_CACHE.clear()


class _AsyncCM:
    """Minimal async context manager for ``session.get(...)``."""

    def __init__(self, obj):
        self._obj = obj

    async def __aenter__(self):
        return self._obj

    async def __aexit__(self, *args):
        return False


class _FakeResp:
    def __init__(self, status=200, payload=None, text=""):
        self.status = status
        self._payload = payload if payload is not None else {}
        self._text = text

    async def json(self):
        return self._payload

    async def text(self):
        return self._text


class _FakeWS:
    def __init__(self):
        self.sent: list[bytes] = []
        self.closed = False

    async def send_bytes(self, data):
        self.sent.append(data)

    def __aiter__(self):
        return self

    async def __anext__(self):
        # No reply frame: _async_await_response's loop ends at once.
        raise StopAsyncIteration

    async def close(self):
        self.closed = True


class _FakeSession:
    """One stand-in for the shared aiohttp session: both the uc_token GET and
    the local ``ws_connect`` go through it, as the production code now does."""

    def __init__(self, resp, ws=None, connect_exc=None):
        self._resp = resp
        self._ws = ws
        self._connect_exc = connect_exc
        self.get_calls = 0
        self.connects = 0
        self.last_url = None
        self.last_headers = None

    def get(self, url, headers=None, timeout=None):
        self.get_calls += 1
        self.last_url = url
        self.last_headers = headers
        return _AsyncCM(self._resp)

    async def ws_connect(self, *args, **kwargs):
        self.connects += 1
        if self._connect_exc is not None:
            raise self._connect_exc
        return self._ws


def _handshake_error(status: int) -> aiohttp.WSServerHandshakeError:
    return aiohttp.WSServerHandshakeError(MagicMock(), (), status=status, message=f"HTTP {status}")


def _requests_sent(ws: _FakeWS):
    out = []
    for raw in ws.sent:
        msg = decode_message(raw)
        assert msg.type == MessageType.REQUEST
        out.append(msg.request)
    return out


def _token_resp() -> _FakeResp:
    return _FakeResp(payload={"token": "UC", "expiration": time.time() + 3600})


async def test_mint_uc_token_success_and_cache():
    session = _FakeSession(_token_resp())

    tok = await async_mint_uc_token(session, BASE, TOKEN, UID, {"x-nanit-service": "test"})
    assert tok == "UC"
    assert session.last_url == f"{BASE}/focus/cameras/{UID}/uc_token"
    assert session.last_headers["Authorization"] == f"token {TOKEN}"
    assert session.last_headers["x-nanit-service"] == "test"

    # A second call within the token's lifetime is served from cache.
    tok2 = await async_mint_uc_token(session, BASE, TOKEN, UID)
    assert tok2 == "UC"
    assert session.get_calls == 1


async def test_mint_uc_token_http_error_raises():
    session = _FakeSession(_FakeResp(status=403, text="forbidden"))
    with pytest.raises(NanitLocalControlError, match="403"):
        await async_mint_uc_token(session, BASE, TOKEN, UID)
    assert UID not in local_control._UC_TOKEN_CACHE


async def test_set_night_light_sends_put_control():
    ws = _FakeWS()
    session = _FakeSession(_token_resp(), ws=ws)

    await async_set_night_light(session, BASE, TOKEN, UID, IP, on=True)

    reqs = _requests_sent(ws)
    assert [r.type for r in reqs] == [RequestType.PUT_CONTROL]
    assert reqs[0].control.night_light == ControlNightLight.LIGHT_ON
    assert ws.closed


async def test_set_night_light_with_brightness_sends_settings_then_control():
    ws = _FakeWS()
    session = _FakeSession(_token_resp(), ws=ws)

    await async_set_night_light(session, BASE, TOKEN, UID, IP, on=False, brightness_device=42)

    reqs = _requests_sent(ws)
    assert [r.type for r in reqs] == [RequestType.PUT_SETTINGS, RequestType.PUT_CONTROL]
    assert reqs[0].settings.night_light_brightness == 42
    assert reqs[1].control.night_light == ControlNightLight.LIGHT_OFF


async def test_busy_slot_403_retries_then_raises():
    session = _FakeSession(_token_resp(), connect_exc=_handshake_error(403))
    with patch.object(local_control.asyncio, "sleep", AsyncMock()) as sleep_mock:
        with pytest.raises(NanitLocalControlError, match="busy"):
            await async_set_night_light(session, BASE, TOKEN, UID, IP, on=True)

    # Every attempt was made, with a backoff sleep between each.
    assert session.connects == local_control._LOCAL_CONNECT_ATTEMPTS
    assert sleep_mock.await_count == local_control._LOCAL_CONNECT_ATTEMPTS - 1


async def test_rejected_token_401_raises_without_retry():
    session = _FakeSession(_token_resp(), connect_exc=_handshake_error(401))
    with patch.object(local_control.asyncio, "sleep", AsyncMock()):
        with pytest.raises(NanitLocalControlError, match="401"):
            await async_set_night_light(session, BASE, TOKEN, UID, IP, on=True)

    assert session.connects == 1


async def test_local_socket_unreachable_wraps_error():
    session = _FakeSession(_token_resp(), connect_exc=aiohttp.ClientConnectionError("refused"))
    with pytest.raises(NanitLocalControlError, match="unreachable"):
        await async_set_night_light(session, BASE, TOKEN, UID, IP, on=True)
    assert session.connects == 1
