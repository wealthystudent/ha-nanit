"""Tests for the camera restart button."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.button import ButtonDeviceClass
from homeassistant.const import EntityCategory, Platform
from homeassistant.exceptions import HomeAssistantError

from aionanit.exceptions import (
    NanitCameraUnavailable,
    NanitRequestRefused,
    NanitTransportError,
)
from aionanit.models import Baby
from custom_components.nanit.button import RESTART_COOLDOWN, NanitRestartButton
from custom_components.nanit.const import PLATFORMS, READ_ONLY_PLATFORMS

MONOTONIC = "custom_components.nanit.button.time.monotonic"


def _button() -> tuple[NanitRestartButton, MagicMock]:
    coordinator = MagicMock()
    coordinator.camera = MagicMock(uid="cam_1", baby_uid="baby_1")
    coordinator.baby = Baby(uid="baby_1", name="Nursery", camera_uid="cam_1")
    camera = MagicMock(uid="cam_1")
    camera.async_reboot = AsyncMock()
    return NanitRestartButton(coordinator, camera), camera


def test_button_describes_a_camera_restart() -> None:
    button, _ = _button()

    assert button.unique_id == "cam_1_restart"
    assert button.device_class == ButtonDeviceClass.RESTART
    assert button.entity_category == EntityCategory.CONFIG
    assert button.translation_key == "restart"


def test_button_platform_is_left_out_in_read_only_mode() -> None:
    assert Platform.BUTTON in PLATFORMS
    assert Platform.BUTTON not in READ_ONLY_PLATFORMS


async def test_press_restarts_the_camera_once() -> None:
    button, camera = _button()

    with patch(MONOTONIC, return_value=1000.0):
        await button.async_press()

    camera.async_reboot.assert_awaited_once_with()


async def test_second_press_within_the_cooldown_is_refused() -> None:
    button, camera = _button()

    with patch(MONOTONIC, return_value=1000.0):
        await button.async_press()
    with (
        patch(MONOTONIC, return_value=1000.0 + RESTART_COOLDOWN - 1),
        pytest.raises(HomeAssistantError) as err,
    ):
        await button.async_press()

    assert err.value.translation_key == "restart_in_progress"
    camera.async_reboot.assert_awaited_once()


async def test_press_after_the_cooldown_restarts_again() -> None:
    button, camera = _button()

    with patch(MONOTONIC, return_value=1000.0):
        await button.async_press()
    with patch(MONOTONIC, return_value=1000.0 + RESTART_COOLDOWN):
        await button.async_press()

    assert camera.async_reboot.await_count == 2


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (NanitCameraUnavailable("not connected"), "restart_unavailable"),
        (NanitRequestRefused("PUT_REBOOT", 403), "restart_refused"),
        (NanitTransportError("boom"), "restart_failed"),
    ],
)
async def test_failed_press_raises_and_does_not_start_the_cooldown(
    error: Exception, key: str
) -> None:
    button, camera = _button()
    camera.async_reboot = AsyncMock(side_effect=[error, None])

    with patch(MONOTONIC, return_value=1000.0), pytest.raises(HomeAssistantError) as err:
        await button.async_press()
    assert err.value.translation_key == key

    with patch(MONOTONIC, return_value=1001.0):
        await button.async_press()
    assert camera.async_reboot.await_count == 2
