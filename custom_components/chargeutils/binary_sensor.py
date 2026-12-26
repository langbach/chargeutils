"""Separate connection, permission and charging status."""

from homeassistant.components.binary_sensor import BinarySensorEntity

from . import OutletEntity


async def async_setup_entry(hass, entry, async_add_entities):
    outlet = entry.runtime_data
    roles = outlet.spec.flags
    async_add_entities(OutletFlag(outlet, key, role) for key, role in roles.items())


class OutletFlag(OutletEntity, BinarySensorEntity):
    @property
    def is_on(self):
        reading = self.coordinator.data
        if reading is None:
            return None
        value = getattr(reading.snapshot, self.translation_key)
        if (
            value is None
            and self.translation_key == "connected"
            and self.coordinator.preparing_connected
        ):
            # Display only. Manual requests still treat these states as unknown.
            status = self.hass.states.get(self.coordinator.ids.get("status", ""))
            if status and status.state.lower() in ("preparing", "finishing"):
                return True
        return value
