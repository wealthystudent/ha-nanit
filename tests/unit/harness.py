"""Home Assistant test helpers, from whichever test plugin is installed.

The dev lock has pytest-homeassistant, which Home Assistant publishes with
each release from 2026.11. The CI leg for the oldest supported Home Assistant
runs pytest-homeassistant-custom-component, which has the same helpers.
"""

from importlib.util import find_spec
from typing import Any

# Chosen by which plugin is installed, not by an ImportError, so a module
# missing inside the plugin fails with its own name.
if find_spec("pytest_homeassistant") is not None:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        MockEntityPlatform,
        async_fire_time_changed,
        mock_restore_cache_with_extra_data,
    )
    from pytest_homeassistant.components.recorder.common import async_wait_recording_done
    from pytest_homeassistant.syrupy import HomeAssistantSnapshotExtension
else:
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        MockEntityPlatform,
        async_fire_time_changed,
        mock_restore_cache_with_extra_data,
    )
    from pytest_homeassistant_custom_component.components.recorder.common import (
        async_wait_recording_done,
    )
    from pytest_homeassistant_custom_component.syrupy import HomeAssistantSnapshotExtension

__all__ = [
    "HomeAssistantSnapshotExtension",
    "MockConfigEntry",
    "MockEntityPlatform",
    "async_fire_time_changed",
    "async_wait_recording_done",
    "device_info_dict",
    "mock_restore_cache_with_extra_data",
]


def device_info_dict(info: Any) -> dict[str, Any]:
    """Return the fields a device info sets, as a plain dict.

    DeviceInfo is a TypedDict before Home Assistant 2026.11 and a dataclass
    after. Reading the dataclass like a dict is deprecated from 2026.12.
    """
    if hasattr(info, "as_dict"):
        return info.as_dict()
    return dict(info)
