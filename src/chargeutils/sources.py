"""Read-only outlet discovery for HA adapters, independent of HA imports."""

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Protocol


class RegistrySource(Protocol):
    platform: str
    domain: str
    unique_id: str
    translation_key: str | None
    device_class: str | None
    original_device_class: str | None


@dataclass(frozen=True)
class OutletSources:
    primary: str
    domains: dict[str, tuple[str, ...]]
    flags: dict[str, str]
    currents: dict[str, str]
    required: frozenset[str] = frozenset()


ENTITY_CONTROLS = {
    "charge_control": ("switch",),
    "limit_control": ("number",),
    "phase_control": ("number", "select", "switch"),
}
DEFAULT_MAX_AGE = 900
DEFAULT_PHASE_VALUES = ("1", "3")


SOURCES = {
    "ocpp": OutletSources(
        "status",
        {
            "status": ("sensor",),
            "session_current": ("number",),
            "power": ("sensor",),
            "export_power": ("sensor",),
        },
        flags={"connected": "status", "charging": "status"},
        currents={"session_current": "current_limit"},
    ),
    "matter": OutletSources(
        "plug",
        {
            "plug": ("binary_sensor",),
            "supply": ("binary_sensor",),
            "discharging": ("binary_sensor",),
            "charging": ("binary_sensor",),
            "current_limit": ("number", "sensor"),
            "power": ("sensor",),
        },
        flags={"connected": "plug", "charging": "charging", "enabled": "supply"},
        currents={"current_limit": "current_limit"},
        required=frozenset({"supply", "charging"}),
    ),
    "entities": OutletSources(
        "connected",
        {
            "connected": ("binary_sensor", "sensor"),
            "charging": ("binary_sensor", "sensor"),
            "enabled": ("switch", "binary_sensor"),
            "limit": ("sensor", "number"),
            "power": ("sensor",),
            "export_power": ("sensor",),
            "energy": ("sensor",),
            "active_phases": ("sensor", "number", "select", "switch"),
            **ENTITY_CONTROLS,
        },
        flags={"connected": "connected", "charging": "charging", "enabled": "enabled"},
        currents={},
    ),
}

CONTROL_DOMAINS = {
    "entities": {},
    "ocpp": {"charge_control": ("switch",), "session_power": ("number",)},
    "matter": {"charge_control": ("switch",), "power_limit": ("number",)},
}

MATTER_KEYS = {
    "power_limit": "evse_user_max_charge_power",
    "charge_control": "evse_charging_switch",
    "plug": "evse_plug",
    "discharging": "evse_discharging_status",
    "charging": "evse_charging_status",
    "supply": "evse_supply_state",
    "current_limit": "evse_user_max_charge_current",
}


def mapping_errors(
    sources: Mapping[str, str],
    connected_states: Collection[str],
    charging_states: Collection[str],
    limit_scope: str | None,
    control_scope: str | None = None,
    phase_values: tuple[str, str] = DEFAULT_PHASE_VALUES,
    *,
    idle_states: Collection[str] = (),
    discharging_states: Collection[str] = (),
    disconnected_states: Collection[str] = (),
) -> dict[str, str]:
    """Validate resolved roles. Allow paired feedback and control."""
    errors = {}
    seen: dict[str, str] = {}
    for role, entity in sources.items():
        pair = {role, seen.get(entity)}
        shared = (
            (entity.startswith("sensor.") and pair == {"connected", "charging"})
            or pair == {"enabled", "charge_control"}
            or (pair == {"limit", "limit_control"} and limit_scope == "outlet")
            or pair == {"active_phases", "phase_control"}
        )
        if entity in seen and not shared:
            errors[role] = "duplicate"
        seen[entity] = role
    # A saved registry ID can temporarily be unresolved.
    connected = sources.get("connected")
    charging = sources.get("charging")
    if connected and connected.startswith("sensor.") != bool(connected_states):
        errors["connected_states"] = "invalid_states"
    status = charging is not None and charging.startswith("sensor.")
    if status and not (charging_states or idle_states or discharging_states):
        errors["charging_states"] = "invalid_states"
    shared_status = charging is not None and charging == connected
    used: set[str] = set()
    for role, names in (
        ("charging", charging_states),
        ("idle", idle_states),
        ("discharging", discharging_states),
    ):
        if (
            (names and charging is not None and not status)
            or used.intersection(names)
            or (shared_status and not set(names).issubset(connected_states))
        ):
            errors[f"{role}_states"] = "invalid_states"
        used.update(names)
    if disconnected_states and (
        set(disconnected_states).intersection(connected_states)
        or not connected
        or not connected.startswith("sensor.")
    ):
        errors["disconnected_states"] = "invalid_states"
    for role, names in (
        ("connected", connected_states),
        ("disconnected", disconnected_states),
        ("charging", charging_states),
        ("idle", idle_states),
        ("discharging", discharging_states),
    ):
        if any(not s.strip() or s in ("unknown", "unavailable") for s in names):
            errors[f"{role}_states"] = "invalid_states"
    if "limit" in sources and limit_scope not in ("outlet", "site"):
        errors["limit_scope"] = "missing_scope"
    if "limit_control" in sources and control_scope != "outlet":
        errors["control_scope"] = "outlet_only"
    errors.update(phase_errors(sources, phase_values))
    return errors


def phase_errors(
    sources: Mapping[str, str], phase_values: tuple[str, str]
) -> dict[str, str]:
    """Check the shared phase labels against each resolved entity."""
    errors = {}
    for phase_role in ("active_phases", "phase_control"):
        if phase_role not in sources:
            continue
        domain = sources[phase_role].split(".")[0]
        if (
            len(set(phase_values)) != 2
            or any(
                not v.strip() or v in ("unknown", "unavailable") for v in phase_values
            )
            or (domain == "switch" and set(phase_values) != {"on", "off"})
            or (
                phase_role == "phase_control"
                and domain == "number"
                and (
                    not all(v.isdecimal() and len(v) <= 9 for v in phase_values)
                    or int(phase_values[0]) == int(phase_values[1])
                )
            )
        ):
            errors[phase_role] = "invalid_phase_values"
    return errors


def matches(item: RegistrySource, role: str, primary: RegistrySource) -> bool:
    """The host restricts candidates to the same registered device."""
    spec = SOURCES.get(primary.platform)
    if (
        spec is None
        or primary.platform == "entities"
        or item.platform != primary.platform
        or primary.domain not in spec.domains[spec.primary]
        or item.domain
        not in spec.domains.get(
            role, CONTROL_DOMAINS.get(item.platform, {}).get(role, ())
        )
    ):
        return False
    if item.platform == "ocpp":
        suffix = ".status_connector.sensor"
        if not primary.unique_id.endswith(suffix):
            return False
        prefix = primary.unique_id.removesuffix(suffix)
        allowed = {
            "status": (primary.unique_id,),
            "session_current": (f"number.{prefix}.session_current_limit",),
            "session_power": (f"number.{prefix}.session_power_limit",),
            "power": (f"{prefix}.power_active_import.sensor",),
            "export_power": (f"{prefix}.power_active_export.sensor",),
            "charge_control": (
                f"switch.{prefix}.charge_control",
                f"{prefix}.charge_control.switch",
            ),
        }.get(role)
        return allowed is not None and item.unique_id in allowed
    # Earlier CU entries used evse_plug_state. Keep the saved registry ID.
    plug_keys = (MATTER_KEYS["plug"], "evse_plug_state")
    if primary.translation_key not in plug_keys:
        return False
    if role == "plug":
        return item.translation_key in plug_keys
    if role == "power":
        return item.device_class == "power" or item.original_device_class == "power"
    return role in MATTER_KEYS and item.translation_key == MATTER_KEYS[role]
