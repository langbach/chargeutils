"""Explicit manual power (W) and current (A) regulation numbers per outlet."""

from decimal import Decimal, DecimalException

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.const import UnitOfElectricCurrent, UnitOfPower
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er

from . import OutletEntity, require_sent
from .lib.home_assistant import ProfileType


async def async_setup_entry(hass, entry, async_add_entities):
    outlet = entry.runtime_data
    if not outlet.manual_configured:
        return
    entities = []
    power_role = None
    for role in ("session_power", "power_limit"):
        if role in outlet.all_sources:
            power_role = role
            break
    if power_role is not None or outlet.profile_type is ProfileType.WATTS:
        role = power_role or ("status" if "status" in outlet.sources else "plug")
        entities.append(PowerLimitRequest(outlet, "power_limit_request", role))

    async_add_entities(entities)
    role = next(
        (key for key in ("session_current", "current_limit") if key in outlet.sources),
        None,
    )
    if role is None:
        return
    registered = False

    @callback
    def add_current_when_ready():
        nonlocal registered
        if (
            registered
            or not outlet.data
            or outlet.data.profile_type is not ProfileType.AMPS
        ):
            return
        item = er.async_get(hass).async_get(outlet.sources[role])
        if item and item.domain == "number" and outlet.ids.get(role) == item.entity_id:
            registered = True
            async_add_entities(
                [CurrentLimitRequest(outlet, "current_limit_request", role)]
            )

    add_current_when_ready()
    if not registered:
        entry.async_on_unload(outlet.async_add_listener(add_current_when_ready))


class PowerLimitRequest(OutletEntity, NumberEntity):
    """Explicit watt ceiling request (W = A * phases * 230, never exceeds ceiling)."""

    _attr_device_class = NumberDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_mode = NumberMode.BOX

    @property
    def native_min_value(self):
        reading = self.coordinator.data
        if reading and reading.adjustable_power is not None:
            return float(reading.adjustable_power.minimum_w)
        return 0.0

    @property
    def native_max_value(self):
        reading = self.coordinator.data
        if reading and reading.adjustable_power is not None:
            return float(reading.adjustable_power.maximum_w)
        return 22080.0

    @property
    def native_step(self):
        reading = self.coordinator.data
        if reading and reading.adjustable_power is not None:
            return float(reading.adjustable_power.step_w)
        return 1.0

    @property
    def native_value(self):
        reading = self.coordinator.data
        if reading and reading.confirmed_power_limit_w is not None:
            return float(reading.confirmed_power_limit_w)
        return None

    async def async_set_native_value(self, value: float):
        try:
            dec = Decimal(str(value))
            watts = (
                int(dec) if dec.is_finite() and dec == dec.to_integral_value() else 0
            )
        except DecimalException:
            watts = 0
        require_sent(await self.coordinator.async_request_power(watts))


class CurrentLimitRequest(OutletEntity, NumberEntity):
    """Explicit manual current request in A. Never used on W-only chargers."""

    @property
    def available(self):
        return (
            super().available and self.coordinator.data.adjustable_current is not None
        )

    _attr_device_class = NumberDeviceClass.CURRENT
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
    _attr_mode = NumberMode.BOX

    @property
    def native_min_value(self):
        reading = self.coordinator.data
        if reading and reading.adjustable_current is not None:
            return reading.adjustable_current.minimum_ma / 1000
        return 0.0

    @property
    def native_max_value(self):
        reading = self.coordinator.data
        if reading and reading.adjustable_current is not None:
            return reading.adjustable_current.maximum_ma / 1000
        return 32.0

    @property
    def native_step(self):
        reading = self.coordinator.data
        if reading and reading.adjustable_current is not None:
            return reading.adjustable_current.step_ma / 1000
        return 1.0

    @property
    def native_value(self):
        reading = self.coordinator.data
        if reading and (ma := reading.snapshot.current_limit_ma) is not None:
            return ma / 1000
        return None

    async def async_set_native_value(self, value: float):
        try:
            scaled = Decimal(str(value)) * 1000
            ma = (
                int(scaled)
                if scaled.is_finite() and scaled == scaled.to_integral_value()
                else 0
            )
        except DecimalException:
            ma = 0
        require_sent(await self.coordinator.async_request_current(ma))
