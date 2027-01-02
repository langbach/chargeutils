import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from chargeutils.directional import (
    ChargingActivity,
    EnergyDirection,
    PowerCapabilities,
    PowerEnvelope,
    PowerProfile,
)
from chargeutils.model import Outcome, Reason
from chargeutils.simulator import DirectionalSimulator

BIDIRECTIONAL = PowerCapabilities(
    vehicle=PowerProfile.V2H, charger=PowerProfile.V2H, installation=PowerProfile.V2H
)

IN = EnergyDirection.CHARGE
OUT = EnergyDirection.DISCHARGE
LIMITS = PowerEnvelope(max_charge_w=5000, max_discharge_w=2000)
ZERO = PowerEnvelope(max_charge_w=0, max_discharge_w=0)


@pytest.mark.parametrize("first,second", [(IN, OUT), (OUT, IN)])
def test_round_trip(first: EnergyDirection, second: EnergyDirection) -> None:
    async def run() -> None:
        sim = DirectionalSimulator(
            capabilities=BIDIRECTIONAL,
            home_demand_w=2000,
        )
        sessions = set()
        for direction in (first, second):
            importing = direction is IN
            opposite = OUT if importing else IN
            sign = 1 if importing else -1
            watts = 5000 if importing else 2000
            idle = sim.read()
            assert idle.charging_activity is ChargingActivity.IDLE
            assert idle.snapshot.power_w == 0
            assert idle.snapshot.context.session_id is None
            assert idle.start_allowed is None
            sim.configure(LIMITS)
            denied = sim.read().start(direction=direction, target_w=watts)
            assert (await sim.apply(denied)).reason is Reason.UNGUARDED
            sim.configure(LIMITS, start_allowed=direction)
            idle = sim.read()
            assert (
                sim.validate(idle.start(direction=direction, target_w=watts + 200))
                is Reason.OUT_OF_RANGE
            )
            start = idle.start(direction=direction, target_w=watts)
            assert (await sim.apply(start)).outcome is Outcome.ACCEPTED
            active = sim.read()
            assert active.start_allowed is None
            assert active.snapshot.power_w == watts * sign
            assert active.snapshot.charging is importing
            assert active.charging_activity is (
                ChargingActivity.CHARGING if importing else ChargingActivity.DISCHARGING
            )
            session = active.snapshot.context.session_id
            assert session and session not in sessions
            sessions.add(session)
            assert (await sim.apply(start)).reason is Reason.STALE_CONTEXT
            assert (
                await sim.apply(active.start(direction=opposite, target_w=2000))
            ).outcome is Outcome.NOT_SENT
            assert (
                await sim.apply(active.set_target(direction=opposite, target_w=2000))
            ).reason is Reason.STALE_CONTEXT
            assert (
                await sim.apply(active.stop(direction=opposite))
            ).reason is Reason.STALE_CONTEXT
            assert sim.read().snapshot.power_w == sign * watts
            limit = active.set_target(direction=direction, target_w=1600)
            assert (await sim.apply(limit)).outcome is Outcome.ACCEPTED
            assert (await sim.apply(limit)).reason is Reason.SUPERSEDED
            sim.configure(ZERO)
            limited = sim.read()
            assert limited.snapshot.context == active.snapshot.context
            assert limited.snapshot.power_w == sign * 1600
            assert (
                sim.validate(limited.set_target(direction=direction, target_w=1600))
                is Reason.OUT_OF_RANGE
            )
            assert (
                await sim.apply(limited.stop(direction=direction))
            ).outcome is Outcome.ACCEPTED
            assert sim.read().snapshot.power_w == 0
        assert len(sim.sent) == 6

    asyncio.run(run())


def test_wrong_direction_stop_traces_activity() -> None:
    sim = DirectionalSimulator(capabilities=BIDIRECTIONAL, home_demand_w=2000)
    sim.configure(LIMITS, start_allowed=OUT)
    start = sim.read().start(direction=OUT, target_w=2000)
    assert asyncio.run(sim.apply(start)).outcome is Outcome.ACCEPTED
    result = asyncio.run(sim.apply(sim.read().stop(direction=IN)))
    assert result.reason is Reason.STALE_CONTEXT
    trace = json.loads(json.dumps(sim.traces.records[-1]))
    context = next(step for step in trace["steps"] if step["step"] == "context")
    assert context["charging_activity"] == "discharging"


@pytest.mark.parametrize("reply", [Outcome.UNKNOWN, Outcome.REJECTED])
def test_unconfirmed_start(reply: Outcome) -> None:
    sim = DirectionalSimulator(
        capabilities=BIDIRECTIONAL, home_demand_w=2000, reply=reply
    )
    sim.configure(LIMITS, start_allowed=OUT)
    start = sim.read().start(direction=OUT, target_w=2000)
    result = asyncio.run(sim.apply(start))
    assert result.outcome is reply and result.sent_at is not None
    assert sim.read().snapshot.power_w == (-2000 if reply is Outcome.UNKNOWN else 0)
    assert sim.read().start_allowed is None
    assert sim.validate(start) is not None


def test_pending_start() -> None:
    async def run() -> None:
        now = datetime(2026, 1, 1, tzinfo=UTC)
        sim = DirectionalSimulator(
            capabilities=BIDIRECTIONAL, home_demand_w=2000, clock=lambda: now
        )
        for reason in (Reason.STALE_CONTEXT, Reason.SUPERSEDED, Reason.EXPIRED):
            sim.configure(LIMITS, start_allowed=OUT)
            sim.pause()
            start = sim.read().start(direction=OUT, target_w=2000)
            pending = asyncio.create_task(sim.apply(start))
            await asyncio.sleep(0)
            if reason is Reason.STALE_CONTEXT:
                sim.change_session()
                assert sim.read().envelope == ZERO and sim.read().start_allowed is None
            elif reason is Reason.SUPERSEDED:
                sim.configure(LIMITS)
                sim.configure(LIMITS, start_allowed=OUT)
            else:
                now = start.expires_at
            sim.resume()
            assert (await pending).reason is reason
            assert not sim.sent

    asyncio.run(run())


def test_latest_valid_request_wins() -> None:
    async def run() -> None:
        sim = DirectionalSimulator(
            capabilities=BIDIRECTIONAL,
            home_demand_w=2000,
        )
        sim.configure(LIMITS, start_allowed=OUT)
        sim.pause()
        state = sim.read()
        requests = [state.start(direction=OUT, target_w=w) for w in (2000, 1600, 1500)]
        waiting = asyncio.gather(*(sim.apply(r) for r in requests))
        await asyncio.sleep(0)
        sim.resume()
        older, newer, invalid = await waiting
        assert older.reason is Reason.SUPERSEDED
        assert newer.outcome is Outcome.ACCEPTED
        assert invalid.reason is Reason.OUT_OF_RANGE
        assert sim.sent == [requests[1]]
        assert sim.read().snapshot.power_w == -1600

    asyncio.run(run())


def test_invalid_permission() -> None:
    sim = DirectionalSimulator(
        capabilities=BIDIRECTIONAL,
        home_demand_w=2000,
    )
    with pytest.raises(ValueError):
        sim.configure(LIMITS, start_allowed="charge")  # type: ignore[arg-type]


def test_invalid_simulated_reply() -> None:
    with pytest.raises(ValueError):
        DirectionalSimulator(
            capabilities=BIDIRECTIONAL, home_demand_w=2000, reply=Outcome.NOT_SENT
        )


def test_stop_supersedes_queued_discharge_limit() -> None:
    async def run() -> None:
        sim = DirectionalSimulator(
            capabilities=BIDIRECTIONAL,
            home_demand_w=2000,
        )
        sim.configure(LIMITS, start_allowed=OUT)
        start = sim.read().start(direction=OUT, target_w=2000)
        await sim.apply(start)
        active = sim.read()
        sim.pause()
        stop = active.stop(direction=OUT)
        waiting = asyncio.gather(
            sim.apply(active.set_target(direction=OUT, target_w=1600)),
            sim.apply(stop),
        )
        await asyncio.sleep(0)
        sim.resume()
        limit_result, stop_result = await waiting
        assert limit_result.reason is Reason.SUPERSEDED
        assert stop_result.outcome is Outcome.ACCEPTED
        assert sim.sent == [start, stop]
        assert sim.read().charging_activity is ChargingActivity.IDLE

    asyncio.run(run())


def profile(p: PowerProfile) -> PowerCapabilities:
    return PowerCapabilities(vehicle=p, charger=p, installation=p)


@pytest.mark.parametrize("p", list(PowerProfile))
def test_capability_profiles(p: PowerProfile) -> None:
    async def run() -> None:
        sim = DirectionalSimulator(capabilities=profile(p), home_demand_w=1000)
        sim.configure(LIMITS, start_allowed=IN)
        assert (
            await sim.apply(sim.read().start(direction=IN, target_w=4000))
        ).outcome is Outcome.ACCEPTED
        assert sim.grid_w == 5000
        assert (
            await sim.apply(sim.read().stop(direction=IN))
        ).outcome is Outcome.ACCEPTED
        assert sim.grid_w == 1000
        if p is PowerProfile.G2V:
            assert sim.read().discharge is None
            assert sim.read().discharge_ceiling_w == 0
            with pytest.raises(ValueError):
                sim.configure(LIMITS, start_allowed=OUT)
            assert (
                sim.validate(sim.read().start(direction=OUT, target_w=1000))
                is Reason.UNSUPPORTED
            )
            return
        sim.configure(LIMITS, start_allowed=OUT)
        state = sim.read()
        high = state.start(direction=OUT, target_w=2000)
        if p is PowerProfile.V2H:
            assert (await sim.apply(high)).reason is Reason.OUT_OF_RANGE
            assert sim.grid_w == 1000
        assert (
            await sim.apply(state.start(direction=OUT, target_w=1000))
        ).outcome is Outcome.ACCEPTED
        assert sim.grid_w == 0
        with pytest.raises(ValueError):
            sim.configure(LIMITS, capabilities=profile(PowerProfile.G2V))
        with pytest.raises(ValueError):
            sim.configure(LIMITS, home_demand_w=0)
        result = await sim.apply(sim.read().set_target(direction=OUT, target_w=2000))
        if p is PowerProfile.V2H:
            assert result.reason is Reason.OUT_OF_RANGE
            assert sim.grid_w == 0
        else:
            assert result.outcome is Outcome.ACCEPTED
            assert sim.grid_w == -1000
        sim.configure(ZERO)
        assert (
            await sim.apply(sim.read().stop(direction=OUT))
        ).outcome is Outcome.ACCEPTED
        assert sim.grid_w == 1000

    asyncio.run(run())


def test_each_boundary_can_restrict_and_invalidate_a_start() -> None:
    from dataclasses import replace

    full = profile(PowerProfile.V2G)
    sim = DirectionalSimulator()
    assert sim.read().capabilities.effective is PowerProfile.G2V
    for role in ("vehicle", "charger", "installation"):
        sim.configure(LIMITS, capabilities=full, start_allowed=OUT)
        pending = sim.read().start(direction=OUT, target_w=2000)
        assert sim.validate(pending) is None
        restricted = replace(full, **{role: PowerProfile.V2H})
        sim.configure(LIMITS, capabilities=restricted, start_allowed=OUT)
        assert sim.validate(pending) is Reason.SUPERSEDED
        assert sim.read().discharge_ceiling_w == 0
        assert (
            sim.validate(sim.read().start(direction=OUT, target_w=400))
            is Reason.OUT_OF_RANGE
        )
        sim.configure(LIMITS, capabilities=replace(full, **{role: PowerProfile.G2V}))
        assert sim.read().discharge is None
    with pytest.raises(ValueError):
        sim.configure(LIMITS, home_demand_w=-1)
    with pytest.raises(ValueError):
        PowerCapabilities(vehicle="v2g")  # type: ignore[arg-type]


def test_clock_change_preserves_sixty_second_lifetime() -> None:
    from zoneinfo import ZoneInfo

    zone = ZoneInfo("Europe/Copenhagen")
    now = datetime(2026, 10, 25, 2, 59, 30, tzinfo=zone)
    sim = DirectionalSimulator(clock=lambda: now)
    sim.configure(LIMITS, start_allowed=IN)
    start = sim.read().start(direction=IN, target_w=4000)
    assert start.expires_at.astimezone(UTC) - now.astimezone(UTC) == timedelta(
        seconds=60
    )
    now = now.replace(minute=0, second=29, fold=1)
    assert sim.validate(start) is None
    now = now.replace(second=30)
    assert sim.validate(start) is Reason.EXPIRED


def test_another_outlet_or_recreated_simulator_cannot_inherit_a_start() -> None:
    original = DirectionalSimulator()
    other = DirectionalSimulator()
    for sim in (original, other):
        sim.configure(LIMITS, start_allowed=IN)
    queued = original.read().start(direction=IN, target_w=4000)
    assert queued.revision == other.read().revision
    result = asyncio.run(other.apply(queued))
    assert result.outcome is Outcome.NOT_SENT
    assert result.reason is Reason.STALE_CONTEXT
    assert not other.sent
    assert asyncio.run(original.apply(queued)).outcome is Outcome.ACCEPTED


@pytest.mark.parametrize("direction", [IN, OUT])
@pytest.mark.parametrize("event", ["replug", "withdraw", "zero", "lower"])
def test_queued_start_and_later_replays(direction: EnergyDirection, event: str) -> None:
    async def run() -> None:
        begin = now = datetime(2026, 1, 1, tzinfo=UTC)
        backend = DirectionalSimulator(
            clock=lambda: now, capabilities=BIDIRECTIONAL, home_demand_w=2000
        )
        backend.configure(LIMITS, start_allowed=direction)
        # Keep the caller's observation frozen across the backend change.
        observed = backend.read()
        intent = observed.start(direction=direction, target_w=2000)
        backend.pause()
        pending = asyncio.create_task(backend.apply(intent))
        await asyncio.sleep(0)
        expected = Reason.SUPERSEDED
        if event == "replug":
            backend.change_session()
            backend.configure(LIMITS, start_allowed=direction)
            expected = Reason.STALE_CONTEXT
        elif event == "withdraw":
            backend.configure(LIMITS)
        elif event == "zero":
            backend.configure(ZERO, start_allowed=direction)
        else:
            backend.configure(
                PowerEnvelope(max_charge_w=1600, max_discharge_w=1600),
                start_allowed=direction,
            )
        backend.resume()
        result = await pending
        for second in (0, 29, 30, 31):
            now = begin + timedelta(seconds=second)
            if second:
                result = await backend.apply(intent)
            assert result.outcome is Outcome.NOT_SENT
            assert result.reason is expected
            assert result.sent_at is None
            assert not backend.sent
        if event != "replug":
            refused = backend.read().start(direction=direction, target_w=2000)
            assert (await backend.apply(refused)).reason is (
                Reason.UNGUARDED if event == "withdraw" else Reason.OUT_OF_RANGE
            )
            backend.configure(LIMITS, start_allowed=direction)
        assert not backend.sent
        fresh = backend.read().start(direction=direction, target_w=1600)
        assert (await backend.apply(fresh)).outcome is Outcome.ACCEPTED
        assert backend.sent == [fresh]
        assert backend.read().snapshot.power_w == (1600 if direction is IN else -1600)

    asyncio.run(run())


def test_late_start_reply_cannot_restore_an_old_connection() -> None:
    async def run() -> None:
        sim = DirectionalSimulator()
        sim.configure(LIMITS, start_allowed=IN)
        start = sim.read().start(direction=IN, target_w=4000)
        pending = asyncio.create_task(sim.apply(start))
        # The transport yields after accepting a command, before returning its reply.
        await asyncio.sleep(0)
        assert sim.sent == [start] and not pending.done()
        sim.change_session()
        sim.configure(LIMITS)
        replacement = sim.read()
        reply = await pending
        assert reply.outcome is Outcome.ACCEPTED and reply.request == start
        assert replacement.snapshot.context == sim.read().snapshot.context
        assert sim.read().charging_activity is ChargingActivity.IDLE
        assert sim.read().start_allowed is None
        assert (await sim.apply(start)).reason is Reason.STALE_CONTEXT
        assert sim.sent == [start]

    asyncio.run(run())


def test_refused_first_start_requires_new_permission_on_same_connection() -> None:
    async def run() -> None:
        sim = DirectionalSimulator(reply=Outcome.REJECTED)
        sim.configure(LIMITS, start_allowed=IN)
        first = sim.read().start(direction=IN, target_w=2000)
        assert (await sim.apply(first)).outcome is Outcome.REJECTED
        sim.reply = Outcome.ACCEPTED
        assert (await sim.apply(first)).reason is Reason.SUPERSEDED
        assert (
            sim.validate(sim.read().start(direction=IN, target_w=2000))
            is Reason.UNGUARDED
        )
        sim.configure(LIMITS, start_allowed=IN)
        retry = sim.read().start(direction=IN, target_w=2000)
        assert retry.context == first.context
        assert (await sim.apply(retry)).outcome is Outcome.ACCEPTED
        assert sim.sent == [first, retry]

    asyncio.run(run())
