"""Read-only outlet discovery for HA adapters, independent of HA imports."""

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
            "charging": ("binary_sensor",),
            "current_limit": ("number", "sensor"),
            "power": ("sensor",),
        },
        flags={"connected": "plug", "charging": "charging", "enabled": "supply"},
        currents={"current_limit": "current_limit"},
        required=frozenset({"supply", "charging"}),
    ),
}

CONTROL_DOMAINS = {
    "ocpp": {"charge_control": ("switch",), "session_power": ("number",)},
    "matter": {"charge_control": ("switch",), "power_limit": ("number",)},
}

MATTER_KEYS = {
    "power_limit": "evse_user_max_charge_power",
    "charge_control": "evse_charging_switch",
    "plug": "evse_plug_state",
    "charging": "evse_charging_status",
    "supply": "evse_supply_state",
    "current_limit": "evse_user_max_charge_current",
}


def matches(item: RegistrySource, role: str, primary: RegistrySource) -> bool:
    """The host restricts candidates to the same registered device."""
    spec = SOURCES.get(primary.platform)
    if (
        spec is None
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
    if primary.translation_key != MATTER_KEYS["plug"]:
        return False
    if role == "power":
        return item.device_class == "power" or item.original_device_class == "power"
    return item.translation_key == MATTER_KEYS[role]
