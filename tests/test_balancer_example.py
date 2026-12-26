"""Exercise the copied charger's boundary without either host project."""

import asyncio
import importlib.util
import sys
from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest
from test_home_assistant import FakeHA, FakeState, hand_over

from chargeutils.sources import MATTER_KEYS


class Phase(StrEnum):
    L1 = "L1"
    L2 = "L2"
    L3 = "L3"


class Device:
    def __init__(self, hass: FakeHA, device_entry: Any) -> None:
        self.hass = hass
        self.device_entry = device_entry

    def refresh_entities(self) -> None:
        self.entities = self.device_entry.entries


def load_charger(monkeypatch: pytest.MonkeyPatch, timers: list[Any]) -> Any:
    def track(hass: FakeHA, callback: Any, interval: timedelta) -> Any:
        assert interval == timedelta(seconds=1)
        timers.append(callback)
        return timers.clear

    def module(name: str, **attributes: Any) -> None:
        shim = ModuleType(name)
        vars(shim).update(attributes)
        monkeypatch.setitem(sys.modules, name, shim)

    module(
        "homeassistant.helpers.event",
        async_track_time_interval=track,
        async_track_state_change_event=lambda *_: lambda: None,
    )
    module("balancer.const", CHARGER_DOMAIN_OCPP="ocpp", Phase=Phase)
    module("balancer.ha_device", HaDevice=Device)

    class Charger:
        def __init__(self, hass: FakeHA, config_entry: Any, device_entry: Any) -> None:
            pass

    module("balancer.chargers.charger", Charger=Charger, PhaseMode=object)
    path = Path(__file__).parents[1] / "examples" / "evse_load_balancer.py"
    spec = importlib.util.spec_from_file_location("balancer.chargers.example", path)
    assert spec and spec.loader
    example = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(example)
    return example.ChargeutilsCharger


def make_client(
    monkeypatch: pytest.MonkeyPatch,
    ha: FakeHA,
    timers: list[Any],
    backend: str = "ocpp",
    guard: bool = True,
) -> Any:
    charger = load_charger(monkeypatch, timers)
    entries = []
    ids = {
        "sensor.status": "garage.status_connector.sensor",
        "number.session": "number.garage.session_current_limit",
        "switch.control": "switch.garage.charge_control",
        "number.station": "number.garage.maximum_current",
    }
    if backend == "matter":
        ids = {
            "binary_sensor.plug": MATTER_KEYS["plug"],
            "binary_sensor.enabled": MATTER_KEYS["supply"],
            "binary_sensor.charging": MATTER_KEYS["charging"],
            "number.session": MATTER_KEYS["current_limit"],
            "switch.control": MATTER_KEYS["charge_control"],
            # HA keeps the read-only sensor beside the writable number.
            "sensor.user_maximum": MATTER_KEYS["current_limit"],
        }
    for entity, key in ids.items():
        entries.append(
            SimpleNamespace(
                entity_id=entity,
                domain=entity.split(".")[0],
                platform=backend,
                unique_id=key,
                translation_key=key,
                disabled=False,
            )
        )
    device = SimpleNamespace(
        id="garage", identifiers={(backend, "id")}, entries=entries
    )
    assert charger.is_charger_device(device)
    data = {"handover_entity": hand_over(ha)} if guard else {}
    return charger(ha, SimpleNamespace(data=data), device)


@pytest.mark.parametrize("backend", ["ocpp", "matter"])
@pytest.mark.parametrize("guard", [True, False])
def test_balancer_boundary(
    monkeypatch: pytest.MonkeyPatch, backend: str, guard: bool
) -> None:
    timers: list[Any] = []
    ha = FakeHA()
    client = make_client(monkeypatch, ha, timers, backend, guard)

    async def run() -> None:
        await client.async_setup()
        assert len(timers) == 1
        assert client.car_connected() and client.has_synced_phase_limits()
        assert client.is_charging() == (backend == "ocpp")
        assert client.get_max_current_limit() == dict.fromkeys(Phase, 16)
        await client.set_current_limit({Phase.L1: 12, Phase.L2: 10, Phase.L3: 11})
        if guard:
            assert ha.services.calls == [
                ("number", "set_value", {"entity_id": "number.session", "value": 10})
            ]
            assert client.get_current_limit() == dict.fromkeys(Phase, 10)
            for value in (10, 8):
                attrs = ha.states["number.session"].attributes
                ha.states["number.session"] = FakeState(
                    str(value), {**attrs, "confirmed_current": value}
                )
                await timers[0](None)
                assert client.get_current_limit() == dict.fromkeys(Phase, value)
            assert len(ha.services.calls) == 1
            ha.states["number.session"].attributes["min"] = 0
            await client.set_current_limit(dict.fromkeys(Phase, 5))
            if backend == "ocpp":
                ha.states["sensor.status"].state = "SuspendedEVSE"
                ha.states["number.session"].state = "0"
                ha.states["number.session"].attributes["confirmed_current"] = 0
            else:
                ha.states["binary_sensor.enabled"].state = "off"
                ha.states["switch.control"].state = "off"
            await timers[0](None)
            assert client.get_current_limit() == dict.fromkeys(Phase, 5)
            await client.set_current_limit(dict.fromkeys(Phase, 9))
            assert client.get_current_limit() == dict.fromkeys(Phase, 9)
            assert ha.services.calls[-1][2]["value"] == 9
        else:
            assert not ha.services.calls
        await client.async_unload()
        assert not timers

    asyncio.run(run())


def test_late_limit_task_cannot_rearm_after_unload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ha = FakeHA()
    timers: list[Any] = []
    client = make_client(monkeypatch, ha, timers)

    async def run() -> None:
        await client.async_setup()
        ha.services.gate.clear()
        first = asyncio.create_task(client.set_current_limit({Phase.L1: 10}))
        await asyncio.sleep(0)
        tick = asyncio.create_task(timers[0](None))
        late = asyncio.create_task(client.set_current_limit({Phase.L1: 14}))
        await client.async_unload()
        ha.services.gate.set()
        await asyncio.gather(first, tick, late)
        assert [data["value"] for _, _, data in ha.services.calls] == [10]
        assert not client.can_charge()

    asyncio.run(run())


def test_idle_client_checks_live_permission(monkeypatch: pytest.MonkeyPatch) -> None:
    ha = FakeHA()
    client = make_client(monkeypatch, ha, [])
    asyncio.run(client.async_setup())
    assert client.can_charge()
    ha.states[hand_over(ha)].state = "off"
    assert not client.can_charge()
