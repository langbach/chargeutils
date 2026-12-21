"""One guarded OCPP start with a per-request accounting identity."""

import probatio as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_register_admin_service

from . import DOMAIN, Handoff
from .lib.model import Action


def _target(hass, outlet, button, tag):
    """Resolve the bound switch again under the dispatch lock, never by its name."""
    registry = er.async_get(hass)
    if registry.async_get(button.entity_id) != button:
        return None
    switch_id = outlet.ids.get("charge_control")
    if not switch_id:
        return None
    control = registry.async_get(switch_id)
    state = hass.states.get(switch_id)
    if not control or not state or state.state != "off":
        return None
    attrs = state.attributes
    cpid, port = attrs.get("devid"), attrs.get("conn_id")
    if (
        attrs.get("restored")
        or attrs.get("transaction_id") is not None
        or "transaction_id" not in attrs
        or not isinstance(cpid, str)
        or not cpid
        or cpid.strip() != cpid
        or type(port) is not int
        or port < 1
        or type(attrs.get("charger_generation")) is not int
        or attrs["charger_generation"] < 0
    ):
        return None
    expected = f"switch.ocpp.{cpid}.conn{port}.charge_control"
    if control.unique_id != expected and not (
        port == 1 and control.unique_id == f"switch.ocpp.{cpid}.charge_control"
    ):
        return None
    return cpid, port, tag


def register(hass):
    async def start(call):
        button = er.async_get(hass).async_get(call.data["outlet"])
        tag = call.data["id_tag"]
        if (
            not button
            or button.disabled
            or button.platform != DOMAIN
            or button.domain != "button"
            or button.translation_key != "start_charging"
            or hass.states.get(button.entity_id) is None
            or hass.states.is_state(button.entity_id, "unavailable")
            or not tag.isprintable()
            or tag.strip() != tag
        ):
            raise HomeAssistantError("Invalid start button or ID tag")
        entry = hass.config_entries.async_get_entry(button.config_entry_id)
        if (
            not entry
            or entry.state is not ConfigEntryState.LOADED
            or entry.data["backend"] != "ocpp"
        ):
            raise HomeAssistantError("Select a loaded OCPP outlet")
        outlet = entry.runtime_data
        record = await outlet._request(
            "start",
            action=Action.START,
            tagged_start=lambda: _target(hass, outlet, button, tag),
        )
        if record.ha_reply is not Handoff.HA_COMPLETED:
            raise HomeAssistantError(
                "Tagged start not confirmed. Check the outlet before retrying."
            )

    async_register_admin_service(
        hass,
        DOMAIN,
        "start_transaction",
        start,
        vol.Schema(
            {
                vol.Required("outlet"): cv.entity_id,
                vol.Required("id_tag"): vol.All(str, vol.Length(min=1, max=20)),
            }
        ),
    )
