"""Upgrade selected apt packages on hosts that run the apt-upgrade agent."""

import asyncio
import json

import voluptuous as vol

from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.typing import ConfigType

DOMAIN = "apt_upgrade"
SERVICE_UPGRADE = "upgrade"
ATTR_PACKAGES = "packages"
IDENTIFIER_PREFIX = "apt_upgrade_"
PACKAGE_NAME = r"[a-z0-9][a-z0-9+.-]+\Z"

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)
SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_DEVICE_ID): vol.All(cv.ensure_list, [cv.string]),
        vol.Required(ATTR_PACKAGES): vol.All(
            cv.ensure_list, vol.Length(min=1), [vol.All(cv.string, vol.Match(PACKAGE_NAME))]
        ),
    }
)


def _host(hass: HomeAssistant, device_id: str) -> str:
    device = dr.async_get(hass).async_get(device_id)
    if device is None:
        raise ServiceValidationError(f"Unknown device {device_id}")
    for domain, identifier in device.identifiers:
        if domain == mqtt.DOMAIN and identifier.startswith(IDENTIFIER_PREFIX):
            return identifier.removeprefix(IDENTIFIER_PREFIX)
    raise ServiceValidationError(f"{device.name} does not run the apt-upgrade agent")


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async def upgrade(call: ServiceCall) -> None:
        hosts = dict.fromkeys(_host(hass, device_id) for device_id in call.data[ATTR_DEVICE_ID])
        payload = json.dumps({"action": "upgrade", "packages": call.data[ATTR_PACKAGES]})
        await asyncio.gather(
            *(mqtt.async_publish(hass, f"apt-upgrade/{host}/command", payload, qos=1) for host in hosts)
        )

    hass.services.async_register(DOMAIN, SERVICE_UPGRADE, upgrade, schema=SERVICE_SCHEMA)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return True
