"""Upgrade selected apt packages and remove unused ones on hosts that run the apt-upgrade agent."""

import asyncio
from functools import partial
import json

import voluptuous as vol

from homeassistant.components import mqtt
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    issue_registry as ir,
)
from homeassistant.helpers.typing import ConfigType

DOMAIN = "apt_upgrade"
SERVICE_UPGRADE = "upgrade"
ATTR_PACKAGES = "packages"
IDENTIFIER_PREFIX = "apt_upgrade_"
PACKAGE_NAME = r"[a-z0-9][a-z0-9+.-]+\Z"
STATE_TOPIC = "apt-upgrade/+/state"
ISSUE_AUTOREMOVE = "autoremove"
BUSY = ("fetching", "upgrading")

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


def command_topic(host: str) -> str:
    return f"apt-upgrade/{host}/command"


@callback
def _state_received(hass: HomeAssistant, message: mqtt.ReceiveMessage) -> None:
    host = message.topic.split("/")[1]
    issue_id = f"{ISSUE_AUTOREMOVE}_{host}"
    try:
        state = json.loads(message.payload)
        unused, status = list(state["autoremove"]), state["status"]
    except (ValueError, KeyError, TypeError):
        ir.async_delete_issue(hass, DOMAIN, issue_id)
        return
    if not unused:
        ir.async_delete_issue(hass, DOMAIN, issue_id)
    elif status not in BUSY:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            data={"host": host},
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_AUTOREMOVE,
            translation_placeholders={
                "host": host,
                "count": str(len(unused)),
                "packages": ", ".join(map(str, unused)),
            },
        )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async def upgrade(call: ServiceCall) -> None:
        hosts = dict.fromkeys(_host(hass, device_id) for device_id in call.data[ATTR_DEVICE_ID])
        payload = json.dumps({"action": "upgrade", "packages": call.data[ATTR_PACKAGES]})
        await asyncio.gather(
            *(mqtt.async_publish(hass, command_topic(host), payload, qos=1) for host in hosts)
        )

    hass.services.async_register(DOMAIN, SERVICE_UPGRADE, upgrade, schema=SERVICE_SCHEMA)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if not await mqtt.async_wait_for_mqtt_client(hass):
        raise ConfigEntryNotReady("MQTT is not available")
    entry.async_on_unload(
        await mqtt.async_subscribe(hass, STATE_TOPIC, partial(_state_received, hass))
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    return True
