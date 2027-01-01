"""Reported power, confirmed limits and visible manual request status."""

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import UnitOfElectricCurrent, UnitOfEnergy, UnitOfPower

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
    if outlet.mapped:
        if outlet.manual_configured:
            entities.append(LastManualRequest(outlet, "last_request", "connected"))
        if "active_phases" in outlet.sources:
            entities.append(ActivePhases(outlet, "active_phases", "active_phases"))
        if "power" in outlet.sources:
            entities.append(MappedPower(outlet, "power", "power"))
        if "energy" in outlet.sources:
            entities.append(MappedEnergy(outlet, "energy", "energy"))
        if "limit" in outlet.sources:
            site = entry.data["mapping"]["limit_scope"] == "site"
            prefix = "site_" if site else ""
            entities.extend(
                [
                    MappedCurrent(outlet, f"{prefix}current_limit", "limit"),
                    MappedPower(outlet, f"{prefix}power_limit", "limit"),
                ]
            )
        async_add_entities(entities)
        return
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


class ActivePhases(OutletEntity, SensorEntity):
    @property
    def native_value(self) -> int | None:
        reading = self.coordinator.data
        return reading.active_phases if reading else None


class MappedCurrent(OutletEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.CURRENT
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE

    @property
    def native_value(self) -> float | None:
        reading = self.coordinator.data
        if reading and (ma := reading.reported_limit_ma) is not None:
            return ma / 1000
        return None


class MappedPower(OutletEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.KILO_WATT

    @property
    def native_value(self) -> float | None:
        reading = self.coordinator.data
        if reading is None:
            return None
        watts = (
            reading.reported_limit_w
            if self.role == "limit"
            else reading.reported_power_w
        )
        return watts / 1000 if watts is not None else None


class MappedEnergy(OutletEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    @property
    def native_value(self) -> float | None:
        reading = self.coordinator.data
        return reading.reported_energy_kwh if reading else None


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
