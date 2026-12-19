import asyncio
import json
import subprocess
import sys
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from chargeutils.energy import (
    ExternalManager,
    Message,
    Source,
    Supply,
    evcc,
    hsem,
    negotiate,
    openems,
    telemetry,
)
from chargeutils.model import Action, DeclinedBudget, Outcome, Reason, Result
from chargeutils.simulator import Simulator, utcnow

AC = Supply(3, 230)
STAMP = utcnow()
AGE = timedelta(seconds=30)
CHANNEL = "edge/edge0/channel/evcs0/SetChargePowerLimit"
POWER = Message(CHANNEL, "6900", STAMP, False)
ON = Message("garage/enable", "true", STAMP, False)
AMPS = Message("garage/maxcurrent", "10", STAMP, False)
ATTRS = {"unit_of_measurement": "A", "phase_topology": "three_phase_balanced"}


@pytest.mark.parametrize("source", list(Source))
@pytest.mark.parametrize("profile", ["matter", "ocpp"])
def test_offline_cli(source: Source, profile: str) -> None:
    sample = Path(__file__).parents[1] / "examples" / "planners" / f"{source}.json"
    command = Path(sys.executable).with_name("evchargectl")
    output = json.loads(
        subprocess.check_output(
            [str(command), "negotiate", source, "--profile", profile],
            input=sample.read_bytes(),
            timeout=10,
        )
    )
    assert output["source"] == source
    assert output["budget_w"] == 6900
    assert output["actions"] == ["limit"]
    assert output["outcome"] == "accepted"
    assert output["evidence"] == "within_limit"


@pytest.mark.parametrize("value", ["unknown", "unavailable", "0"])
def test_hsem_zero_stops(value: str) -> None:
    sim = Simulator(clock=lambda: STAMP)
    ceiling = hsem(value, {}, AC)
    manager = ExternalManager(ceiling, sim.context, revision=1, expires_at=STAMP + AGE)
    result = asyncio.run(negotiate(sim, sim.target, manager, now=STAMP))
    assert result == manager.response
    assert result and result.observation and result.observation.power_w == 0
    assert [cmd.action for cmd in sim.sent] == [Action.STOP]
    assert asyncio.run(negotiate(sim, sim.target, manager, now=STAMP)) is None


def test_hsem_topology() -> None:
    assert hsem("10", {**ATTRS, "restored": True}, AC).watts == 0
    assert (
        hsem("10", {**ATTRS, "phase_topology": "single_phase"}, Supply(1, 230)).watts
        == 2300
    )
    with pytest.raises(ValueError):
        hsem("10", ATTRS, Supply(1, 230))
    with pytest.raises(ValueError):
        hsem("10", {**ATTRS, "phase_topology": "three_phase_switchable"}, AC)


@pytest.mark.parametrize(
    "bad",
    [
        replace(POWER, topic=CHANNEL.replace("evcs0", "evcs1")),
        replace(POWER, topic=CHANNEL.replace("SetChargePowerLimit", "ActivePower")),
        replace(POWER, retained=True),
        replace(POWER, received_at=STAMP - AGE),
        replace(POWER, received_at=STAMP + AGE),
        replace(POWER, payload="null"),
        replace(POWER, payload="-1"),
        replace(POWER, payload="1.5"),
    ],
)
def test_openems_invalid_delivery(bad: Message) -> None:
    with pytest.raises(ValueError):
        openems(bad, channel=CHANNEL, now=STAMP, max_age=AGE)


def test_evcc_disable_overrides_high_maximum() -> None:
    ceiling = evcc(
        replace(ON, payload="false"), AMPS, AC, prefix="garage", now=STAMP, max_age=AGE
    )
    assert ceiling.watts == 0
    with pytest.raises(ValueError):
        evcc(ON, None, AC, prefix="garage", now=STAMP, max_age=AGE)
    with pytest.raises(ValueError):
        evcc(
            ON,
            replace(AMPS, retained=True),
            AC,
            prefix="garage",
            now=STAMP,
            max_age=AGE,
        )


def test_expiry_uses_oldest_message() -> None:
    maximum = replace(AMPS, received_at=STAMP - timedelta(seconds=29))
    ceiling = evcc(ON, maximum, AC, prefix="garage", now=STAMP, max_age=AGE)
    sim = Simulator(clock=lambda: STAMP)
    manager = ExternalManager(ceiling, sim.context, revision=1, expires_at=STAMP + AGE)
    assert manager.budget.expires_at == STAMP + timedelta(seconds=1)
    result = asyncio.run(
        negotiate(sim, sim.target, manager, now=manager.budget.expires_at)
    )
    assert result and result.decision == DeclinedBudget(manager.budget, Reason.EXPIRED)
    assert not sim.sent


def test_refuse_new_owner() -> None:
    sim = Simulator(clock=lambda: STAMP)
    manager = ExternalManager(
        hsem("10", ATTRS, AC), sim.context, revision=1, expires_at=STAMP + AGE
    )
    sim.change_session()
    result = asyncio.run(negotiate(sim, sim.target, manager, now=STAMP))
    assert result and result.decision == DeclinedBudget(
        manager.budget, Reason.STALE_CONTEXT
    )
    assert not sim.sent


def test_refuse_low_budget_with_actual_draw_visible() -> None:
    sim = Simulator(clock=lambda: STAMP)
    request = openems(
        replace(POWER, payload="3000"), channel=CHANNEL, now=STAMP, max_age=AGE
    )
    manager = ExternalManager(request, sim.context, revision=1, expires_at=STAMP + AGE)
    result = asyncio.run(negotiate(sim, sim.target, manager, now=STAMP))
    assert result and result.decision == DeclinedBudget(
        manager.budget, Reason.OUT_OF_RANGE
    )
    assert result.observation and result.observation.power_w == 11040
    assert not sim.sent


def test_uncertain_reply_and_observation_are_independent() -> None:
    sim = Simulator(clock=lambda: STAMP, reply=Outcome.UNKNOWN)
    manager = ExternalManager(
        hsem("10", ATTRS, AC), sim.context, revision=1, expires_at=STAMP + AGE
    )
    result = asyncio.run(negotiate(sim, sim.target, manager, now=STAMP))
    assert (
        result
        and isinstance(result.decision, Result)
        and result.decision.outcome is Outcome.UNKNOWN
    )
    assert result.observation and telemetry(Source.EVCC, result.observation) == {
        "status": "C",
        "power": 6900,
        "enabled": True,
    }
    assert len(sim.sent) == 1
