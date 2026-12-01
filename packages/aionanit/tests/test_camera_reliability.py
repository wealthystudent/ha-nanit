from __future__ import annotations

import asyncio
import gc
import logging
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import aiohttp
import pytest

from aionanit.auth import TokenManager
from aionanit.camera import (
    _FRESH_CONNECTION_WINDOW,
    GetStatus,
    NanitCamera,
    RequestType,
    Response,
)
from aionanit.exceptions import (
    NanitCameraUnavailable,
    NanitConnectionError,
    NanitTransportError,
)
from aionanit.models import ConnectionState, TransportKind
from aionanit.proto import Message, MessageType, Playback
from aionanit.rest import NanitRestClient
from aionanit.ws.protocol import decode_message


def _make_camera() -> tuple[NanitCamera, MagicMock]:
    session = MagicMock(spec=aiohttp.ClientSession)
    rest = MagicMock(spec=NanitRestClient)
    token_manager = MagicMock(spec=TokenManager)
    token_manager.async_get_access_token = AsyncMock(return_value="test_token")

    camera = NanitCamera(
        uid="cam_uid_1",
        baby_uid="baby_uid_1",
        token_manager=token_manager,
        rest_client=rest,
        session=session,
        prefer_local=False,
    )
    return camera, token_manager


@pytest.mark.asyncio
async def test_token_refresh_task_started_on_start() -> None:
    camera, token_manager = _make_camera()
    token_manager.expires_in = 3600.0

    camera._transport = MagicMock()
    camera._transport.async_connect_cloud = AsyncMock()
    camera._transport.transport_kind = TransportKind.CLOUD
    camera._transport.connected = True

    camera._async_request_initial_state = AsyncMock()
    camera._async_enable_sensor_push = AsyncMock()
    camera._start_health_check = MagicMock()
    camera._start_sensor_poll = MagicMock()

    await camera.async_start()

    assert camera._token_refresh_task is not None
    assert not camera._token_refresh_task.done()

    camera._cancel_token_refresh()
    camera._cancel_playback_poll()
    camera._cancel_health_check()
    camera._cancel_sensor_poll()


@pytest.mark.asyncio
async def test_token_refresh_task_cancelled_on_stop() -> None:
    camera, token_manager = _make_camera()
    token_manager.expires_in = 3600.0

    camera._transport = MagicMock()
    camera._transport.async_close = AsyncMock()

    camera._start_token_refresh()
    refresh_task = camera._token_refresh_task

    await camera.async_stop()
    await asyncio.sleep(0)

    assert camera._token_refresh_task is None
    assert refresh_task is not None
    assert refresh_task.cancelled()


@pytest.mark.asyncio
async def test_token_refresh_forces_reconnect_before_expiry() -> None:
    camera, token_manager = _make_camera()
    camera._stopped = False
    token_manager.expires_in = 50.0

    camera._transport = MagicMock()
    camera._transport.connected = True

    async def _force_and_stop() -> None:
        camera._stopped = True

    camera._transport.async_force_reconnect = AsyncMock(side_effect=_force_and_stop)

    with patch("aionanit.camera.asyncio.sleep", AsyncMock(return_value=None)):
        await asyncio.wait_for(camera._token_refresh_loop(), timeout=0.1)

    camera._transport.async_force_reconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_token_refresh_skips_reconnect_when_token_already_fresh() -> None:
    """A token refreshed elsewhere while sleeping must not force a reconnect."""
    camera, token_manager = _make_camera()
    camera._stopped = False
    token_manager.expires_in = 3600.0

    camera._transport = MagicMock()
    camera._transport.connected = True
    camera._transport.async_force_reconnect = AsyncMock()

    sleep_calls = 0

    async def _sleep_then_stop(_delay: float) -> None:
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls >= 2:
            camera._stopped = True

    with patch("aionanit.camera.asyncio.sleep", AsyncMock(side_effect=_sleep_then_stop)):
        await asyncio.wait_for(camera._token_refresh_loop(), timeout=0.1)

    camera._transport.async_force_reconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_inline_reconnect_schedules_background_recovery() -> None:
    """When the inline reconnect fails, a transport backoff loop must be
    restored so the camera recovers once the network returns."""
    camera, token_manager = _make_camera()
    camera._stopped = False
    token_manager.expires_in = 3600.0

    transport = MagicMock()
    transport.connected = False
    transport.idle_seconds = 0.0
    transport.transport_kind = TransportKind.CLOUD
    transport.async_connect_cloud = AsyncMock(side_effect=NanitConnectionError("down"))
    transport.schedule_reconnect = MagicMock()
    camera._transport = transport

    with pytest.raises(NanitCameraUnavailable):
        await camera._async_reconnect(force=True)

    transport.schedule_reconnect.assert_called_once()
    camera._cancel_token_refresh()


@pytest.mark.asyncio
async def test_failed_inline_reconnect_keeps_token_refresh_and_local_probe() -> None:
    """Nothing on the background recovery path restarts these loops."""
    camera, token_manager = _make_camera()
    camera._stopped = False
    camera._local_ip = "192.168.1.50"
    token_manager.expires_in = 3600.0

    transport = MagicMock()
    transport.connected = False
    transport.idle_seconds = 0.0
    transport.transport_kind = TransportKind.CLOUD
    transport.async_connect_cloud = AsyncMock(side_effect=NanitConnectionError("down"))
    camera._transport = transport

    camera._start_token_refresh()
    camera._start_local_probe()
    old_refresh = camera._token_refresh_task
    old_probe = camera._local_probe_task

    try:
        with pytest.raises(NanitCameraUnavailable):
            await camera._async_reconnect(force=True)

        assert camera._token_refresh_task is not None
        assert camera._token_refresh_task is not old_refresh
        assert not camera._token_refresh_task.done()
        assert camera._local_probe_task is not None
        assert camera._local_probe_task is not old_probe
        assert not camera._local_probe_task.done()
    finally:
        camera._cancel_token_refresh()
        camera._cancel_local_probe()


@pytest.mark.asyncio
async def test_reconnect_keeps_token_refresh_when_sensor_push_fails() -> None:
    camera, token_manager = _make_camera()
    camera._stopped = False
    token_manager.expires_in = 3600.0

    transport = MagicMock()
    transport.connected = False
    transport.idle_seconds = 0.0
    transport.transport_kind = TransportKind.CLOUD
    transport.async_connect_cloud = AsyncMock()
    camera._transport = transport
    camera._async_enable_sensor_push = AsyncMock(side_effect=NanitCameraUnavailable("gone"))

    try:
        with pytest.raises(NanitCameraUnavailable):
            await camera._async_reconnect(force=True)

        assert camera._token_refresh_task is not None
        assert not camera._token_refresh_task.done()
    finally:
        camera._cancel_token_refresh()


@pytest.mark.asyncio
async def test_reconnect_cut_short_by_stop_starts_no_loops() -> None:
    camera, token_manager = _make_camera()
    camera._stopped = False
    token_manager.expires_in = 3600.0
    connecting = asyncio.Event()

    async def _hang(*_args: object) -> None:
        connecting.set()
        await asyncio.Event().wait()

    transport = MagicMock()
    transport.connected = False
    transport.idle_seconds = 0.0
    transport.transport_kind = TransportKind.CLOUD
    transport.async_connect_cloud = AsyncMock(side_effect=_hang)
    transport.async_close = AsyncMock()
    camera._transport = transport

    reconnect = asyncio.create_task(camera._async_reconnect(force=True))
    await connecting.wait()
    await camera.async_stop()
    with pytest.raises(NanitCameraUnavailable):
        await reconnect

    assert camera._token_refresh_task is None
    assert camera._local_probe_task is None


def _hanging_cloud_camera() -> tuple[NanitCamera, asyncio.Event]:
    """A camera whose socket is down and whose cloud connect never ends."""
    camera, token_manager = _make_camera()
    camera._stopped = False
    token_manager.expires_in = 3600.0
    connecting = asyncio.Event()

    async def _hang(*_args: object) -> None:
        connecting.set()
        await asyncio.Event().wait()

    transport = MagicMock()
    transport.connected = False
    transport.idle_seconds = 0.0
    transport.transport_kind = TransportKind.CLOUD
    transport.async_connect_cloud = AsyncMock(side_effect=_hang)
    transport.async_send = AsyncMock()
    transport.async_close = AsyncMock()
    camera._transport = transport
    return camera, connecting


@pytest.mark.asyncio
async def test_stop_fails_requests_waiting_on_inline_reconnect() -> None:
    """Both the request that started the reconnect and one that joined it."""
    camera, connecting = _hanging_cloud_camera()

    first = asyncio.create_task(camera.async_get_status())
    await connecting.wait()
    second = asyncio.create_task(camera.async_get_settings())
    await asyncio.sleep(0)

    await camera.async_stop()

    with pytest.raises(NanitCameraUnavailable):
        await first
    with pytest.raises(NanitCameraUnavailable):
        await second
    camera._transport.async_send.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelled_caller_waiting_on_inline_reconnect_stays_cancelled() -> None:
    camera, connecting = _hanging_cloud_camera()

    task = asyncio.create_task(camera.async_get_status())
    await connecting.wait()
    task.cancel()
    await camera.async_stop()

    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_stop_fails_request_waiting_for_the_socket_at_once() -> None:
    camera, _ = _make_camera()
    camera._stopped = False
    transport = MagicMock()
    transport.connected = False
    transport.idle_seconds = 0.0
    transport.async_send = AsyncMock()
    transport.async_close = AsyncMock()
    camera._transport = transport
    camera._async_reconnect = AsyncMock()
    camera._connected_event.clear()

    task = asyncio.create_task(camera.async_get_status())
    await asyncio.sleep(0)

    await camera.async_stop()

    with pytest.raises(NanitCameraUnavailable, match="stopped"):
        await asyncio.wait_for(task, 1)
    camera._async_reconnect.assert_not_awaited()
    transport.async_send.assert_not_awaited()


@pytest.mark.asyncio
async def test_stop_fails_in_flight_request_with_camera_unavailable() -> None:
    """A caller nobody cancelled must not see a CancelledError."""
    camera, _ = _make_camera()
    transport = MagicMock()
    transport.connected = True
    transport.idle_seconds = 0.0
    transport.async_send = AsyncMock()
    transport.async_close = AsyncMock()
    camera._transport = transport
    camera._async_reconnect = AsyncMock()

    task = asyncio.create_task(camera.async_get_status())
    await asyncio.sleep(0)
    assert camera._pending.pending_count == 1
    assert camera.stopped is False

    await camera.async_stop()

    assert camera.stopped is True  # callers can tell a stop from a failure
    with pytest.raises(NanitCameraUnavailable):
        await task
    # Final: no retry over a fresh connection.
    camera._async_reconnect.assert_not_awaited()
    transport.async_send.assert_awaited_once()


@pytest.mark.asyncio
async def test_request_skips_another_apps_response_with_our_id() -> None:
    """The relay copies other apps' responses here, and their ids can match ours."""
    camera, _ = _make_camera()
    transport = MagicMock()
    transport.connected = True
    transport.idle_seconds = 0.0
    transport.transport_kind = TransportKind.CLOUD
    camera._transport = transport

    def _frame(resp: Response) -> bytes:
        return Message(type=MessageType.RESPONSE, response=resp).SerializeToString()

    async def _send(data: bytes) -> None:
        req = decode_message(data).request
        loop = asyncio.get_running_loop()
        other = Response(request_id=req.id, request_type=RequestType.GET_STATUS, status_code=200)
        ours = Response(request_id=req.id, request_type=req.type, status_code=200)
        ours.playback.status = Playback.STARTED
        ours.playback.current.filename = "Birds.wav"
        loop.call_soon(camera._on_ws_message, _frame(other))
        loop.call_soon(camera._on_ws_message, _frame(ours))

    transport.async_send = AsyncMock(side_effect=_send)

    playback = await camera.async_get_playback(reconnect_on_failure=False)

    assert playback.playing is True
    assert playback.current_track == "Birds.wav"
    assert camera._pending.pending_count == 0


@pytest.mark.asyncio
async def test_health_check_schedules_recovery_when_disconnected() -> None:
    """The health check acts as a watchdog for a stranded transport."""
    camera, _ = _make_camera()
    camera._stopped = False

    transport = MagicMock()
    transport.connected = False
    transport.schedule_reconnect = MagicMock(side_effect=lambda: setattr(camera, "_stopped", True))
    camera._transport = transport

    with patch("aionanit.camera.asyncio.sleep", AsyncMock(return_value=None)):
        await asyncio.wait_for(camera._health_check_loop(), timeout=0.1)

    transport.schedule_reconnect.assert_called_once()


@pytest.mark.asyncio
async def test_send_request_waits_for_reconnection() -> None:
    camera, _ = _make_camera()

    camera._transport = MagicMock()
    camera._transport.connected = False
    camera._transport.idle_seconds = 0.0

    response = Response(status_code=200)

    async def _fake_send(_: bytes) -> None:
        camera._pending.resolve(1, response)

    camera._transport.async_send = AsyncMock(side_effect=_fake_send)
    camera._async_reconnect = AsyncMock()
    camera._connected_event.clear()

    async def _simulate_reconnect() -> None:
        await asyncio.sleep(0.01)
        camera._transport.connected = True
        camera._connected_event.set()

    reconnect_task = asyncio.create_task(_simulate_reconnect())

    result = await camera._send_request(
        RequestType.GET_STATUS,
        get_status=GetStatus(all=True),
    )
    await reconnect_task

    assert result.status_code == 200
    camera._async_reconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_send_request_timeout_when_not_reconnecting() -> None:
    camera, _ = _make_camera()

    camera._transport = MagicMock()
    camera._transport.connected = False
    camera._transport.idle_seconds = 0.0
    camera._transport.async_send = AsyncMock()
    camera._connected_event.clear()
    camera._connected_event.wait = AsyncMock(side_effect=TimeoutError)
    camera._async_reconnect = AsyncMock(side_effect=NanitTransportError("reconnect failed"))

    with pytest.raises(NanitTransportError, match="reconnect failed"):
        await camera._send_request(
            RequestType.GET_STATUS,
            get_status=GetStatus(all=True),
        )

    camera._async_reconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_reconnect_skips_when_lock_already_held() -> None:
    """Reentrant _async_reconnect returns immediately instead of deadlocking."""
    camera, _ = _make_camera()

    await camera._reconnect_lock.acquire()
    try:
        await asyncio.wait_for(camera._async_reconnect(), timeout=1.0)
    finally:
        camera._reconnect_lock.release()


@pytest.mark.asyncio
async def test_concurrent_reconnect_callers_await_one_shared_result() -> None:
    """Concurrent recovery callers must not continue before reconnect completes."""
    camera, token_manager = _make_camera()
    camera._stopped = False
    token_manager.expires_in = 3600.0
    gate = asyncio.Event()

    transport = MagicMock()
    transport.connected = False
    transport.idle_seconds = 999.0
    transport.transport_kind = TransportKind.CLOUD

    async def _wait_for_gate(*_args: object) -> None:
        await gate.wait()

    transport.async_connect_cloud = AsyncMock(side_effect=_wait_for_gate)
    camera._transport = transport
    camera._async_enable_sensor_push = AsyncMock()

    first = asyncio.create_task(camera._async_reconnect(force=True))
    await asyncio.sleep(0)
    second = asyncio.create_task(camera._async_reconnect(force=True))
    await asyncio.sleep(0)

    first_was_waiting = not first.done()
    second_was_waiting = not second.done()
    connect_count_while_blocked = transport.async_connect_cloud.await_count

    gate.set()
    await asyncio.gather(first, second)

    camera._cancel_token_refresh()
    camera._cancel_sensor_poll()
    camera._cancel_playback_poll()

    assert first_was_waiting
    assert second_was_waiting
    assert connect_count_while_blocked == 1
    assert transport.async_connect_cloud.await_count == 1


@pytest.mark.asyncio
async def test_reconnect_completes_with_unresponsive_camera() -> None:
    """_async_reconnect must not deadlock when the camera never responds.

    Regression for issue #80: an offline camera whose cloud relay accepts
    the WebSocket but never answers protobuf requests caused a reentrant
    lock acquire via _async_enable_sensor_push → _send_request → timeout
    → _async_reconnect.
    """
    camera, _ = _make_camera()
    camera._stopped = False

    transport = MagicMock()
    transport.connected = True
    type(transport).idle_seconds = PropertyMock(
        return_value=_FRESH_CONNECTION_WINDOW + 1.0,
    )
    transport.transport_kind = TransportKind.CLOUD
    transport.async_connect_cloud = AsyncMock()
    transport.async_send = AsyncMock()
    transport.async_close = AsyncMock()
    camera._transport = transport

    _orig = camera._send_request

    async def _fast_send(request_type, timeout=0.05, **kw):
        return await _orig(request_type, timeout=timeout, **kw)

    camera._send_request = _fast_send

    await asyncio.wait_for(camera._async_reconnect(), timeout=5.0)

    # Clean up background tasks spawned during reconnect.
    camera._cancel_token_refresh()
    camera._cancel_health_check()
    camera._cancel_sensor_poll()
    camera._cancel_playback_poll()
    camera._cancel_local_probe()


@pytest.mark.asyncio
async def test_token_refresh_refreshes_with_headroom_then_reconnects_once() -> None:
    """The pre-emptive loop refreshes the token FIRST, then reconnects once.

    Relying on the reconnect's own token fetch (min_ttl=60) reconnected with
    the old token, churning a reconnect per minute and pushing the real
    refresh into the final minute before expiry.
    """
    camera, token_manager = _make_camera()
    camera._stopped = False
    token_manager.expires_in = 50.0
    camera._transport = MagicMock()
    camera._transport.connected = True

    order: list[str] = []

    async def _record_refresh(min_ttl: float = 60.0) -> str:
        order.append(f"refresh:{min_ttl}")
        return "tok"

    token_manager.async_get_access_token = AsyncMock(side_effect=_record_refresh)

    async def _force_and_stop() -> None:
        order.append("reconnect")
        camera._stopped = True

    camera._transport.async_force_reconnect = AsyncMock(side_effect=_force_and_stop)

    with patch("aionanit.camera.asyncio.sleep", AsyncMock(return_value=None)):
        await asyncio.wait_for(camera._token_refresh_loop(), timeout=0.1)

    assert order == ["refresh:360.0", "reconnect"]


@pytest.mark.asyncio
async def test_token_refresh_transient_failure_retries_without_reconnect() -> None:
    """A transient refresh failure retries shortly and never bounces the socket."""
    camera, token_manager = _make_camera()
    camera._stopped = False
    token_manager.expires_in = 50.0
    camera._transport = MagicMock()
    camera._transport.connected = True
    camera._transport.async_force_reconnect = AsyncMock()

    calls = 0

    async def _fail_then_stop(min_ttl: float = 60.0) -> str:
        nonlocal calls
        calls += 1
        if calls >= 2:
            camera._stopped = True
        raise NanitConnectionError("dns down")

    token_manager.async_get_access_token = AsyncMock(side_effect=_fail_then_stop)

    with patch("aionanit.camera.asyncio.sleep", AsyncMock(return_value=None)):
        await asyncio.wait_for(camera._token_refresh_loop(), timeout=0.1)

    camera._transport.async_force_reconnect.assert_not_awaited()
    assert calls >= 2


@pytest.mark.asyncio
async def test_token_refresh_auth_rejection_stops_loop() -> None:
    """A genuine rejection ends the loop; consumer paths surface the reauth."""
    from aionanit.exceptions import NanitAuthError

    camera, token_manager = _make_camera()
    camera._stopped = False
    token_manager.expires_in = 50.0
    camera._transport = MagicMock()
    camera._transport.connected = True
    camera._transport.async_force_reconnect = AsyncMock()

    token_manager.async_get_access_token = AsyncMock(side_effect=NanitAuthError("rejected"))

    with patch("aionanit.camera.asyncio.sleep", AsyncMock(return_value=None)):
        await asyncio.wait_for(camera._token_refresh_loop(), timeout=0.1)

    camera._transport.async_force_reconnect.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_reinit_is_finished_by_health_check() -> None:
    """A re-init that failed while the socket stayed up must be retried.

    The failure log promises "retrying on next health check"; without the
    retry, sensor push stays disabled until the next actual drop and
    motion/sound degrade to the slow poll.
    """
    camera, _ = _make_camera()
    camera._async_request_initial_state = AsyncMock(
        side_effect=[NanitCameraUnavailable("busy"), None]
    )
    camera._async_enable_sensor_push = AsyncMock(
        side_effect=lambda: setattr(camera, "_stopped", True)
    )

    await camera._async_on_reconnected()
    assert camera._session_init_pending is True
    camera._async_enable_sensor_push.assert_not_awaited()

    camera._stopped = False
    transport = MagicMock()
    transport.connected = True
    camera._transport = transport
    camera.async_get_status = AsyncMock()

    sleep_count = 0

    async def _bounded_sleep(_delay: float) -> None:
        # Escape hatch: if the loop ever iterates more than a few times
        # (e.g. the re-init branch is missing), end it instead of
        # spinning, so a regression fails the assertions rather than
        # hanging the suite.
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count > 3:
            camera._stopped = True

    with patch("aionanit.camera.asyncio.sleep", _bounded_sleep):
        await asyncio.wait_for(camera._health_check_loop(), timeout=5)

    assert camera._session_init_pending is False
    assert camera._async_request_initial_state.await_count == 2
    camera._async_enable_sensor_push.assert_awaited_once()


@pytest.mark.asyncio
async def test_successful_reinit_clears_pending() -> None:
    camera, _ = _make_camera()
    camera._async_request_initial_state = AsyncMock()
    camera._async_enable_sensor_push = AsyncMock()

    await camera._async_on_reconnected()

    assert camera._session_init_pending is False


@pytest.mark.asyncio
async def test_health_check_skips_reinit_while_task_in_flight() -> None:
    """The health check must not double-run a re-init already running."""
    camera, _ = _make_camera()
    camera._stopped = False
    camera._session_init_pending = True
    transport = MagicMock()
    transport.connected = True
    camera._transport = transport

    started = asyncio.Event()

    async def _slow_reinit() -> None:
        started.set()
        await asyncio.Event().wait()

    camera._reconnected_task = asyncio.get_running_loop().create_task(_slow_reinit())
    await started.wait()

    camera._async_on_reconnected = AsyncMock()
    camera.async_get_status = AsyncMock(side_effect=lambda: setattr(camera, "_stopped", True))

    sleep_count = 0

    async def _bounded_sleep(_delay: float) -> None:
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count > 3:
            camera._stopped = True

    try:
        with patch("aionanit.camera.asyncio.sleep", _bounded_sleep):
            await asyncio.wait_for(camera._health_check_loop(), timeout=5)

        camera._async_on_reconnected.assert_not_awaited()
    finally:
        camera._reconnected_task.cancel()


@pytest.mark.asyncio
async def test_reconnect_reinit_failure_is_contained() -> None:
    """_async_on_reconnected must not leak exceptions out of its task.

    A request inside re-init can trigger a failed nested reconnect and
    raise NanitCameraUnavailable; before the fix that escaped the task as
    an "exception was never retrieved" traceback and aborted the re-init.
    """
    camera, _ = _make_camera()
    camera._async_request_initial_state = AsyncMock(
        side_effect=NanitCameraUnavailable("camera stopped")
    )
    camera._async_enable_sensor_push = AsyncMock()

    await camera._async_on_reconnected()

    camera._async_enable_sensor_push.assert_not_awaited()


def _probing_camera(
    probe_error: BaseException | None = None,
) -> tuple[NanitCamera, MagicMock, MagicMock]:
    """A cloud-connected camera with a local IP, ready for _local_probe_loop.

    Returns the camera, its main transport and the temporary probe transport.
    """
    camera, _ = _make_camera()
    camera._stopped = False
    camera._local_ip = "192.168.1.50"
    camera._pending = MagicMock()

    transport = MagicMock()
    transport.transport_kind = TransportKind.CLOUD
    transport.async_connect_local = AsyncMock()
    transport.async_connect_cloud = AsyncMock()
    camera._transport = transport
    camera._async_request_initial_state = AsyncMock()
    camera._async_enable_sensor_push = AsyncMock()

    probe = MagicMock()
    probe.async_connect_local = AsyncMock(side_effect=probe_error)
    probe.async_close = AsyncMock()
    return camera, transport, probe


async def _run_probe_loop(camera: NanitCamera, probe: MagicMock, *, ticks: int) -> int:
    """Run the probe loop for at most `ticks` probe intervals; return the sleeps."""
    sleeps = 0

    async def _tick(_delay: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps > ticks:
            camera._stopped = True

    with (
        patch("aionanit.camera.asyncio.sleep", AsyncMock(side_effect=_tick)),
        patch("aionanit.camera.WsTransport", MagicMock(return_value=probe)),
    ):
        await asyncio.wait_for(camera._local_probe_loop(), timeout=1.0)
    return sleeps


@pytest.mark.asyncio
async def test_local_probe_promotes_to_local_and_stops() -> None:
    camera, transport, probe = _probing_camera()

    sleeps = await _run_probe_loop(camera, probe, ticks=3)

    assert sleeps == 1  # stopped probing once on local
    probe.async_connect_local.assert_awaited_once_with("192.168.1.50", "test_token")
    probe.async_close.assert_awaited_once()
    (err,), _ = camera._pending.cancel_all.call_args
    assert isinstance(err, NanitTransportError)
    transport.async_connect_local.assert_awaited_once_with("192.168.1.50", "test_token")
    transport.async_connect_cloud.assert_not_awaited()
    camera._async_request_initial_state.assert_awaited_once()
    camera._async_enable_sensor_push.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "probe_error",
    [NanitConnectionError("refused"), NanitTransportError("reset"), TimeoutError()],
)
async def test_local_probe_failure_stays_on_cloud(probe_error: BaseException) -> None:
    camera, transport, probe = _probing_camera(probe_error)

    sleeps = await _run_probe_loop(camera, probe, ticks=2)

    assert sleeps == 3  # kept probing every interval
    assert probe.async_connect_local.await_count == 2
    assert probe.async_close.await_count == 2
    camera._pending.cancel_all.assert_not_called()
    transport.async_connect_local.assert_not_awaited()
    transport.async_connect_cloud.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_local_promotion_restores_cloud() -> None:
    camera, transport, probe = _probing_camera()
    transport.async_connect_local.side_effect = NanitConnectionError("403")

    sleeps = await _run_probe_loop(camera, probe, ticks=1)

    assert sleeps == 2  # still probing after the restore
    transport.async_connect_cloud.assert_awaited_once_with("cam_uid_1", "test_token")
    camera._async_enable_sensor_push.assert_awaited_once()
    camera._async_request_initial_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_probe_loop_survives_failed_cloud_restore() -> None:
    """Local promotion and the cloud restore both fail: the loop keeps going.

    The transport is left down here; the health check watchdog brings it
    back (test_health_check_schedules_recovery_when_disconnected).
    """
    camera, transport, probe = _probing_camera()
    transport.async_connect_local.side_effect = NanitConnectionError("403")
    transport.async_connect_cloud.side_effect = NanitConnectionError("cloud down")

    sleeps = await _run_probe_loop(camera, probe, ticks=2)

    assert sleeps == 3
    assert transport.async_connect_cloud.await_count == 2
    camera._async_enable_sensor_push.assert_not_awaited()


@pytest.mark.asyncio
async def test_local_probe_stops_when_already_local() -> None:
    camera, transport, probe = _probing_camera()
    transport.transport_kind = TransportKind.LOCAL

    sleeps = await _run_probe_loop(camera, probe, ticks=3)

    assert sleeps == 1
    probe.async_connect_local.assert_not_awaited()


class _AcceptThenCloseTransport:
    """A transport whose own loop is reconnecting, as with a peer that
    accepts each socket and drops it. ``open`` is the loop's next socket,
    and it drops at the first send while ``drops`` lasts."""

    def __init__(self, camera: NanitCamera, drops: int = 1_000) -> None:
        self._camera = camera
        self.drops = drops
        self.connected = False
        self.reconnecting = True
        self.idle_seconds = 0.0
        self.transport_kind = TransportKind.CLOUD
        self.async_connect_cloud = AsyncMock()
        self.async_connect_local = AsyncMock()
        self.async_close = AsyncMock()
        self.schedule_reconnect = MagicMock()
        self.sent: list[bytes] = []

    def drop(self) -> None:
        self.connected = False
        self._camera._on_connection_change(ConnectionState.RECONNECTING, TransportKind.CLOUD, None)

    def open(self) -> None:
        self.connected = True
        self._camera._on_connection_change(ConnectionState.CONNECTED, TransportKind.CLOUD, None)

    async def async_send(self, data: bytes) -> None:
        self.sent.append(data)
        if self.drops > 0:
            self.drops -= 1
            self.drop()
            return
        req = decode_message(data).request
        resp = Response(request_id=req.id, request_type=req.type, status_code=200)
        asyncio.get_running_loop().call_soon(
            self._camera._on_ws_message,
            Message(type=MessageType.RESPONSE, response=resp).SerializeToString(),
        )


@pytest.mark.asyncio
async def test_reinit_waits_for_the_transport_loop_instead_of_connecting_inline() -> None:
    """An inline connect would cut the loop's backoff short, and the re-init
    after each connect would do it again, once per peer round trip."""
    camera, token_manager = _make_camera()
    camera._stopped = False
    token_manager.expires_in = 3600.0
    transport = _AcceptThenCloseTransport(camera)
    camera._transport = transport

    transport.drop()  # the healthy socket drops
    try:
        for _ in range(3):
            transport.open()  # the loop's next socket: a re-init starts
            for _ in range(20):
                await asyncio.sleep(0)
            # Its GET_STATUS was lost in the next drop, and it waits on the loop.
            assert camera._reconnected_task is not None
            assert not camera._reconnected_task.done()

        transport.async_connect_cloud.assert_not_awaited()
        transport.async_connect_local.assert_not_awaited()
        assert len(transport.sent) == 3
    finally:
        await camera.async_stop()


@pytest.mark.asyncio
async def test_request_lost_in_a_drop_is_retried_once_the_loop_reconnects() -> None:
    camera, _ = _make_camera()
    camera._stopped = False
    transport = _AcceptThenCloseTransport(camera, drops=1)
    transport.connected = True
    camera._transport = transport
    camera._async_on_reconnected = AsyncMock()

    task = asyncio.create_task(camera._send_request(RequestType.GET_STATUS))
    for _ in range(20):
        await asyncio.sleep(0)
    assert not task.done()

    transport.open()
    response = await asyncio.wait_for(task, timeout=1)

    assert response.status_code == 200
    assert len(transport.sent) == 2
    transport.async_connect_cloud.assert_not_awaited()
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_inline_reconnect_error_is_retrieved_when_its_caller_is_cancelled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The re-init that started it is cancelled by the next CONNECTED."""
    caplog.set_level(logging.DEBUG, logger="aionanit.camera")
    loop = asyncio.get_running_loop()
    unhandled: list[str] = []
    old_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: unhandled.append(str(ctx.get("message"))))

    camera, token_manager = _make_camera()
    camera._stopped = False
    token_manager.expires_in = 3600.0
    release = asyncio.Event()

    async def _fail(*_args: object) -> None:
        await release.wait()
        raise NanitConnectionError("down")

    transport = MagicMock()
    transport.connected = False
    transport.idle_seconds = 0.0
    transport.transport_kind = TransportKind.CLOUD
    transport.async_connect_cloud = AsyncMock(side_effect=_fail)
    camera._transport = transport

    try:
        caller = asyncio.create_task(camera._async_reconnect(force=True))
        await asyncio.sleep(0)
        inline = camera._inline_reconnect_task
        assert inline is not None
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller

        release.set()
        await asyncio.wait((inline,))
        assert not inline.cancelled()
        # Drop every reference, as when the next reconnect replaces it.
        camera._inline_reconnect_task = None
        del inline, caller
        gc.collect()
        await asyncio.sleep(0)
    finally:
        camera._cancel_token_refresh()
        loop.set_exception_handler(old_handler)

    assert not [m for m in unhandled if "never retrieved" in m]
    assert "Inline reconnect of camera cam_uid_1 failed" in caplog.text


@pytest.mark.asyncio
async def test_connected_after_stop_starts_no_reinit() -> None:
    camera, _ = _make_camera()
    transport = MagicMock()
    transport.async_close = AsyncMock()
    camera._transport = transport
    camera._on_connection_change(ConnectionState.RECONNECTING, TransportKind.CLOUD, None)
    await camera.async_stop()

    camera._on_connection_change(ConnectionState.CONNECTED, TransportKind.CLOUD, None)

    assert camera._reconnected_task is None
