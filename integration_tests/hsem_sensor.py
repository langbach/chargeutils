"""Use the upstream HSEM sensor with a synthetic coordinator cycle."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace

import pytest
from custom_components.hsem.custom_sensors.ev_charger_current_limit_sensor import (
    HSEMEVChargerCurrentLimitSensor,
)

from chargeutils.energy import ExternalManager, Supply, hsem, negotiate
from chargeutils.model import Action
from chargeutils.simulator import Simulator, utcnow


@pytest.mark.parametrize(
    ("success", "watts", "expected"),
    [(True, 6990, 6900), (True, 0, 0), (False, 6990, 0)],
)
def test_hsem(success: bool, watts: int, expected: int) -> None:
    now = utcnow()
    cfg = SimpleNamespace(ev_planned_load_charger_phase_topology="three_phase_balanced")
    slot = SimpleNamespace(start=now, ev_charger_calculated_power=watts)
    data = SimpleNamespace(
        cfg=cfg, hourly_recommendation=slot, hourly_recommendations=[slot]
    )
    coordinator = SimpleNamespace(data=data, last_update_success=success)
    sensor = HSEMEVChargerCurrentLimitSensor(
        SimpleNamespace(entry_id="fixture"), coordinator
    )
    attrs = {
        **sensor.extra_state_attributes,
        "unit_of_measurement": sensor.native_unit_of_measurement,
    }
    ceiling = hsem(str(sensor.native_value), attrs, Supply(3, 230))
    assert ceiling.watts == expected
    sim = Simulator()
    manager = ExternalManager(
        ceiling, sim.context, revision=1, expires_at=now + timedelta(seconds=30)
    )
    response = asyncio.run(negotiate(sim, sim.target, manager, now=now))
    assert (
        response and response.observation and response.observation.power_w == expected
    )
    assert sim.sent[0].action is (Action.LIMIT if expected else Action.STOP)
