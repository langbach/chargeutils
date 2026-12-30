"""Bind a single outlet to registered entities on one device."""

import probatio as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import (
    EntitySelector,
    EntitySelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
)

from . import DOMAIN, valid_guard_entity
from .lib.sources import CONTROL_DOMAINS as CONTROL_FIELDS
from .lib.sources import SOURCES, matches

GUARD_DOMAINS = ["input_boolean", "binary_sensor", "switch"]
PROFILE_OPTIONS = ["unknown", "W", "A"]
PHASE_OPTIONS = ["unknown", "1", "3"]


def _selection_changed(flow, entries, selected):
    """Pin registry IDs across a form. A reused entity name is a new choice."""
    current = {item.entity_id: item.id for item in entries}
    shown = getattr(flow, "_shown_ids", {})
    flow._shown_ids = current
    return any(
        entity
        and entity in current
        and entity in shown
        and shown[entity] != current[entity]
        for entity in selected
    )


def _outlets(registry, backend, *, include_disabled=False):
    """Entities that each stand for one outlet, keyed by entity ID."""
    spec = SOURCES[backend]
    role = spec.primary
    return {
        entry.entity_id: entry
        for entry in registry.entities.values()
        if entry.platform == backend
        and entry.domain in spec.domains[role]
        and entry.device_id
        and (include_disabled or not entry.disabled)
        and matches(entry, role, entry)
    }


def _outlet_names(hass, outlets):
    """Name each outlet after its device. Add the source only to tell two apart."""
    devices = dr.async_get(hass)
    names = {}
    for entity_id, entry in outlets.items():
        device = devices.async_get(entry.device_id)
        names[entity_id] = (
            device and (device.name_by_user or device.name)
        ) or entry.platform.upper()
    shared = list(names.values())
    return {
        entity_id: name if shared.count(name) == 1 else f"{name} ({entity_id})"
        for entity_id, name in names.items()
    }


class ChargeutilsFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Select the backend, then the outlet and its measurements."""

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return ChargeutilsOptionsFlow()

    async def async_step_user(self, user_input=None):
        return self.async_show_menu(
            step_id="user", menu_options=[*SOURCES, "simulator"]
        )

    async def async_step_simulator(self, user_input=None):
        await self.async_set_unique_id("directional_simulator")
        self._abort_if_unique_id_configured()
        if user_input is None:
            return self.async_show_form(step_id="simulator", data_schema=vol.Schema({}))
        return self.async_create_entry(
            title="Chargeutils Simulator", data={"backend": "simulator"}
        )

    async def async_step_ocpp(self, user_input=None):
        return await self._outlet("ocpp", user_input)

    async def async_step_matter(self, user_input=None):
        return await self._outlet("matter", user_input)

    async def _outlet(self, backend, user_input):
        role = SOURCES[backend].primary
        sources = _outlets(er.async_get(self.hass), backend)
        if not sources:
            return self.async_abort(reason="no_outlet")
        if _selection_changed(self, sources.values(), [(user_input or {}).get(role)]):
            return self.async_abort(reason="device_changed")
        errors = {}
        if user_input is not None:
            if source := sources.get(user_input[role]):
                if (
                    hasattr(self, "_shown_devices")
                    and self._shown_devices.get(source.entity_id) != source.device_id
                ):
                    return self.async_abort(reason="device_changed")
                await self.async_set_unique_id(source.id)
                self._abort_if_unique_id_configured()
                self.backend = backend
                self.primary = source
                return await self.async_step_measurements()
            errors["base"] = "invalid_source"
        self._shown_devices = {key: item.device_id for key, item in sources.items()}
        names = _outlet_names(self.hass, sources)
        options = [
            SelectOptionDict(value=entity_id, label=names[entity_id])
            for entity_id in sorted(sources, key=lambda item: (names[item], item))
        ]
        field = (
            vol.Required(role, default=options[0]["value"])
            if len(options) == 1
            else vol.Required(role)
        )
        schema = vol.Schema(
            {field: SelectSelector(SelectSelectorConfig(options=options))}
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
        spec = SOURCES[self.backend]
        role = spec.primary
        selected = [(user_input or {}).get(key) for key in spec.domains]
        if _selection_changed(self, candidates.values(), selected):
            return self.async_abort(reason="device_changed")
        registered = _outlets(registry, self.backend, include_disabled=True)
        outlets = {key: item for key, item in registered.items() if not item.disabled}
        name = _outlet_names(self.hass, outlets).get(
            self.primary.entity_id, self.primary.entity_id
        )
        # OCPP identifies the connector. A disabled Matter plug can still
        # have active measurements on the device.
        certain = self.backend == "ocpp" or not any(
            item.device_id == device.id and item.id != self.primary.id
            for item in registered.values()
        )
        sources = {role: self.primary.id}
        found = {}
        schema = {}
        errors = {}
        for key, domains in spec.domains.items():
            if key == role:
                continue
            allowed = sorted(
                k
                for k, v in candidates.items()
                if v.domain in domains and matches(v, key, self.primary)
            )
            mandatory = key in spec.required
            if mandatory and not allowed:
                return self.async_abort(reason="missing_matter")
            if allowed:
                field = vol.Required if mandatory else vol.Optional
                suggested = None
                if len(allowed) == 1:
                    found[key] = candidates[allowed[0]].id
                    if certain:
                        suggested = {"suggested_value": allowed[0]}
                schema[field(key, description=suggested)] = EntitySelector(
                    EntitySelectorConfig(include_entities=allowed, domain=list(domains))
                )
            if user_input is not None:
                entity = user_input.get(key)
                if entity in allowed:
                    sources[key] = candidates[entity].id
                elif entity or mandatory:
                    errors["base"] = "invalid_source"
        complete = not schema or (certain and len(found) == len(schema))
        if user_input is None and complete:
            sources |= found
        if user_input is not None or complete:
            if len(set(sources.values())) != len(sources):
                errors["base"] = "duplicate"
            if not errors:
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=name,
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
            description_placeholders={"outlet": name},
        )


class ChargeutilsOptionsFlow(config_entries.OptionsFlow):
    """Per-outlet opt-in for manual control and explicit hand-over entity."""

    async def async_step_init(self, user_input=None):
        entry = self.config_entry
        backend = entry.data["backend"]
        if backend == "simulator":
            return self.async_abort(reason="simulation_only")
        device_id = entry.data["device"]
        sources = entry.data["sources"]
        primary_role = SOURCES[backend].primary
        registry = er.async_get(self.hass)
        primary = registry.async_get(sources[primary_role])
        if primary is None:
            return self.async_abort(reason="device_changed")
        candidates = {
            item.entity_id: item
            for item in er.async_entries_for_device(registry, device_id)
            if item.platform == backend
            and not item.disabled
            and item.id not in set(sources.values())
        }
        selected = [(user_input or {}).get(key) for key in CONTROL_FIELDS[backend]]
        # A saved guard is checked against its persisted ID below.
        proposed_guard = (user_input or {}).get("manual_guard")
        if proposed_guard != (entry.options or {}).get("manual_guard"):
            selected.append(proposed_guard)
        offered = (
            item
            for item in registry.entities.values()
            if item.entity_id in candidates or item.domain in GUARD_DOMAINS
        )
        if (
            _selection_changed(self, offered, selected)
            and user_input.get("manual_enabled") is True
        ):
            return self.async_abort(reason="device_changed")
        existing_ids = {
            item.entity_id
            for uid in sources.values()
            if (item := registry.async_get(uid)) is not None
        }
        current = entry.options or {}
        current_ctrl = current.get("control_sources") or {}
        saved_guard = current.get("manual_guard")
        saved_item = (
            registry.async_get(saved_guard) if valid_guard_entity(saved_guard) else None
        )
        guard_replaced = saved_item is None or saved_item.id != current.get(
            "manual_guard_id"
        )
        errors = {}
        allowed_by_role = {}
        for key, domains in CONTROL_FIELDS[backend].items():
            allowed_by_role[key] = sorted(
                k
                for k, v in candidates.items()
                if v.domain in domains and matches(v, key, primary)
            )

        display = {}
        if backend == "ocpp":
            display["preparing_connected"] = (user_input or current).get(
                "preparing_connected"
            ) is True

        if user_input is not None:
            enabled = user_input.get("manual_enabled") is True
            if not enabled:
                # Keep unavailable power bindings across disable/enable cycles.
                return self.async_create_entry(
                    title="", data={**current, **display, "manual_enabled": False}
                )
            guard = user_input.get("manual_guard")
            registration = (
                registry.async_get(guard) if valid_guard_entity(guard) else None
            )
            if not guard:
                errors["manual_guard"] = "missing_guard"
            elif (
                registration is None
                or registration.disabled
                or registration.platform == DOMAIN
                or registration.device_id == device_id
                or (guard == saved_guard and guard_replaced)
                or guard in existing_ids
            ):
                errors["manual_guard"] = "invalid_guard"
            control_sources = {}
            for key, allowed in allowed_by_role.items():
                selected = user_input.get(key)
                if selected:
                    if selected in allowed:
                        control_sources[key] = candidates[selected].id
                        if selected == guard:
                            errors["manual_guard"] = "invalid_guard"
                    else:
                        errors["base"] = "invalid_source"
                elif key in ("session_power", "power_limit") and current_ctrl.get(key):
                    # An omitted field may have been hidden when the form opened.
                    # Never infer permission to fall back to amps from omission.
                    control_sources[key] = current_ctrl[key]
            raw_profile = user_input.get("profile_type", "unknown")
            if raw_profile not in PROFILE_OPTIONS:
                errors["base"] = "invalid_profile"
            raw_phases = user_input.get("phases", "unknown")
            if raw_phases not in PHASE_OPTIONS:
                errors["base"] = "invalid_phases"
            session_watts = None
            if backend == "ocpp":
                low = user_input.get("session_min_w", 0)
                high = user_input.get("session_max_w", 0)
                if (
                    type(low) is not int
                    or type(high) is not int
                    or (
                        (low or high)
                        and (
                            not 0 < low <= high
                            or raw_profile != "W"
                            or "charge_control" not in control_sources
                            or "session_power" in control_sources
                        )
                    )
                ):
                    errors["base"] = "invalid_session_watts"
                elif high:
                    session_watts = {"min": low, "max": high}
            if not errors:
                data = {
                    "manual_enabled": True,
                    "manual_guard": guard,
                    "manual_guard_id": registration.id,
                    "control_sources": control_sources,
                    "profile_type": None if raw_profile == "unknown" else raw_profile,
                    "phases": None if raw_phases == "unknown" else int(raw_phases),
                    **display,
                }
                if session_watts is not None:
                    data["session_watts"] = session_watts
                if backend == "matter":
                    data["start_supported"] = user_input.get("start_supported") is True
                return self.async_create_entry(title="", data=data)

        submitted = user_input or {}
        schema = {
            vol.Optional(key, default=value): bool for key, value in display.items()
        }
        schema |= {
            vol.Required(
                "manual_enabled",
                default=submitted.get("manual_enabled", current.get("manual_enabled"))
                is True,
            ): bool,
            # A default would be filled in again when the field is left empty.
            vol.Optional(
                "manual_guard",
                description=None
                if guard_replaced
                else {"suggested_value": saved_guard},
            ): EntitySelector(EntitySelectorConfig(domain=GUARD_DOMAINS)),
        }
        for key, domains in CONTROL_FIELDS[backend].items():
            allowed = allowed_by_role[key]
            if allowed:
                default_uid = current_ctrl.get(key)
                default_entity = (
                    item.entity_id
                    if default_uid and (item := registry.async_get(default_uid))
                    else None
                )
                default_entity = submitted.get(key, default_entity)
                field_key = (
                    vol.Optional(key, default=default_entity)
                    if default_entity in allowed
                    else vol.Optional(key)
                )
                schema[field_key] = EntitySelector(
                    EntitySelectorConfig(include_entities=allowed, domain=list(domains))
                )
        schema[
            vol.Optional(
                "profile_type",
                default=submitted.get(
                    "profile_type", current.get("profile_type") or "unknown"
                ),
            )
        ] = vol.In(PROFILE_OPTIONS)
        schema[
            vol.Optional(
                "phases",
                default=submitted.get(
                    "phases",
                    str(current["phases"])
                    if current.get("phases") in (1, 3)
                    else "unknown",
                ),
            )
        ] = vol.In(PHASE_OPTIONS)
        if backend == "ocpp":
            bounds = current.get("session_watts", {})
            for key in ("min", "max"):
                field = f"session_{key}_w"
                default = submitted.get(field, bounds.get(key, 0))
                schema[vol.Optional(field, default=default)] = int
        if backend == "matter":
            schema[
                vol.Optional(
                    "start_supported",
                    default=current.get("start_supported") is True,
                )
            ] = bool
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(schema),
            errors=errors,
            description_placeholders={"outlet": entry.title},
        )
