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
    def _expire(self, now):
        self._cancel = None
        self._refresh(max(now, self._deadline))
        self.async_write_ha_state()

    def _refresh(self, now=None):
        self._cancel_timer()
        self._attr_native_value = None
        outlet = self.coordinator
        if not self.available or outlet.data.transaction_conflict:
            return
        now = now or datetime.now(UTC)
        snapshot = outlet.data.snapshot
        if outlet.mapped:
            # The coordinator expires each mapped role on the adapter's schedule.
            watts = outlet.data.reported_power_w
            if watts is not None and watts < 0:
                return
            meters = {} if watts is None else {"power": watts > 0}
            self._attr_native_value = _flow(
                snapshot.connected, snapshot.charging, meters
            )
            return
        primary = outlet.spec.primary
        if primary not in outlet.ids:
            return
        anchor = self.hass.states.get(outlet.ids[primary])
        if anchor is None:
            return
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
                if stamp.utcoffset() is None or stamp > now:
                    return
                if now - stamp >= MAX_AGE or (meter and stamp < anchor.last_changed):
                    # An old reading cannot contradict a confirmed disconnect.
                    if meter and snapshot.connected is False:
                        continue
                    return
                deadlines.append(stamp + MAX_AGE)
            if meter:
                if attrs.get("unit_of_measurement") not in ("W", "kW"):
                    return
                try:
                    value = Decimal(state.state)
                except InvalidOperation:
                    return
                if not value.is_finite() or value < 0:
                    return
                meters[role] = value > 0
        self._attr_native_value = _flow(snapshot.connected, snapshot.charging, meters)
        if deadlines:
            self._deadline = min(deadlines)
            self._cancel = async_call_later(
                self.hass, (self._deadline - now).total_seconds(), self._expire
            )
