"""One event-driven, read-only view per charging outlet."""

import logging

from homeassistant.const import STATE_UNAVAILABLE, Platform
from homeassistant.core import callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from .lib.home_assistant import MatterAdapter, OcppAdapter
from .lib.model import Target
from .lib.sources import SOURCES, matches

DOMAIN = "chargeutils"
PLATFORMS = [Platform.BINARY_SENSOR, Platform.SENSOR]


class Outlet(DataUpdateCoordinator):
    """Observe the selected registry IDs even when entity names change."""

    def __init__(self, hass, entry):
        super().__init__(
            hass, logging.getLogger(__name__), name=entry.title, config_entry=entry
        )
        self.entry = entry
        self.spec = SOURCES[entry.data["backend"]]
        self.sources = entry.data["sources"]
        self.ids = {}
        self.unsubscribe = None

    @callback
    def bind(self, event=None):
        registry = er.async_get(self.hass)
        primary = self.spec.primary
        anchor = registry.async_get(self.sources[primary])
        ids = {}
        for role, uid in self.sources.items():
            item = registry.async_get(uid)
            if (
                item
                and item.device_id == self.entry.data["device"]
                and item.platform == self.entry.data["backend"]
                and not item.disabled
                and anchor
                and matches(item, role, anchor)
            ):
                ids[role] = item.entity_id
        if event is not None and self.ids == ids:
            return
        self.close()
        self.ids = ids
        target = Target(self.entry.data["device"], self.sources[primary])
        self.adapter = None
        if primary in ids and self.spec.required <= ids.keys():
            if primary == "status":
                self.adapter = OcppAdapter(self.hass, target, **ids)
            else:
                self.adapter = MatterAdapter(self.hass, target, **ids)
        if ids:
            self.unsubscribe = async_track_state_change_event(
                self.hass, list(ids.values()), self.refresh_states
            )
        self.refresh_states()

    @callback
    def close(self):
        if self.unsubscribe:
            self.unsubscribe()
            self.unsubscribe = None

    @callback
    def refresh_states(self, event=None):
        self.async_set_updated_data(self.adapter.read() if self.adapter else None)


class OutletEntity(CoordinatorEntity):
    """Keep unknown values distinct from a missing source and from zero."""

    _attr_has_entity_name = True

    def __init__(self, outlet, key, role):
        super().__init__(outlet)
        self.role = role
        self._attr_translation_key = key
        entry = outlet.entry
        self._attr_unique_id = f"{entry.unique_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.unique_id)},
            name=entry.title,
        )

    @property
    def available(self):
        if self.coordinator.data is None:
            return False
        for role in {
            self.role,
            self.coordinator.spec.primary,
        }:
            entity = self.coordinator.ids.get(role)
            state = self.hass.states.get(entity) if entity else None
            if (
                not state
                or state.state == STATE_UNAVAILABLE
                or state.attributes.get("restored")
            ):
                return False
        return True


async def async_setup_entry(hass, entry):
    outlet = entry.runtime_data = Outlet(hass, entry)
    outlet.bind()
    entry.async_on_unload(outlet.close)
    entry.async_on_unload(
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, outlet.bind)
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass, entry):
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
