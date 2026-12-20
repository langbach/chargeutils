"""Runtime-only arming switch per outlet. Always starts off after install, reload or restart."""

from homeassistant.components.switch import SwitchEntity

from . import OutletEntity


async def async_setup_entry(hass, entry, async_add_entities):
    outlet = entry.runtime_data
    if not outlet.manual_configured:
        return
    primary = "status" if "status" in outlet.sources else "plug"
    async_add_entities([ManualControlSwitch(outlet, "manual_control", primary)])


class ManualControlSwitch(OutletEntity, SwitchEntity):
    """Per-outlet manual enablement switch. Never restores on across restarts."""

    @property
    def available(self):
        return True

    @property
    def is_on(self):
        return self.coordinator.manual_armed

    async def async_turn_on(self, **kwargs):
        self.coordinator.set_manual_armed(True)

    async def async_turn_off(self, **kwargs):
        self.coordinator.set_manual_armed(False)
