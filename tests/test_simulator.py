import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from chargeutils.checks import propose_limit
from chargeutils.interfaces import Charger
from chargeutils.model import (
    Action,
    Budget,
    Command,
    DeclinedBudget,
    Outcome,
    Reason,
    Target,
)
from chargeutils.simulator import Profile, Simulator, replay


def limit(sim: Simulator, revision: int = 1, watts: int = 6900) -> Command:
    return Command(
        sim.context, revision, Action.LIMIT, sim.clock() + timedelta(seconds=30), watts
    )


@pytest.mark.parametrize("profile", list(Profile))
@pytest.mark.parametrize("reconnect", [True, False])
def test_replay(profile: Profile, reconnect: bool) -> None:
    sim = Simulator(profile)
    first, second = asyncio.run(replay(sim, reconnect=reconnect))
    assert first.reason is (Reason.STALE_CONTEXT if reconnect else Reason.SUPERSEDED)
    assert first.outcome is Outcome.NOT_SENT
    assert second.outcome is Outcome.ACCEPTED
    assert sim.sent == [second.command]


def test_expiry_while_paused() -> None:
    async def run() -> None:
        now = datetime(2026, 1, 1, tzinfo=UTC)
        sim = Simulator(clock=lambda: now)
        sim.pause()
        cmd = limit(sim)
        pending = asyncio.create_task(sim.apply(cmd))
        await asyncio.sleep(0)
        now = cmd.expires_at
        sim.resume()
        assert (await pending).reason is Reason.EXPIRED
        assert not sim.sent

    asyncio.run(run())


def test_delayed_reply_supersedes_queued_clear() -> None:
    async def run() -> None:
        sim = Simulator(reply_delay=0.01)
        first = limit(sim)
        clear = Command(sim.context, 2, Action.CLEAR, first.expires_at)
        last = limit(sim, 3, 8280)
        a, b, c = await asyncio.gather(
            sim.apply(first), sim.apply(clear), sim.apply(last)
        )
        assert a.outcome is c.outcome is Outcome.ACCEPTED
        assert b.reason is Reason.SUPERSEDED
        assert sim.sent == [first, last]
        assert (await sim.snapshot(sim.target)).power_w == 8280

    asyncio.run(run())


@pytest.mark.parametrize("profile", list(Profile))
def test_lifecycle(profile: Profile) -> None:
    async def run() -> None:
        sim = Simulator(profile)
        charger: Charger = sim
        cmd = limit(sim)
        assert sim.validate(cmd) is None
        assert (await charger.apply(cmd)).outcome is Outcome.ACCEPTED
        state = await charger.snapshot(sim.target)
        assert state.power_w == 6900
        assert state.current_limit_ma == (10000 if profile is Profile.MATTER else None)
        assert (await charger.apply(cmd)).reason is Reason.SUPERSEDED
        clear = Command(sim.context, 2, Action.CLEAR, cmd.expires_at)
        await charger.apply(clear)
        assert (await charger.snapshot(sim.target)).power_w == 11040
        stop = Command(sim.context, 1, Action.STOP, cmd.expires_at)
        await charger.apply(stop)
        assert (await charger.snapshot(sim.target)).power_w == 0
        assert (await charger.apply(cmd)).reason is Reason.STALE_CONTEXT
        start = Command(sim.context, 1, Action.START, cmd.expires_at)
        await charger.apply(start)
        assert (await charger.snapshot(sim.target)).charging
        with pytest.raises(ValueError):
            await charger.snapshot(Target("other", "2"))

    asyncio.run(run())


def test_profiles_and_invalid_proposal() -> None:
    sim = Simulator(Profile.MATTER)
    assert sim.validate(limit(sim, 2, 6901)) is Reason.OUT_OF_RANGE
    assert sim.validate(limit(sim)) is None
    sim = Simulator(Profile.OCPP)
    assert sim.validate(limit(sim, 2, 6901)) is None


@pytest.mark.parametrize("reply", [Outcome.UNKNOWN, Outcome.REJECTED])
def test_uncertain_reply_and_refusal(reply: Outcome) -> None:
    async def run() -> None:
        sim = Simulator(reply=reply)
        cmd = limit(sim)
        result = await sim.apply(cmd)
        assert result.outcome is reply
        assert (await sim.snapshot(sim.target)).power_w == (
            6900 if reply is Outcome.UNKNOWN else 11040
        )
        assert (await sim.apply(cmd)).reason is Reason.SUPERSEDED
        assert len(sim.sent) == 1

    asyncio.run(run())


def test_manager_can_see_whole_amp_steps_before_proposing() -> None:
    sim = Simulator(Profile.MATTER)
    state = asyncio.run(sim.snapshot(sim.target))
    assert state.capabilities.power_step_w == 690
    budget = Budget(sim.context, 1, 6901, limit(sim).expires_at)
    assert propose_limit(budget, state, now=state.observed_at) == DeclinedBudget(
        budget, Reason.OUT_OF_RANGE
    )
