"""Device registry calls across the Home Assistant 2026.8 API change.

HA 2026.8 added `DeviceRegistry.async_get_device_by_identifier` and the
`via_device_id` key of DeviceInfo, and made a device belong to a single config
entry. HA 2026.9 deprecated `async_get_device`, `via_device` and
`remove_config_entry_id` (all stop working in 2027.8). HA before 2026.8 has
none of the replacements and rejects device info carrying `via_device_id`, so
the integration picks the API by what the running HA provides.
"""

from __future__ import annotations

from homeassistant.helpers import device_registry as dr

HAS_DEVICE_ID_LINKS = hasattr(dr.DeviceRegistry, "async_get_device_by_identifier")


def async_get_device(
    dev_reg: dr.DeviceRegistry, identifier: tuple[str, str], config_entry_id: str
) -> dr.DeviceEntry | None:
    """Return this config entry's device with the given identifier, if any."""
    if HAS_DEVICE_ID_LINKS:
        return dev_reg.async_get_device_by_identifier(identifier, config_entry_id)
    device = dev_reg.async_get_device(identifiers={identifier})
    if device is None or config_entry_id not in device.config_entries:
        return None
    return device


def async_remove_device(dev_reg: dr.DeviceRegistry, device_id: str, config_entry_id: str) -> None:
    """Remove this config entry's device."""
    if HAS_DEVICE_ID_LINKS:
        # A device belongs to exactly one config entry from HA 2026.8 on.
        dev_reg.async_remove_device(device_id)
        return
    # Before that a device could be shared with a second Nanit account
    # (hardware moved between accounts), and HA deletes it only when the
    # last config entry releases it.
    dev_reg.async_update_device(device_id, remove_config_entry_id=config_entry_id)
