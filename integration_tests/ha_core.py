"""Optional exercise with a real HA state machine and synthetic service handlers."""

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant, ServiceCall

from chargeutils.energy import ExternalManager, Supply, hsem, negotiate
from chargeutils.home_assistant import (
    EntityAdapter,
    Handoff,
    MatterAdapter,
    OcppAdapter,
)
from chargeutils.model import Action, DeclinedBudget, Reason, Target


@pytest.mark.parametrize(
    "backend", ["ocpp", "matter_read", "matter_number", "entities"]
)
def test_common_automation(tmp_path: Path, backend: str) -> None:
    async def run() -> None:
        hass = HomeAssistant(str(tmp_path))
        try:
            await exercise(hass, backend)
        finally:
            await hass.async_stop(force=True)

    asyncio.run(run())


async def exercise(hass: HomeAssistant, backend: str) -> None:
    calls: list[ServiceCall] = []

    async def record(call: ServiceCall) -> None:
        calls.append(call)

    hass.services.async_register("number", "set_value", record)
    hass.services.async_register("switch", "turn_off", record)
    target = Target("garage", "1")
    hass.states.async_set("switch.control", "on")
    hass.states.async_set("input_boolean.manual", "on")
    attrs = {"min": 6, "max": 16, "step": 1, "unit_of_measurement": "A"}
    if backend == "entities":
        hass.states.async_set("sensor.status", "charging")
        hass.states.async_set("number.limit", "12", attrs)
        adapter = EntityAdapter(
            hass.states,
            target,
            {
                "connected": "sensor.status",
                "charging": "sensor.status",
                "limit": "number.limit",
                "limit_control": "number.limit",
                "charge_control": "switch.control",
            },
            connected_states=frozenset({"charging"}),
            charging_states=frozenset({"charging"}),
            limit_scope="outlet",
            control_scope="outlet",
            services=hass.services,
            manual_guard="input_boolean.manual",
            allow_manual=True,
        )
    elif backend == "ocpp":
        hass.states.async_set("sensor.status", "Charging")
        hass.states.async_set(
            "number.limit",
            "12",
            {
                **attrs,
                "transaction_id": 42,
                "charger_generation": 3,
                "confirmed_current": 12,
            },
        )
        adapter = OcppAdapter(
            hass,
            target,
            status="sensor.status",
            session_current="number.limit",
            charge_control="switch.control",
            allow_manual=True,
            manual_guard="input_boolean.manual",
            profile_type="A",
        )
    else:
        for key in ("plug", "charging", "supply"):
            hass.states.async_set(f"binary_sensor.{key}", "on")
        current = "sensor.limit" if backend == "matter_read" else "number.limit"
        hass.states.async_set(current, "12", attrs)
        adapter = MatterAdapter(
            hass,
            target,
            plug="binary_sensor.plug",
            charging="binary_sensor.charging",
            supply="binary_sensor.supply",
            current_limit=current,
            charge_control="switch.control",
            allow_manual=True,
            manual_guard="input_boolean.manual",
            profile_type="A",
        )

    before = await adapter.snapshot(target)
    assert before.charging and before.connected
    assert before.current_limit_ma == 12000
    # An automated budget cannot fall through to the manual control path.
    ceiling = hsem(
        "10",
        {"unit_of_measurement": "A", "phase_topology": "three_phase_balanced"},
        Supply(3, 230),
    )
    manager = ExternalManager(
        ceiling,
        before.context,
        revision=1,
        expires_at=before.observed_at + timedelta(seconds=30),
    )
    report = await negotiate(adapter, target, manager, now=before.observed_at)
    assert report and report.decision == DeclinedBudget(
        manager.budget, Reason.UNGUARDED
    )
    assert not calls
    result = await adapter.request_current(before.context, 10000)
    if backend == "matter_read":
        assert result is Handoff.NOT_SENT
        assert not calls
    else:
        assert result is Handoff.HA_COMPLETED
        assert len(calls) == 1
        assert calls[0].domain == "number"
        assert dict(calls[0].data) == {"entity_id": "number.limit", "value": 10}
    assert (
        await adapter.request_switch(before.context, Action.STOP)
        is Handoff.HA_COMPLETED
    )
    assert calls[-1].service == "turn_off"
    assert calls[-1].data["entity_id"] == "switch.control"
    assert (await adapter.snapshot(target)).current_limit_ma == 12000
