"""Display the outlet observation from the shared coordinator."""

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity

from . import OutletEntity
from .lib.model import ChargingActivity


class OutletActivity(OutletEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [activity.value for activity in ChargingActivity]

    @property
    def native_value(self) -> ChargingActivity | None:
        reading = self.coordinator.data
        return reading.snapshot.charging_activity if reading else None
