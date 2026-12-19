"""Reported power and current limit for display."""

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import UnitOfElectricCurrent, UnitOfPower

from . import OutletEntity


async def async_setup_entry(hass, entry, async_add_entities):
    outlet = entry.runtime_data
    entities = []
    if "power" in outlet.sources:
        entities.append(ReportedPower(outlet, "power", "power"))
    for role in ("session_current", "current_limit"):
        if role in outlet.sources:
            entities.append(CurrentLimit(outlet, "current_limit", role))
    async_add_entities(entities)


class ReportedPower(OutletEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT

    @property
    def native_value(self):
        reading = self.coordinator.data
        return reading.reported_power_w if reading else None


class CurrentLimit(OutletEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.CURRENT
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE

    @property
    def native_value(self):
        reading = self.coordinator.data
        if reading and (ma := reading.snapshot.current_limit_ma) is not None:
            return ma / 1000
        return None
