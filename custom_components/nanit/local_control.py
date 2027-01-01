"""Direct on-LAN control of a Nanit camera's night light.

Background
----------
The camera is reachable two ways: through Nanit's cloud relay
(``wss://api.nanit.com/focus/cameras/<uid>/user_connect``) and directly on
the LAN (``wss://<camera_ip>:442``). Shared/"viewer" accounts whose remote
control is disabled (``mode=local_only``) have their ``PUT_CONTROL`` writes
silently dropped by the relay, so cloud control of the night light just
times out — while the same account controls the light fine from the app on
the home network.

The app does that over the local socket, authenticating with a short-lived
per-camera "user-connect" token (``uc_token``) minted from the REST API:

    GET {base_url}/focus/cameras/{uid}/uc_token
        Authorization: token <account_access_token>
    -> {"token": "<RS256 JWT>", "expiration": <unix seconds>}

The local socket then accepts ``Authorization: token <uc_token>``. This
module performs exactly that exchange for a single control write, so the
night light works for local-only accounts without the cloud relay. It opens
a short-lived socket per command rather than holding one open, which keeps
it independent of the main (relay) camera connection.
"""

from __future__ import annotations

import asyncio
import ssl
import time
from typing import Any

import aiohttp

from aionanit.proto import (
    Control,
    ControlNightLight,
    MessageType,
    RequestType,
    Settings,
)
from aionanit.ws.protocol import build_request, decode_message

# Local control port and per-command timeouts.
_LOCAL_PORT = 442
_MINT_TIMEOUT = 15.0
_CONNECT_TIMEOUT = 10.0
_REPLY_TIMEOUT = 10.0
# Refresh a cached uc_token this many seconds before its own expiry.
_TOKEN_EXPIRY_MARGIN = 60.0
# The camera allows few concurrent local sockets; a busy slot yields a
# transient 403, so retry the connect a few times with a growing backoff.
_LOCAL_CONNECT_ATTEMPTS = 4
_LOCAL_CONNECT_BACKOFF = 2.0

# Cache minted uc_tokens per camera uid: {uid: (token, expires_at_epoch)}.
_UC_TOKEN_CACHE: dict[str, tuple[str, float]] = {}


def _insecure_ssl_context() -> ssl.SSLContext:
    """TLS context for the camera's self-signed (Nanit CA) local cert.

    The camera presents a cert from Nanit's private CA on its LAN socket;
    there is no public chain to verify and no hostname to match, so this
    context is used only for the on-LAN connection. The cloud relay keeps
    full verification.
    """
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


async def async_mint_uc_token(
    session: aiohttp.ClientSession,
    base_url: str,
    access_token: str,
    camera_uid: str,
    api_headers: dict[str, str] | None = None,
) -> str:
    """Return a usable uc_token for *camera_uid*, minting/refreshing if needed."""
    cached = _UC_TOKEN_CACHE.get(camera_uid)
    now = time.time()
    if cached is not None and now < cached[1] - _TOKEN_EXPIRY_MARGIN:
        return cached[0]

    headers = {**(api_headers or {}), "Authorization": f"token {access_token}"}
    url = f"{base_url}/focus/cameras/{camera_uid}/uc_token"
    try:
        async with session.get(
            url, headers=headers, timeout=aiohttp.ClientTimeout(total=_MINT_TIMEOUT)
        ) as resp:
            if resp.status != 200:
                body = (await resp.text())[:200]
                raise NanitLocalControlError(
                    f"uc_token mint failed for {camera_uid}: HTTP {resp.status} {body}"
                )
            data: dict[str, Any] = await resp.json()
    # aiohttp's total timeout raises builtin TimeoutError, not a ClientError
    # subclass, so both are caught together (see aionanit PR #112).
    except (TimeoutError, aiohttp.ClientError) as err:
        raise NanitLocalControlError(f"uc_token mint for {camera_uid} failed: {err}") from err

    token = data.get("token")
    if not isinstance(token, str) or not token:
        raise NanitLocalControlError(f"uc_token response for {camera_uid} had no token")
    # The response's "expiration" is epoch seconds; fall back to a short TTL.
    expires_at = float(data.get("expiration") or (now + 300.0))
    _UC_TOKEN_CACHE[camera_uid] = (token, expires_at)
    return token


async def _async_send_local(
    session: aiohttp.ClientSession,
    camera_ip: str,
    uc_token: str,
    requests: list[bytes],
) -> None:
    """Open the camera's local socket, send each request, await its reply.

    Uses the shared Home Assistant ``aiohttp.ClientSession`` (per aionanit
    conventions), passing a trust-all TLS context per connection for the
    camera's self-signed cert — the cloud relay on that session keeps full
    verification. The camera allows only a small number of concurrent local
    sockets and answers a new connection with HTTP 403 while a slot is still
    busy (a just-closed socket, the app, or the Home display); that 403 is
    transient, so the connect is retried with a short backoff before giving
    up. Any failure is raised as ``NanitLocalControlError`` so the caller can
    fall back to the cloud relay.
    """
    url = f"wss://{camera_ip}:{_LOCAL_PORT}"
    headers = {"Authorization": f"token {uc_token}"}
    ctx = _insecure_ssl_context()
    for attempt in range(_LOCAL_CONNECT_ATTEMPTS):
        try:
            # Bound only the handshake; the reply wait below is best-effort.
            async with asyncio.timeout(_CONNECT_TIMEOUT):
                ws = await session.ws_connect(url, headers=headers, ssl=ctx, heartbeat=None)
        except aiohttp.WSServerHandshakeError as err:
            if err.status == 401:
                raise NanitLocalControlError(
                    f"Local socket rejected uc_token for {camera_ip} (401)"
                ) from err
            if err.status == 403 and attempt < _LOCAL_CONNECT_ATTEMPTS - 1:
                await asyncio.sleep(_LOCAL_CONNECT_BACKOFF * (attempt + 1))
                continue
            if err.status == 403:
                raise NanitLocalControlError(
                    f"Local socket to {camera_ip} busy (403) after "
                    f"{_LOCAL_CONNECT_ATTEMPTS} attempts"
                ) from err
            raise NanitLocalControlError(
                f"Local socket to {camera_ip} failed: HTTP {err.status}"
            ) from err
        # aiohttp's total timeout raises builtin TimeoutError, not a
        # ClientError subclass, so both are caught together (aionanit PR #112).
        except (TimeoutError, aiohttp.ClientError) as err:
            raise NanitLocalControlError(f"Local socket to {camera_ip} unreachable: {err}") from err

        try:
            for data in requests:
                await ws.send_bytes(data)
                await _async_await_response(ws)
        finally:
            await ws.close()
        return


async def _async_await_response(ws: aiohttp.ClientWebSocketResponse) -> None:
    """Wait for the next protobuf RESPONSE frame (best effort)."""
    try:
        async with asyncio.timeout(_REPLY_TIMEOUT):
            async for msg in ws:
                if msg.type is aiohttp.WSMsgType.BINARY:
                    decoded = decode_message(msg.data)
                    if decoded.type == MessageType.RESPONSE:
                        return
    except TimeoutError:
        # The camera applies the control even when it is slow to echo a
        # response; treat a missing reply as non-fatal rather than failing
        # the HA service call.
        return


async def async_set_night_light(
    session: aiohttp.ClientSession,
    base_url: str,
    access_token: str,
    camera_uid: str,
    camera_ip: str,
    *,
    on: bool,
    brightness_device: int | None = None,
    api_headers: dict[str, str] | None = None,
) -> None:
    """Set the camera night light on/off (and optionally brightness) over the LAN.

    ``brightness_device`` is the camera-scale brightness (not HA's 0-255);
    when given, a PUT_SETTINGS is sent before the PUT_CONTROL, mirroring the
    cloud path in ``light.py``.
    """
    uc_token = await async_mint_uc_token(session, base_url, access_token, camera_uid, api_headers)

    requests: list[bytes] = []
    rid = int(time.monotonic() * 1000) % 2_000_000_000
    if brightness_device is not None:
        requests.append(
            build_request(
                rid,
                RequestType.PUT_SETTINGS,
                settings=Settings(night_light_brightness=brightness_device),
            )
        )
        rid += 1
    requests.append(
        build_request(
            rid,
            RequestType.PUT_CONTROL,
            control=Control(
                night_light=(ControlNightLight.LIGHT_ON if on else ControlNightLight.LIGHT_OFF)
            ),
        )
    )
    await _async_send_local(session, camera_ip, uc_token, requests)


class NanitLocalControlError(Exception):
    """Raised when local control cannot be performed (mint or connect failed)."""
