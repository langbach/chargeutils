"""Read-only energy flow. Never feed an observation into command permissions."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later

from . import OutletEntity
from .lib.directional import ChargingActivity

MAX_AGE = timedelta(seconds=60)


def _flow(connected, charging, meters):
    if connected is False:
        return None if charging or any(meters.values()) else ChargingActivity.IDLE
    if connected is not True:
        return None
    if meters.get("export_power"):
        if charging or meters.get("power"):
            return None
        return ChargingActivity.DISCHARGING
    if meters.get("power"):
        return None if charging is False else ChargingActivity.CHARGING
    if charging:
        return None if "power" in meters else ChargingActivity.CHARGING
    if "power" in meters and "export_power" in meters:
        return ChargingActivity.IDLE
    return None


class OutletActivity(OutletEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [activity.value for activity in ChargingActivity]
    _cancel = None

    async def async_added_to_hass(self):
        await super().async_added_to_hass()
        self.async_on_remove(self._cancel_timer)
        self._refresh()

    @callback
    def _cancel_timer(self):
        if self._cancel:
            self._cancel()
            self._cancel = None

    @callback
    def _handle_coordinator_update(self):
        self._refresh()
        self.async_write_ha_state()

    @callback
    def _expire(self, _now):
        self._cancel = None
        self._attr_native_value = None
        self.async_write_ha_state()

    def _refresh(self):
        self._cancel_timer()
        self._attr_native_value = None
        outlet = self.coordinator
        if not self.available or outlet.data.transaction_conflict:
            return
        now = datetime.now(UTC)
        primary = outlet.spec.primary
        anchor = self.hass.states.get(outlet.ids[primary])
        deadlines = []
        meters = {}
        for role in {
            primary,
            self.role,
            *({"power", "export_power"} & outlet.sources.keys()),
        }:
            entity = outlet.ids.get(role)
            state = self.hass.states.get(entity) if entity else None
            if (
                not state
                or state.state in ("unknown", "unavailable")
                or state.attributes.get("restored")
            ):
                return
            attrs = state.attributes
            meter = role in ("power", "export_power")
            stamp = state.last_changed
            if "source_timestamp" in attrs:
                try:
                    stamp = datetime.fromisoformat(attrs["source_timestamp"])
                except (TypeError, ValueError):
                    return
            if meter or "source_timestamp" in attrs:
                if (
                    stamp.utcoffset() is None
                    or not timedelta(0) <= now - stamp < MAX_AGE
                ):
                    return
                deadlines.append(stamp + MAX_AGE)
            if meter:
                if stamp < anchor.last_changed or attrs.get(
                    "unit_of_measurement"
                ) not in ("W", "kW"):
                    return
                try:
                    value = Decimal(state.state)
                except InvalidOperation:
                    return
                if not value.is_finite() or value < 0:
                    return
                meters[role] = value > 0
        snapshot = outlet.data.snapshot
        self._attr_native_value = _flow(snapshot.connected, snapshot.charging, meters)
        if deadlines and self._attr_native_value is not None:
            self._cancel = async_call_later(
                self.hass, (min(deadlines) - now).total_seconds(), self._expire
            )
