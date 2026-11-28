"""Tests for the camera restart button."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN
from homeassistant.components.button import ButtonDeviceClass
from homeassistant.const import EntityCategory, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import MockEntityPlatform

from aionanit.exceptions import (
    NanitCameraUnavailable,
    NanitRebootRefused,
    NanitTransportError,
)
from aionanit.models import Baby
from custom_components.nanit import button as button_module
from custom_components.nanit.button import RESTART_COOLDOWN, NanitRestartButton
from custom_components.nanit.const import PLATFORMS, READ_ONLY_PLATFORMS

MONOTONIC = "custom_components.nanit.button.time.monotonic"
NANIT = Path(__file__).resolve().parents[2] / "custom_components" / "nanit"


def _button(uid: str = "cam_1") -> tuple[NanitRestartButton, MagicMock]:
    coordinator = MagicMock()
    coordinator.camera = MagicMock(uid=uid, baby_uid=f"baby_{uid}")
    coordinator.baby = Baby(uid=f"baby_{uid}", name=f"Nursery {uid}", camera_uid=uid)
    coordinator.last_update_success = True
    coordinator.connected = True
    camera = MagicMock(uid=uid)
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


def test_cooldown_is_two_minutes() -> None:
    assert RESTART_COOLDOWN == 120.0


def test_every_error_the_button_raises_is_translated() -> None:
    strings = json.loads((NANIT / "strings.json").read_text())
    english = json.loads((NANIT / "translations" / "en.json").read_text())
    keys = set(re.findall(r'translation_key="(\w+)"', (NANIT / "button.py").read_text()))

    assert keys == {
        "restart_in_progress",
        "restart_unavailable",
        "restart_refused",
        "restart_failed",
    }
    for translations in (strings, english):
        assert translations["entity"]["button"]["restart"]["name"]
        for key in keys:
            assert translations["exceptions"][key]["message"]


async def test_overlapping_presses_restart_once() -> None:
    button, camera = _button()
    gate = asyncio.Event()

    async def slow() -> None:
        await gate.wait()

    camera.async_reboot = AsyncMock(side_effect=slow)
    with patch(MONOTONIC, return_value=1000.0):
        first = asyncio.create_task(button.async_press())
        second = asyncio.create_task(button.async_press())
        await asyncio.sleep(0)
        gate.set()
        results = await asyncio.gather(first, second, return_exceptions=True)

    assert camera.async_reboot.await_count == 1
    assert results[0] is None
    assert isinstance(results[1], HomeAssistantError)
    assert results[1].translation_key == "restart_in_progress"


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
        (NanitTransportError("boom"), "restart_failed"),
    ],
)
async def test_press_that_sent_nothing_raises_and_does_not_start_the_cooldown(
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


async def test_a_refused_restart_still_starts_the_cooldown() -> None:
    """The refusal comes after the restart went out, so a re-press is held off."""
    button, camera = _button()
    camera.async_reboot = AsyncMock(side_effect=NanitRebootRefused(403, "busy"))

    with patch(MONOTONIC, return_value=1000.0), pytest.raises(HomeAssistantError) as err:
        await button.async_press()
    assert err.value.translation_key == "restart_refused"

    camera.async_reboot = AsyncMock()
    with patch(MONOTONIC, return_value=1010.0), pytest.raises(HomeAssistantError) as again:
        await button.async_press()

    assert again.value.translation_key == "restart_in_progress"
    camera.async_reboot.assert_not_awaited()


async def test_a_cancelled_press_still_starts_the_cooldown() -> None:
    """A press cancelled while waiting may have sent the restart already."""
    button, camera = _button()
    camera.async_reboot = AsyncMock(side_effect=asyncio.CancelledError())

    with patch(MONOTONIC, return_value=1000.0), pytest.raises(asyncio.CancelledError):
        await button.async_press()
    camera.async_reboot = AsyncMock()
    with patch(MONOTONIC, return_value=1010.0), pytest.raises(HomeAssistantError) as err:
        await button.async_press()

    assert err.value.translation_key == "restart_in_progress"
    camera.async_reboot.assert_not_awaited()


async def test_one_cameras_restart_does_not_hold_up_anothers(hass: HomeAssistant) -> None:
    assert await async_setup_component(hass, BUTTON_DOMAIN, {})
    platform = MockEntityPlatform(
        hass, domain=BUTTON_DOMAIN, platform_name="nanit", platform=button_module
    )
    first, first_camera = _button("cam_a")
    second, second_camera = _button("cam_b")
    gate = asyncio.Event()
    entered = asyncio.Event()

    async def slow() -> None:
        entered.set()
        await gate.wait()

    first_camera.async_reboot = AsyncMock(side_effect=slow)
    await platform.async_add_entities([first, second])
    pressing = hass.async_create_task(
        hass.services.async_call(
            BUTTON_DOMAIN, "press", {"entity_id": first.entity_id}, blocking=True
        )
    )
    await entered.wait()
    try:
        # Fails rather than hangs if presses were serialized across cameras.
        async with asyncio.timeout(2):
            await hass.services.async_call(
                BUTTON_DOMAIN, "press", {"entity_id": second.entity_id}, blocking=True
            )
    finally:
        gate.set()
        await pressing

    second_camera.async_reboot.assert_awaited_once()
