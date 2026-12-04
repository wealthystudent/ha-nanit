"""The nanit.reset_stream action, registered once when the integration loads."""

from __future__ import annotations

import logging
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component

from aionanit.models import Baby, CameraState
from custom_components.nanit.const import DOMAIN

from .conftest import MOCK_EMAIL, mock_entry_data_v2
from .harness import MockConfigEntry

_ = sys.modules.setdefault("turbojpeg", MagicMock(TurboJPEG=MagicMock()))

from custom_components.nanit.camera import NanitCameraEntity

BABIES = [
    Baby(uid="baby_a", name="Nursery", camera_uid="cam_a"),
    Baby(uid="baby_b", name="Bedroom", camera_uid="cam_b"),
]


def _make_camera(uid: str, baby_uid: str) -> MagicMock:
    cam = MagicMock()
    cam.uid = uid
    cam.baby_uid = baby_uid
    cam.connected = True
    cam.state = CameraState()
    cam.subscribe = MagicMock(return_value=lambda: None)
    cam.async_start = AsyncMock()
    cam.async_stop = AsyncMock()
    return cam


@pytest.fixture
def two_cameras(platform_client):
    platform_client.async_get_babies.return_value = BABIES
    platform_client.camera.side_effect = lambda **kw: _make_camera(kw["uid"], kw["baby_uid"])
    return platform_client


async def _setup_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, data=mock_entry_data_v2(), version=2, minor_version=3, unique_id=MOCK_EMAIL
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    return entry


def _camera_entity_ids(hass: HomeAssistant, entry: MockConfigEntry) -> list[str]:
    return sorted(
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.domain == "camera"
    )


async def test_action_exists_without_a_loaded_entry(hass: HomeAssistant) -> None:
    # A call while no entry is loaded no longer fails as an unknown action.
    assert await async_setup_component(hass, DOMAIN, {})
    assert hass.services.has_service(DOMAIN, "reset_stream")


async def test_reset_stream_reaches_every_camera(hass: HomeAssistant, two_cameras) -> None:
    entry = await _setup_entry(hass)
    entity_ids = _camera_entity_ids(hass, entry)
    assert len(entity_ids) == 2

    with patch.object(NanitCameraEntity, "async_reset_stream", autospec=True) as reset:
        await hass.services.async_call(
            DOMAIN, "reset_stream", {"entity_id": entity_ids}, blocking=True
        )

    assert sorted(call.args[0].entity_id for call in reset.call_args_list) == entity_ids

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


async def test_reset_stream_on_an_unloaded_entry_reports_the_camera(
    hass: HomeAssistant, two_cameras, caplog: pytest.LogCaptureFixture
) -> None:
    entry = await _setup_entry(hass)
    entity_id = _camera_entity_ids(hass, entry)[0]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    caplog.set_level(logging.WARNING)
    with patch.object(NanitCameraEntity, "async_reset_stream", autospec=True) as reset:
        await hass.services.async_call(
            DOMAIN, "reset_stream", {"entity_id": entity_id}, blocking=True
        )

    reset.assert_not_called()
    assert f"Referenced entities {entity_id} are missing or not currently available" in (
        caplog.text
    )


async def test_reset_stream_passes_skip_if_recent(hass: HomeAssistant, two_cameras) -> None:
    # The dashboard card calls the action with skip_if_recent.
    entry = await _setup_entry(hass)
    entity_id = _camera_entity_ids(hass, entry)[0]

    with patch.object(NanitCameraEntity, "async_reset_stream", autospec=True) as reset:
        await hass.services.async_call(
            DOMAIN, "reset_stream", {"entity_id": entity_id, "skip_if_recent": True}, blocking=True
        )
        await hass.services.async_call(
            DOMAIN, "reset_stream", {"entity_id": entity_id}, blocking=True
        )

    assert [call.kwargs for call in reset.call_args_list] == [
        {"skip_if_recent": True},
        {"skip_if_recent": False},
    ]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
