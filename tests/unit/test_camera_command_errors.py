"""Tests for the errors camera commands raise."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

_ = sys.modules.setdefault("turbojpeg", MagicMock(TurboJPEG=MagicMock()))

from aionanit.exceptions import (
    NanitCameraUnavailable,
    NanitError,
    NanitRequestTimeout,
    NanitTransportError,
)
from aionanit.models import NightLightState
from custom_components.nanit.camera import NanitCameraEntity
from custom_components.nanit.light import NanitNightLight
from custom_components.nanit.media_player import NanitMediaPlayer
from custom_components.nanit.switch import SWITCHES, NanitSwitch

from .test_entities import _camera_state, _disable_state_writes, _push_coordinator

NANIT = Path(__file__).resolve().parents[2] / "custom_components" / "nanit"

# A command builds its entity and returns the call to make, and a check that
# the entity's optimistic state was put back after the call failed.
Built = tuple[Callable[[], Coroutine[Any, Any, None]], Callable[[], bool]]
Command = Callable[[HomeAssistant, MagicMock], Built]


def _camera(error: Exception) -> MagicMock:
    camera = MagicMock(uid="cam_1")
    camera.async_set_settings = AsyncMock(side_effect=error)
    camera.async_set_control = AsyncMock(side_effect=error)
    camera.async_start_playback = AsyncMock(side_effect=error)
    camera.async_stop_playback = AsyncMock(side_effect=error)
    camera.async_stop_streaming = AsyncMock()
    return camera


def _switch(sleep_mode: bool, camera: MagicMock) -> NanitSwitch:
    coordinator = _push_coordinator(_camera_state(sleep_mode=sleep_mode))
    entity = NanitSwitch(coordinator, camera, SWITCHES[0])
    _disable_state_writes(entity)
    return entity


def _switch_on(hass: HomeAssistant, camera: MagicMock) -> Built:
    entity = _switch(True, camera)
    return entity.async_turn_on, lambda: entity.is_on is False and entity._command_state is None


def _switch_off(hass: HomeAssistant, camera: MagicMock) -> Built:
    entity = _switch(False, camera)
    return entity.async_turn_off, lambda: entity.is_on is True and entity._command_state is None


def _night_light(night_light: NightLightState, camera: MagicMock) -> NanitNightLight:
    entity = NanitNightLight(_push_coordinator(_camera_state(night_light=night_light)), camera)
    _disable_state_writes(entity)
    return entity


def _night_light_on(hass: HomeAssistant, camera: MagicMock) -> Built:
    entity = _night_light(NightLightState.OFF, camera)
    return entity.async_turn_on, lambda: entity.is_on is False and entity._command_is_on is None


def _night_light_off(hass: HomeAssistant, camera: MagicMock) -> Built:
    entity = _night_light(NightLightState.ON, camera)
    return entity.async_turn_off, lambda: entity.is_on is True and entity._command_is_on is None


def _player(camera: MagicMock) -> NanitMediaPlayer:
    entity = NanitMediaPlayer(_push_coordinator(_camera_state()), camera)
    _disable_state_writes(entity)
    return entity


def _play(hass: HomeAssistant, camera: MagicMock) -> Built:
    entity = _player(camera)
    return entity.async_media_play, lambda: entity._command_playing is None


def _stop(hass: HomeAssistant, camera: MagicMock) -> Built:
    entity = _player(camera)
    return entity.async_media_stop, lambda: entity._command_playing is None


def _select_source(hass: HomeAssistant, camera: MagicMock) -> Built:
    entity = _player(camera)

    async def call() -> None:
        await entity.async_select_source("Birds.wav")

    return call, lambda: entity._command_playing is None and entity._command_track is None


def _volume(hass: HomeAssistant, camera: MagicMock) -> Built:
    entity = _player(camera)

    async def call() -> None:
        await entity.async_set_volume_level(0.4)

    return call, lambda: True


def _camera_entity(hass: HomeAssistant, sleep_mode: bool, camera: MagicMock) -> NanitCameraEntity:
    entity = NanitCameraEntity(_push_coordinator(_camera_state(sleep_mode=sleep_mode)), camera)
    entity.hass = hass
    return entity


def _camera_on(hass: HomeAssistant, camera: MagicMock) -> Built:
    return _camera_entity(hass, True, camera).async_turn_on, lambda: True


def _camera_off(hass: HomeAssistant, camera: MagicMock) -> Built:
    return _camera_entity(hass, False, camera).async_turn_off, lambda: True


COMMANDS: list[Command] = [
    _switch_on,
    _switch_off,
    _night_light_on,
    _night_light_off,
    _play,
    _stop,
    _select_source,
    _volume,
    _camera_on,
    _camera_off,
]

ERRORS: list[tuple[NanitError, str]] = [
    (NanitCameraUnavailable("Camera cam_1 is not connected"), "camera_unavailable"),
    (NanitRequestTimeout("PUT_SETTINGS", 1, 10.0), "camera_command_failed"),
    (NanitTransportError("closed"), "camera_command_failed"),
]


@pytest.mark.parametrize("command", COMMANDS, ids=lambda command: command.__name__.lstrip("_"))
@pytest.mark.parametrize(("error", "key"), ERRORS, ids=[type(e).__name__ for e, _ in ERRORS])
async def test_failed_camera_command_raises_translated_error(
    hass: HomeAssistant, command: Command, error: NanitError, key: str
) -> None:
    call, reverted = command(hass, _camera(error))

    with pytest.raises(HomeAssistantError) as excinfo:
        await call()

    assert excinfo.value.translation_domain == "nanit"
    assert excinfo.value.translation_key == key
    assert excinfo.value.__cause__ is error
    assert reverted()


@pytest.mark.parametrize("command", COMMANDS, ids=lambda command: command.__name__.lstrip("_"))
async def test_other_errors_are_not_wrapped(hass: HomeAssistant, command: Command) -> None:
    call, reverted = command(hass, _camera(RuntimeError("bug")))

    with pytest.raises(RuntimeError, match="bug"):
        await call()

    assert reverted()


def test_camera_command_errors_are_translated() -> None:
    strings = json.loads((NANIT / "strings.json").read_text())
    english = json.loads((NANIT / "translations" / "en.json").read_text())

    for translations in (strings, english):
        for _, key in ERRORS:
            assert translations["exceptions"][key]["message"]
