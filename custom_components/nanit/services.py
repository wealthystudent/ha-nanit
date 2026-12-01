"""Actions for the Nanit integration."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import service

from .const import DOMAIN

if TYPE_CHECKING:
    import probatio as vol
else:
    # Home Assistant aliases voluptuous to probatio, see config_flow.py.
    import voluptuous as vol


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the Nanit actions."""
    service.async_register_platform_entity_service(
        hass,
        DOMAIN,
        "reset_stream",
        entity_domain=Platform.CAMERA,
        schema={vol.Optional("skip_if_recent", default=False): cv.boolean},
        func="async_reset_stream",
    )
