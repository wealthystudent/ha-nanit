"""Tests for the device registry lookups across the HA 2026.8 API change."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from custom_components.nanit import device_links
from custom_components.nanit.const import DOMAIN

from .harness import MockConfigEntry


def _entries(hass: HomeAssistant) -> tuple[MockConfigEntry, MockConfigEntry]:
    ours = MockConfigEntry(domain=DOMAIN)
    other = MockConfigEntry(domain=DOMAIN)
    ours.add_to_hass(hass)
    other.add_to_hass(hass)
    return ours, other


async def test_finds_own_device(hass: HomeAssistant) -> None:
    ours, _ = _entries(hass)
    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_or_create(config_entry_id=ours.entry_id, identifiers={(DOMAIN, "a")})

    assert device_links.async_get_device(dev_reg, (DOMAIN, "a"), ours.entry_id) == device
    assert device_links.async_get_device(dev_reg, (DOMAIN, "b"), ours.entry_id) is None


async def test_legacy_lookup_finds_own_device_and_ignores_other_entries(
    hass: HomeAssistant,
) -> None:
    ours, other = _entries(hass)
    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_or_create(config_entry_id=ours.entry_id, identifiers={(DOMAIN, "a")})
    dev_reg.async_get_or_create(config_entry_id=other.entry_id, identifiers={(DOMAIN, "b")})

    with patch.object(device_links, "HAS_DEVICE_ID_LINKS", False):
        assert device_links.async_get_device(dev_reg, (DOMAIN, "a"), ours.entry_id) == device
        # Matches the new API, which only searches the given entry's devices.
        assert device_links.async_get_device(dev_reg, (DOMAIN, "b"), ours.entry_id) is None


def test_detects_device_id_links_by_version() -> None:
    assert ((MAJOR_VERSION, MINOR_VERSION) >= (2026, 8)) == device_links.HAS_DEVICE_ID_LINKS


async def test_removes_device_without_the_deprecated_detach(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    ours, _ = _entries(hass)
    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_or_create(config_entry_id=ours.entry_id, identifiers={(DOMAIN, "a")})

    device_links.async_remove_device(dev_reg, device.id, ours.entry_id)

    assert dev_reg.async_get(device.id) is None
    # remove_config_entry_id is reported from HA 2026.9 and stops working in 2027.8.
    assert "remove_config_entry_id" not in caplog.text


def test_legacy_removal_only_detaches_this_entry() -> None:
    dev_reg = MagicMock()

    with patch.object(device_links, "HAS_DEVICE_ID_LINKS", False):
        device_links.async_remove_device(dev_reg, "device_a", "entry_1")

    dev_reg.async_update_device.assert_called_once_with(
        "device_a", remove_config_entry_id="entry_1"
    )
    dev_reg.async_remove_device.assert_not_called()
