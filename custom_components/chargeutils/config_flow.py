"""Bind a single outlet to registered entities on one device."""

import probatio as vol
from homeassistant import config_entries
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import EntitySelector, EntitySelectorConfig

from . import DOMAIN
from .sources import matches

PRIMARY = {"ocpp": ("status", "sensor"), "matter": ("plug", "binary_sensor")}
FIELDS = {
    "ocpp": {"session_current": ["number"], "power": ["sensor"]},
    "matter": {
        "supply": ["binary_sensor"],
        "charging": ["binary_sensor"],
        "current_limit": ["number", "sensor"],
        "power": ["sensor"],
    },
}


class ChargeutilsFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Select the backend, then the outlet and its measurements."""

    async def async_step_user(self, user_input=None):
        return self.async_show_menu(step_id="user", menu_options=list(PRIMARY))

    async def async_step_ocpp(self, user_input=None):
        return await self._outlet("ocpp", user_input)

    async def async_step_matter(self, user_input=None):
        return await self._outlet("matter", user_input)

    async def _outlet(self, backend, user_input):
        role, domain = PRIMARY[backend]
        sources = {
            entry.entity_id: entry
            for entry in er.async_get(self.hass).entities.values()
            if entry.platform == backend
            and entry.domain == domain
            and entry.device_id
            and not entry.disabled
            and matches(entry, role, entry)
        }
        if not sources:
            return self.async_abort(reason="no_outlet")
        errors = {}
        if user_input is not None:
            if source := sources.get(user_input[role]):
                await self.async_set_unique_id(source.id)
                self._abort_if_unique_id_configured()
                self.backend = backend
                self.primary = source
                return await self.async_step_measurements()
            errors["base"] = "invalid_source"
        schema = vol.Schema(
            {
                vol.Required(role): EntitySelector(
                    EntitySelectorConfig(
                        domain=domain,
                        integration=backend,
                        include_entities=sorted(sources),
                    )
                )
            }
        )
        return self.async_show_form(step_id=backend, data_schema=schema, errors=errors)

    async def async_step_measurements(self, user_input=None):
        registry = er.async_get(self.hass)
        device = dr.async_get(self.hass).async_get(self.primary.device_id)
        if not device or registry.async_get(self.primary.id) != self.primary:
            return self.async_abort(reason="device_changed")
        candidates = {
            item.entity_id: item
            for item in er.async_entries_for_device(registry, device.id)
            if item.platform == self.backend
            and not item.disabled
            and item.id != self.primary.id
        }
        role = PRIMARY[self.backend][0]
        sources = {role: self.primary.id}
        schema = {}
        errors = {}
        for key, domains in FIELDS[self.backend].items():
            allowed = sorted(
                k
                for k, v in candidates.items()
                if v.domain in domains and matches(v, key, self.primary)
            )
            mandatory = key in ("supply", "charging")
            if mandatory and not allowed:
                return self.async_abort(reason="missing_matter")
            if allowed:
                field = vol.Required if mandatory else vol.Optional
                schema[field(key)] = EntitySelector(
                    EntitySelectorConfig(include_entities=allowed, domain=domains)
                )
            if user_input is not None:
                entity = user_input.get(key)
                if entity in allowed:
                    sources[key] = candidates[entity].id
                elif entity or mandatory:
                    errors["base"] = "invalid_source"
        if user_input is not None or not schema:
            if len(set(sources.values())) != len(sources):
                errors["base"] = "duplicate"
            if not errors:
                self._abort_if_unique_id_configured()
                name = device.name_by_user or device.name or self.backend
                return self.async_create_entry(
                    title=f"{name} · {self.primary.original_name or self.primary.entity_id}",
                    data={
                        "backend": self.backend,
                        "device": device.id,
                        "sources": sources,
                    },
                )
        return self.async_show_form(
            step_id="measurements",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders={"outlet": self.primary.entity_id},
        )
