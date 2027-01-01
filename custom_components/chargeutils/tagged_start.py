"""One guarded OCPP start with a per-request accounting identity."""

import probatio as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_register_admin_service

from . import DOMAIN, Handoff, trace_log
from .lib.model import Action, Reason
from .lib.trace import Trace, best_effort


def _target(hass, outlet, button):
    """Match both registry identities to disambiguate dotted charger names."""
    registry = er.async_get(hass)
    if (
        registry.async_get(button.entity_id) != button
        or not hass.states.get(button.entity_id)
        or hass.states.is_state(button.entity_id, "unavailable")
    ):
        return None
    switch_id = outlet.ids.get("charge_control")
    if not switch_id or not outlet.adapter:
        return None
    control = registry.async_get(switch_id)
    address = outlet.adapter._start_address()
    if not control or not address:
        return None
    cpid, port, _ = address
    return address if matches_control(hass, control, cpid, port) else None


def matches_control(hass, control, cpid, port):
    """Match the OCPP address against both registered identities."""
    device = dr.async_get(hass).async_get(control.device_id)
    if not device:
        return False
    registered = {
        identity for domain, identity in device.identifiers if domain == "ocpp"
    }
    if control.unique_id == f"switch.ocpp.{cpid}.conn{port}.charge_control":
        matched = registered == {f"{cpid}-conn{port}"}
    elif port == 1 and control.unique_id == f"switch.ocpp.{cpid}.charge_control":
        # A single connector sits on the charger device. OCPP registers that
        # device under both the charger's own ID and its Home Assistant name.
        matched = (
            cpid in registered
            and len(registered) <= 2
            and not any(item.startswith(f"{cpid}-conn") for item in registered)
        )
    else:
        matched = False
    return matched


@best_effort
def _trace_outlet(trace, outlet):
    trace.log = outlet.traces
    target = outlet.target
    if target is not None:
        trace.step("target", station=target.station, outlet=target.outlet)


def register(hass):
    async def start(call):
        trace = Trace(trace_log(hass), "ocpp")
        trace.receive(
            action=Action.START,
            caller="chargeutils.start_transaction",
            tagged=True,
        )
        with trace.abort_on_error():
            record = await dispatch(call, trace)
        if record.ha_reply is not Handoff.HA_COMPLETED:
            raise HomeAssistantError(
                "Tagged start not confirmed. Check the outlet before retrying."
            )

    async def dispatch(call, trace):
        entity_id = call.data["outlet"]
        trace.step("target", entity_id=entity_id)

        def refuse(reason, detail):
            trace.refuse(reason, "target")
            trace.handoff = Handoff.NOT_SENT
            trace.finish(detail=detail)

        button = er.async_get(hass).async_get(entity_id)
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
            refuse(Reason.UNSUPPORTED, "invalid_button_or_tag")
            raise HomeAssistantError("Invalid start button or ID tag")
        entry = hass.config_entries.async_get_entry(button.config_entry_id)
        if (
            not entry
            or entry.state is not ConfigEntryState.LOADED
            or entry.data["backend"] != "ocpp"
        ):
            refuse(Reason.UNSUPPORTED, "no_loaded_ocpp_outlet")
            raise HomeAssistantError("Select a loaded OCPP outlet")
        outlet = entry.runtime_data
        _trace_outlet(trace, outlet)
        if outlet.manual_armed and not outlet._same_handover():
            outlet.set_manual_armed(False)
        target = _target(hass, outlet, button)
        if target is None:
            refuse(Reason.STALE_CONTEXT, "no_idle_connector")
            raise HomeAssistantError("No matching idle OCPP connector")
        # Even a transient reassignment while queued invalidates this start.
        switch_id = outlet.ids["charge_control"]
        initial = hass.states.get(switch_id)
        return await outlet._request(
            "start",
            action=Action.START,
            id_tag=tag,
            trace=trace,
            valid_target=lambda: (
                hass.states.get(switch_id) is initial
                and _target(hass, outlet, button) == target
            ),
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
