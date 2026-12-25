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
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component

ISSUE_ID = "autoremove_pi"


@pytest.fixture
async def integration(hass: HomeAssistant, broker):
    assert await async_setup_component(hass, "repairs", {})
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return broker


async def publish_state(
    hass: HomeAssistant, unused: list[str], status: str = "idle", host: str = "pi"
) -> None:
    agent = Agent(
        Config(mqtt_host="broker", host=host),
        lambda topic, payload, retain: None,
        running=lambda: False,
        changed=lambda: datetime(2026, 12, 25, tzinfo=UTC),
        reboot_required=Path("/nonexistent"),
    )
    agent._autoremove = unused
    agent._status = status
    async_fire_mqtt_message(hass, f"apt-upgrade/{host}/state", json.dumps(agent.state()))
    await hass.async_block_till_done()


def issue(hass: HomeAssistant, issue_id: str = ISSUE_ID) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


async def test_unused_packages_raise_a_fixable_repair(hass: HomeAssistant, integration) -> None:
    await publish_state(hass, ["libcamera0.7", "python3-prctl"])

    entry = issue(hass)
    assert entry is not None
    assert entry.is_fixable
    assert entry.severity is ir.IssueSeverity.WARNING
    assert entry.translation_key == "autoremove"
    assert entry.translation_placeholders == {
        "host": "pi",
        "count": "2",
        "packages": "libcamera0.7, python3-prctl",
    }
    assert entry.data == {"host": "pi"}


async def test_repair_is_removed_when_nothing_is_unused(hass: HomeAssistant, integration) -> None:
    await publish_state(hass, ["python3-prctl"])

    await publish_state(hass, [])

    assert issue(hass) is None


async def test_no_repair_is_raised_while_the_host_is_busy(
    hass: HomeAssistant, integration
) -> None:
    await publish_state(hass, ["python3-prctl"], status="upgrading")
    assert issue(hass) is None

    await publish_state(hass, ["python3-prctl"], status="idle")
    assert issue(hass) is not None


async def test_cleared_or_invalid_state_removes_the_repair(
    hass: HomeAssistant, integration
) -> None:
    await publish_state(hass, ["python3-prctl"])

    async_fire_mqtt_message(hass, "apt-upgrade/pi/state", "")
    await hass.async_block_till_done()

    assert issue(hass) is None


async def test_repairs_are_kept_per_host(hass: HomeAssistant, integration) -> None:
    await publish_state(hass, ["python3-prctl"], host="pi")
    await publish_state(hass, ["libcamera0.7"], host="other-pi")

    await publish_state(hass, [], host="pi")

    assert issue(hass) is None
    assert issue(hass, "autoremove_other-pi") is not None


async def test_fix_flow_sends_autoremove_to_the_host(hass: HomeAssistant, integration) -> None:
    await publish_state(hass, ["libcamera0.7", "python3-prctl"])
    flows = repairs_flow_manager(hass)

    form = await flows.async_init(DOMAIN, data={"issue_id": ISSUE_ID})

    assert form["type"] is FlowResultType.FORM
    assert form["step_id"] == "confirm"
    assert form["description_placeholders"]["packages"] == "libcamera0.7, python3-prctl"
    integration.async_publish.assert_not_called()

    result = await flows.async_configure(form["flow_id"], {})
    await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    integration.async_publish.assert_called_once()
    topic, payload = integration.async_publish.call_args.args[:2]
    assert topic == "apt-upgrade/pi/command"
    assert json.loads(payload) == {"action": "autoremove"}
    assert issue(hass) is None
