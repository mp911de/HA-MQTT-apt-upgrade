from datetime import UTC, datetime
import json
from pathlib import Path

import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_mqtt_message,
)

from apt_upgrade_agent import Agent, Config
from custom_components.apt_upgrade import DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er
import voluptuous as vol

CHANGED = datetime(2026, 12, 13, 3, 17, tzinfo=UTC)


def agent(host: str) -> Agent:
    return Agent(
        Config(mqtt_host="broker", host=host),
        lambda topic, payload, retain: None,
        running=lambda: False,
        changed=lambda: CHANGED,
        reboot_required=Path("/nonexistent"),
    )


async def announce(hass: HomeAssistant, host: str, packages: dict[str, str]) -> str:
    pi = agent(host)
    pi._packages = packages
    topic, payload = pi.discovery()
    async_fire_mqtt_message(hass, topic, json.dumps(payload))
    await hass.async_block_till_done()
    async_fire_mqtt_message(hass, pi.availability_topic, "online")
    async_fire_mqtt_message(hass, f"apt-upgrade/{host}/state", json.dumps(pi.state()))
    await hass.async_block_till_done()
    entry = hass.config_entries.async_entries("mqtt")[0]
    device = dr.async_get(hass).async_get_device_by_identifier(
        ("mqtt", f"apt_upgrade_{host}"), entry.entry_id
    )
    return device.id


@pytest.fixture
async def action(hass: HomeAssistant, broker):
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return broker


def entity_id(hass: HomeAssistant, platform: str, host: str, key: str) -> str:
    return er.async_get(hass).async_get_entity_id(platform, "mqtt", f"apt_upgrade_{host}_{key}")


async def test_agent_announcement_creates_one_device_with_entities(
    hass: HomeAssistant, action
) -> None:
    await announce(hass, "pi", {"bluez": "5.83-1", "chromium": "1:156.0-1"})

    update = hass.states.get(entity_id(hass, "update", "pi", "update"))
    assert update.state == "on"
    assert update.attributes["installed_version"] == "2026-12-13"
    assert update.attributes["latest_version"] == "2 pending"
    assert update.attributes["release_summary"] == "bluez, chromium"
    assert update.attributes["in_progress"] is False
    pending = hass.states.get(entity_id(hass, "sensor", "pi", "pending"))
    assert pending.state == "2"
    assert pending.attributes["packages"] == {"bluez": "5.83-1", "chromium": "1:156.0-1"}
    assert hass.states.get(entity_id(hass, "sensor", "pi", "status")).state == "idle"
    last_upgrade = hass.states.get(entity_id(hass, "sensor", "pi", "last_upgrade"))
    assert last_upgrade.state == "2026-12-13T03:17:00+00:00"
    registry = er.async_get(hass)
    categories = {
        key: registry.async_get(entity_id(hass, platform, "pi", key)).entity_category
        for platform, key in [
            ("sensor", "pending"),
            ("sensor", "last_upgrade"),
            ("sensor", "status"),
            ("button", "fetch"),
            ("button", "apply"),
            ("button", "full_upgrade"),
        ]
    }
    assert categories == {
        "pending": "diagnostic",
        "last_upgrade": "diagnostic",
        "status": "diagnostic",
        "fetch": "config",
        "apply": "config",
        "full_upgrade": "config",
    }


async def test_no_pending_upgrades_turns_the_update_off(hass: HomeAssistant, action) -> None:
    await announce(hass, "pi", {})

    assert hass.states.get(entity_id(hass, "update", "pi", "update")).state == "off"


async def test_buttons_and_install_publish_agent_commands(hass: HomeAssistant, action) -> None:
    await announce(hass, "pi", {"bluez": "5.83-1"})

    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id(hass, "button", "pi", "fetch")}, blocking=True
    )
    await hass.services.async_call(
        "button", "press", {"entity_id": entity_id(hass, "button", "pi", "apply")}, blocking=True
    )
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": entity_id(hass, "button", "pi", "full_upgrade")},
        blocking=True,
    )
    await hass.services.async_call(
        "update", "install", {"entity_id": entity_id(hass, "update", "pi", "update")}, blocking=True
    )

    published = [
        (call.args[0], json.loads(call.args[1])) for call in action.async_publish.call_args_list
    ]
    assert published == [
        ("apt-upgrade/pi/command", {"action": "fetch"}),
        ("apt-upgrade/pi/command", {"action": "upgrade"}),
        ("apt-upgrade/pi/command", {"action": "full-upgrade"}),
        ("apt-upgrade/pi/command", {"action": "upgrade"}),
    ]


async def test_upgrade_action_publishes_packages_to_each_host(hass: HomeAssistant, action) -> None:
    first = await announce(hass, "pi", {"bluez": "5.83-1"})
    second = await announce(hass, "other-pi", {"bluez": "5.83-1"})

    await hass.services.async_call(
        DOMAIN,
        "upgrade",
        {"device_id": [first, second], "packages": ["bluez", "ffmpeg"]},
        blocking=True,
    )

    published = {
        call.args[0]: json.loads(call.args[1]) for call in action.async_publish.call_args_list
    }
    command = {"action": "upgrade", "packages": ["bluez", "ffmpeg"]}
    assert published == {
        "apt-upgrade/pi/command": command,
        "apt-upgrade/other-pi/command": command,
    }


@pytest.mark.parametrize("packages", [[], ["bluez; reboot"], ["-o=x"], ["Bluez"], ["bluez\n"]])
async def test_upgrade_action_rejects_invalid_packages(
    hass: HomeAssistant, action, packages: list[str]
) -> None:
    device_id = await announce(hass, "pi", {"bluez": "5.83-1"})

    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN, "upgrade", {"device_id": device_id, "packages": packages}, blocking=True
        )

    action.async_publish.assert_not_called()


async def test_upgrade_action_rejects_devices_without_agent(hass: HomeAssistant, action) -> None:
    entry = MockConfigEntry(domain="other")
    entry.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={("other", "thing")}, name="Thing"
    )

    with pytest.raises(ServiceValidationError, match="Thing does not run the apt-upgrade agent"):
        await hass.services.async_call(
            DOMAIN, "upgrade", {"device_id": device.id, "packages": ["bluez"]}, blocking=True
        )
    async_fire_mqtt_message(
        hass,
        "homeassistant/sensor/lamp/config",
        json.dumps(
            {
                "name": "Power",
                "unique_id": "lamp_power",
                "state_topic": "lamp/power",
                "device": {"identifiers": ["lamp"], "name": "Lamp"},
            }
        ),
    )
    await hass.async_block_till_done()
    lamp = dr.async_get(hass).async_get_device_by_identifier(
        ("mqtt", "lamp"), hass.config_entries.async_entries("mqtt")[0].entry_id
    )
    with pytest.raises(ServiceValidationError, match="Lamp does not run the apt-upgrade agent"):
        await hass.services.async_call(
            DOMAIN, "upgrade", {"device_id": lamp.id, "packages": ["bluez"]}, blocking=True
        )
    with pytest.raises(ServiceValidationError, match="Unknown device missing"):
        await hass.services.async_call(
            DOMAIN, "upgrade", {"device_id": "missing", "packages": ["bluez"]}, blocking=True
        )

    action.async_publish.assert_not_called()
