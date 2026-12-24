"""Explicit manual start and stop buttons per outlet."""

from homeassistant.components.button import ButtonEntity

from . import OutletEntity, require_sent
from .lib.model import Action


async def async_setup_entry(hass, entry, async_add_entities):
    outlet = entry.runtime_data
    if not outlet.manual_configured or "charge_control" not in outlet.control_sources:
        return
    async_add_entities(
        [
            ManualActionButton(
                outlet, "start_charging", "charge_control", Action.START
            ),
            ManualActionButton(outlet, "stop_charging", "charge_control", Action.STOP),
        ]
    )


class ManualActionButton(OutletEntity, ButtonEntity):
    """Trigger one manual start or stop request through the guarded adapter."""

    def __init__(self, outlet, key, role, action):
        super().__init__(outlet, key, role)
        self._action = action

    async def async_press(self):
        require_sent(await self.coordinator.async_request_switch(self._action))
