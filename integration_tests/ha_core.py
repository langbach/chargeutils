"""Optional exercise with a real HA state machine and synthetic service handlers."""

import asyncio
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant, ServiceCall

from chargeutils.home_assistant import Handoff, MatterAdapter, OcppAdapter
from chargeutils.model import Action, Target


@pytest.mark.parametrize("backend", ["ocpp", "matter_read", "matter_number"])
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
    attrs = {"min": 6, "max": 16, "step": 1, "unit_of_measurement": "A"}
    if backend == "ocpp":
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
        )

    before = await adapter.snapshot(target)
    assert before.charging and before.connected
    assert before.current_limit_ma == 12000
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
