"""Recognize outlet roles from registry metadata, independent of user names."""

MATTER_KEYS = {
    "plug": "evse_plug_state",
    "charging": "evse_charging_status",
    "supply": "evse_supply_state",
    "current_limit": "evse_user_max_charge_current",
    "power_limit": "evse_user_max_charge_power",
    "charge_control": "evse_charging_switch",
}


def matches(item, role, primary):
    if item.platform == "ocpp":
        # Both flat and multi-connector IDs share the same outlet prefix.
        # Station maximum and availability entities are intentionally excluded.
        suffix = ".status_connector.sensor"
        if not primary.unique_id.endswith(suffix):
            return False
        prefix = primary.unique_id.removesuffix(suffix)
        allowed = {
            "status": (primary.unique_id,),
            "session_current": (f"number.{prefix}.session_current_limit",),
            "session_power": (f"number.{prefix}.session_power_limit",),
            "power": (f"{prefix}.power_active_import.sensor",),
            "charge_control": (
                f"switch.{prefix}.charge_control",
                f"{prefix}.charge_control.switch",
            ),
        }.get(role)
        return allowed is not None and item.unique_id in allowed
    if role == "power":
        return item.device_class == "power" or item.original_device_class == "power"
    expected = MATTER_KEYS.get(role)
    return expected is not None and item.translation_key == expected
