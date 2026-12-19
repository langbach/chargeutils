"""Recognize outlet roles from registry metadata, independent of user names."""

MATTER_KEYS = {
    "plug": "evse_plug_state",
    "charging": "evse_charging_status",
    "supply": "evse_supply_state",
    "current_limit": "evse_user_max_charge_current",
}


def matches(item, role, primary):
    if item.platform == "ocpp":
        # Both flat and multi-connector IDs share the same outlet prefix.
        suffix = ".status_connector.sensor"
        if not primary.unique_id.endswith(suffix):
            return False
        prefix = primary.unique_id.removesuffix(suffix)
        return (
            item.unique_id
            == {
                "status": primary.unique_id,
                "session_current": f"number.{prefix}.session_current_limit",
                "power": f"{prefix}.power_active_import.sensor",
            }[role]
        )
    if role == "power":
        return item.device_class == "power" or item.original_device_class == "power"
    return item.translation_key == MATTER_KEYS[role]
