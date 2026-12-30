"""Reported power, confirmed limits and visible manual request status."""

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import UnitOfElectricCurrent, UnitOfPower

from . import OutletEntity
from .activity import OutletActivity


async def async_setup_entry(hass, entry, async_add_entities):
    if entry.data["backend"] == "simulator":
        from .virtual import VirtualActivity, VirtualPower

        async_add_entities(
            [VirtualActivity(entry.runtime_data), VirtualPower(entry.runtime_data)]
        )
        return
    outlet = entry.runtime_data
    entities = [
        OutletActivity(outlet, "charging_activity", outlet.spec.flags["charging"])
    ]
    if "power" in outlet.sources:
        entities.append(ReportedPower(outlet, "power", "power"))
    for role, key in outlet.spec.currents.items():
        if role in outlet.sources:
            entities.append(CurrentLimit(outlet, key, role))
    for role in ("session_power", "power_limit"):
        if role in outlet.all_sources:
            entities.append(PowerLimit(outlet, "power_limit", role))
    if outlet.manual_configured:
        primary = "status" if "status" in outlet.sources else "plug"
        entities.append(LastManualRequest(outlet, "last_request", primary))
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


class PowerLimit(OutletEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT

    @property
    def native_value(self):
        reading = self.coordinator.data
        return reading.confirmed_power_limit_w if reading else None


class LastManualRequest(OutletEntity, SensorEntity):
    """Show the latest manual request outcome, keeping all four evidence layers apart."""

    @property
    def available(self):
        return True

    @property
    def native_value(self):
        record = self.coordinator.last_record
        return record.state if record is not None else None

    @property
    def extra_state_attributes(self):
        record = self.coordinator.last_record
        return record.as_attributes() if record is not None else {}
