"""Explicit manual charging buttons per outlet."""

from homeassistant.components.button import ButtonEntity

from . import OutletEntity, require_sent
from .lib.model import Action


async def async_setup_entry(hass, entry, async_add_entities):
    outlet = entry.runtime_data
    if not outlet.manual_configured:
        return
    buttons = []
    if "charge_control" in outlet.control_sources:
        for action in (Action.START, Action.STOP):
            buttons.append(
                ManualActionButton(
                    outlet, f"{action.value}_charging", "charge_control", action
                )
            )
    if outlet.mapped and "limit_control" in outlet.sources:
        buttons.append(
            ManualActionButton(outlet, "clear_limit", "limit_control", Action.CLEAR)
        )
    if outlet.mapped and "phase_control" in outlet.sources:
        buttons.extend(PhaseButton(outlet, count) for count in (1, 3))
    async_add_entities(buttons)


class PhaseButton(OutletEntity, ButtonEntity):
    """Select a phase mode explicitly, independently of limit requests."""

    def __init__(self, outlet, count: int):
        super().__init__(outlet, f"phases_{count}", "phase_control")
        self._count = count

    async def async_press(self):
        require_sent(
            await self.coordinator.async_request_phases(self._count, caller="button")
        )


class ManualActionButton(OutletEntity, ButtonEntity):
    """Send a switch or clear request through the guarded adapter."""

    def __init__(self, outlet, key, role, action):
        super().__init__(outlet, key, role)
        self._action = action

    async def async_press(self):
        require_sent(
            await self.coordinator.async_request_switch(self._action, caller="button")
        )
