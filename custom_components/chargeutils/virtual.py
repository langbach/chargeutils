"""One isolated, volatile outlet with simulator-only HA actions."""

import logging
from functools import partial

import probatio as vol
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import UnitOfPower
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.service import async_register_admin_service
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from . import DOMAIN, trace_log
from .lib.directional import (
    ChargingActivity,
    EnergyDirection,
    PowerCapabilities,
    PowerEnvelope,
    PowerProfile,
)
from .lib.model import Outcome
from .lib.simulator import DirectionalSimulator


def _watts(value):
    if (
        type(value) not in (int, float)
        or not 0 <= value <= 11000
        or int(value) != value
    ):
        raise vol.Invalid("Use whole watts from 0 to 11000")
    return int(value)


_DIRECTION = vol.In([d.value for d in EnergyDirection])
_TARGET = {
    vol.Required("direction"): _DIRECTION,
    vol.Required("target_w"): vol.All(_watts, vol.Range(min=1)),
}


class VirtualOutlet(DataUpdateCoordinator):
    def __init__(self, hass, entry):
        super().__init__(
            hass, logging.getLogger(__name__), name=entry.title, config_entry=entry
        )
        self.entry = entry
        self.sim = DirectionalSimulator()
        self.traces = self.sim.traces = trace_log(hass)
        self.sim.caller = "chargeutils.simulate"
        self._latest_request = None
        self.last_result = None
        self.async_set_updated_data(self.sim.read())

    def register(self):
        for name, schema in (
            (
                "simulate_configure",
                {
                    vol.Required("max_charge_w"): _watts,
                    vol.Required("max_discharge_w"): vol.All(
                        _watts, vol.Range(max=5000)
                    ),
                    vol.Optional("start_allowed"): _DIRECTION,
                    vol.Optional("profile"): vol.In([p.value for p in PowerProfile]),
                    vol.Optional("home_demand_w"): _watts,
                },
            ),
            ("simulate_start", _TARGET),
            ("simulate_set_target", _TARGET),
            ("simulate_stop", {vol.Required("direction"): _DIRECTION}),
        ):
            async_register_admin_service(
                self.hass,
                DOMAIN,
                name,
                self.handle,
                vol.Schema(schema, extra=vol.PREVENT_EXTRA),
            )
            self.entry.async_on_unload(
                partial(self.hass.services.async_remove, DOMAIN, name)
            )

    async def handle(self, call):
        data = call.data
        if call.service == "simulate_configure":
            capabilities = None
            if "profile" in data:
                profile = PowerProfile(data["profile"])
                capabilities = PowerCapabilities(
                    vehicle=profile, charger=profile, installation=profile
                )
            try:
                self.sim.configure(
                    PowerEnvelope(
                        max_charge_w=data["max_charge_w"],
                        max_discharge_w=data["max_discharge_w"],
                    ),
                    start_allowed=EnergyDirection(data["start_allowed"])
                    if "start_allowed" in data
                    else None,
                    capabilities=capabilities,
                    home_demand_w=data.get("home_demand_w"),
                )
            except ValueError as exc:
                raise HomeAssistantError(str(exc)) from exc
        else:
            state = self.sim.read()
            direction = EnergyDirection(data["direction"])
            if call.service == "simulate_stop":
                request = state.stop(direction=direction)
            elif call.service == "simulate_start":
                request = state.start(direction=direction, target_w=data["target_w"])
            else:
                request = state.set_target(
                    direction=direction, target_w=data["target_w"]
                )
            self._latest_request = request
            result = await self.sim.apply(request)
            # The long-lived HA entry has no consumer for the simulator test log.
            self.sim.sent.clear()
            # A later submission can be refused before an older send completes.
            if self._latest_request is request:
                self.last_result = {
                    "action": call.service,
                    "direction": direction.value,
                    "target_w": request.target_w,
                    "outcome": result.outcome.value,
                    "reason": result.reason.value if result.reason else None,
                }
            if result.outcome is not Outcome.ACCEPTED:
                self.async_set_updated_data(self.sim.read())
                raise HomeAssistantError(
                    f"Simulator: {result.reason or result.outcome}"
                )
        self.async_set_updated_data(self.sim.read())


class VirtualSensor(CoordinatorEntity, SensorEntity):
    _attr_has_entity_name = True

    def __init__(self, outlet):
        super().__init__(outlet)
        entry = outlet.entry
        self._attr_unique_id = f"{entry.unique_id}_{self._attr_translation_key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.unique_id)},
            name=entry.title,
        )


class VirtualActivity(VirtualSensor):
    _attr_translation_key = "charging_activity"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [activity.value for activity in ChargingActivity]

    @property
    def native_value(self):
        return self.coordinator.data.charging_activity

    @property
    def extra_state_attributes(self):
        state = self.coordinator.data
        return {
            "connected": state.snapshot.connected,
            "profile": state.capabilities.effective.value,
            "home_demand_w": state.home_demand_w,
            "grid_w": self.coordinator.sim.grid_w,
            "discharge_ceiling_w": state.discharge_ceiling_w,
            "last_request": self.coordinator.last_result,
            "start_allowed": state.start_allowed,
            "max_charge_w": state.envelope.max_charge_w,
            "max_discharge_w": state.envelope.max_discharge_w,
            "session_id": state.snapshot.context.session_id,
        }


class VirtualPower(VirtualSensor):
    _attr_translation_key = "signed_power"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT

    @property
    def native_value(self):
        return self.coordinator.data.snapshot.power_w
