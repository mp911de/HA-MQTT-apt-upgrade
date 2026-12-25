"""Fix flow that removes packages no longer needed."""

import json

from homeassistant.components import mqtt
from homeassistant.components.repairs import ConfirmRepairFlow, RepairsFlow, RepairsFlowResult
from homeassistant.core import HomeAssistant

from . import command_topic


class AutoremoveFlow(ConfirmRepairFlow):
    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        if user_input is not None:
            await mqtt.async_publish(
                self.hass,
                command_topic(str(self.data["host"])),
                json.dumps({"action": "autoremove"}),
                qos=1,
            )
        return await super().async_step_confirm(user_input)


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    return AutoremoveFlow()
