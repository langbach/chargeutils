"""Separate connection, permission and charging status."""

from homeassistant.components.binary_sensor import BinarySensorEntity

from . import OutletEntity


async def async_setup_entry(hass, entry, async_add_entities):
    outlet = entry.runtime_data
    roles = (
        {"connected": "status", "charging": "status"}
        if "status" in outlet.sources
        else {"connected": "plug", "charging": "charging", "enabled": "supply"}
    )
    async_add_entities(OutletFlag(outlet, key, role) for key, role in roles.items())


class OutletFlag(OutletEntity, BinarySensorEntity):
    @property
    def is_on(self):
        reading = self.coordinator.data
        return getattr(reading.snapshot, self.translation_key) if reading else None
