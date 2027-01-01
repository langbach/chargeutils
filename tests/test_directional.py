from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from chargeutils.directional import (
    ChargingActivity,
    DirectionCapabilities,
    EnergyDirection,
    OutletPower,
    PowerCapabilities,
    PowerEnvelope,
    PowerProfile,
    PowerRequest,
)
from chargeutils.model import Action, Capabilities, Context, Reason, Snapshot, Target

BIDIRECTIONAL = PowerCapabilities(
    vehicle=PowerProfile.V2H, charger=PowerProfile.V2H, installation=PowerProfile.V2H
)

NOW = datetime(2026, 12, 30, tzinfo=UTC)
AGE = timedelta(seconds=10)
IN = EnergyDirection.CHARGE
OUT = EnergyDirection.DISCHARGE
CTX = Context(Target("station", "1"), "first")
CAP = DirectionCapabilities(
    actions=frozenset({Action.START, Action.LIMIT, Action.STOP}),
    guarded_send=True,
    min_power_w=500,
    max_power_w=5000,
    power_step_w=100,
    bounded_start=True,
)
IDLE = OutletPower(
    capabilities=BIDIRECTIONAL,
    home_demand_w=2000,
    snapshot=Snapshot(
        CTX,
        Capabilities(),
        NOW,
        connected=True,
        power_w=0,
        charging_activity=ChargingActivity.IDLE,
    ),
    envelope=PowerEnvelope(max_charge_w=4000, max_discharge_w=2000),
    revision=1,
    expires_at=NOW + AGE,
    charge=CAP,
    discharge=replace(CAP, min_power_w=200, power_step_w=200),
)
START = IDLE.start(direction=OUT, target_w=2000)


def check(request: PowerRequest, current: OutletPower) -> Reason | None:
    return request.blocked_by(current, now=NOW, max_age=AGE)


@pytest.mark.parametrize(
    "direction,watts,activity",
    [
        (IN, 4000, ChargingActivity.CHARGING),
        (OUT, -2000, ChargingActivity.DISCHARGING),
    ],
)
def test_directional_lifecycle(
    direction: EnergyDirection, watts: int, activity: ChargingActivity
) -> None:
    opposite = IN if direction == OUT else OUT
    idle = replace(IDLE, start_allowed=direction)
    start = idle.start(direction=direction, target_w=abs(watts))
    assert check(start, idle) is None
    assert check(start, IDLE) == Reason.UNGUARDED
    assert check(start, replace(idle, start_allowed=opposite)) == Reason.UNGUARDED
    active = replace(
        idle,
        snapshot=replace(
            idle.snapshot,
            context=replace(CTX, session_id="tx"),
            power_w=watts,
            charging_activity=activity,
        ),
    )
    assert check(start, active) == Reason.STALE_CONTEXT
    assert (
        check(active.start(direction=direction, target_w=1000), active)
        == Reason.STALE_CONTEXT
    )
    change = active.set_target(direction=direction, target_w=1000)
    assert check(change, active) is None
    assert (
        check(active.set_target(direction=opposite, target_w=1000), active)
        == Reason.STALE_CONTEXT
    )
    assert (
        check(
            change, replace(active, snapshot=replace(active.snapshot, power_w=-watts))
        )
        == Reason.STALE_CONTEXT
    )
    assert (
        check(
            change,
            replace(
                active, snapshot=replace(active.snapshot, charging=direction == OUT)
            ),
        )
        == Reason.STALE_CONTEXT
    )
    zero = replace(active, envelope=PowerEnvelope(max_charge_w=0, max_discharge_w=0))
    assert check(change, zero) == Reason.OUT_OF_RANGE
    assert check(active.stop(direction=direction), zero) is None
    assert check(active.stop(direction=opposite), zero) == Reason.STALE_CONTEXT
    unknown = replace(zero, snapshot=replace(zero.snapshot, charging_activity=None))
    assert unknown.charging_activity is None
    assert check(active.stop(direction=direction), unknown) is None


def test_revalidate_at_dispatch() -> None:
    idle = replace(IDLE, start_allowed=OUT)
    assert check(START, replace(idle, revision=2)) == Reason.SUPERSEDED
    assert check(START, replace(idle, expires_at=NOW)) == Reason.EXPIRED
    assert check(replace(START, expires_at=NOW), idle) == Reason.EXPIRED
    assert check(START, replace(idle, discharge=None)) == Reason.UNSUPPORTED
    assert (
        check(START, replace(idle, discharge=replace(CAP, bounded_start=False)))
        == Reason.UNSUPPORTED
    )
    assert (
        check(START, replace(idle, discharge=replace(CAP, guarded_send=False)))
        == Reason.UNGUARDED
    )
    assert (
        check(START, replace(idle, discharge=replace(CAP, power_step_w=None)))
        == Reason.UNSUPPORTED
    )
    assert (
        check(START, replace(idle, discharge=replace(CAP, actions=frozenset())))
        == Reason.UNSUPPORTED
    )
    assert check(idle.stop(direction=OUT), idle) == Reason.STALE_CONTEXT
    assert (
        check(idle.set_target(direction=OUT, target_w=2000), idle)
        == Reason.STALE_CONTEXT
    )
    for target in [100, 300, 2200]:
        assert (
            check(idle.start(direction=OUT, target_w=target), idle)
            == Reason.OUT_OF_RANGE
        )
    assert (
        check(
            START,
            replace(idle, envelope=PowerEnvelope(max_charge_w=4000, max_discharge_w=0)),
        )
        == Reason.OUT_OF_RANGE
    )
    for activity in [None, ChargingActivity.CHARGING, ChargingActivity.DISCHARGING]:
        changed = replace(idle.snapshot, charging_activity=activity)
        assert check(START, replace(idle, snapshot=changed)) == Reason.STALE_CONTEXT
    for observation in [
        replace(idle.snapshot, context=replace(CTX, epoch="next")),
        replace(idle.snapshot, context=replace(CTX, target=Target("station", "2"))),
        replace(idle.snapshot, connected=None),
        replace(idle.snapshot, charging=True),
        replace(idle.snapshot, power_w=-1),
        replace(idle.snapshot, power_w=False),
        replace(idle.snapshot, observed_at=NOW - AGE),
        replace(idle.snapshot, observed_at=NOW + AGE),
    ]:
        assert check(START, replace(idle, snapshot=observation)) == Reason.STALE_CONTEXT


def test_invalid_requests() -> None:
    for watts in [-1, True]:
        with pytest.raises(ValueError):
            PowerEnvelope(max_charge_w=0, max_discharge_w=watts)
    for bad_target in [None, True, 0, -1000]:
        with pytest.raises(ValueError):
            replace(START, target_w=bad_target)
    station = replace(CTX, target=Target("station", None))
    with pytest.raises(ValueError, match="Expected an outlet"):
        replace(
            IDLE,
            snapshot=replace(IDLE.snapshot, context=station, charging_activity=None),
        )
    with pytest.raises(ValueError):
        replace(START, context=station)
    with pytest.raises(ValueError):
        replace(START, requested_action=Action.CLEAR)
    with pytest.raises(ValueError):
        replace(START, requested_action=Action.STOP)
    with pytest.raises(ValueError):
        replace(START, direction="charge")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        replace(IDLE, start_allowed="discharge")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        replace(IDLE.snapshot, charging_activity="idle")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        replace(IDLE, discharge=Capabilities())  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        replace(CAP, actions=frozenset({"start"}))  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        IDLE.envelope.ceiling("charge")  # type: ignore[arg-type]


def test_core_rechecks_permissions_even_with_a_discharge_adapter() -> None:
    idle = replace(IDLE, start_allowed=OUT)
    assert (
        check(START, replace(idle, capabilities=PowerCapabilities()))
        is Reason.UNSUPPORTED
    )
    assert check(START, replace(idle, home_demand_w=None)) is Reason.OUT_OF_RANGE
    for value in (True, -1):
        with pytest.raises(ValueError):
            replace(idle, home_demand_w=value)
    with pytest.raises(ValueError):
        replace(idle, capabilities=None)  # type: ignore[arg-type]


def test_repeated_hour_checks_both_deadlines_and_observation_age() -> None:
    from zoneinfo import ZoneInfo

    zone = ZoneInfo("Europe/Copenhagen")
    now = datetime(2026, 10, 25, 2, 30, tzinfo=zone, fold=1)
    earlier = now.replace(fold=0)
    expired = earlier.replace(minute=59)
    state = replace(
        IDLE,
        start_allowed=OUT,
        expires_at=now.replace(hour=3),
        snapshot=replace(IDLE.snapshot, observed_at=now),
    )
    request = state.start(direction=OUT, target_w=2000)

    def verify(r: PowerRequest, s: OutletPower) -> Reason | None:
        return r.blocked_by(s, now=now, max_age=AGE)

    assert verify(request, state) is None
    assert verify(replace(request, expires_at=expired), state) is Reason.EXPIRED
    assert verify(request, replace(state, expires_at=expired)) is Reason.EXPIRED
    stale = replace(state, snapshot=replace(state.snapshot, observed_at=earlier))
    assert verify(request, stale) is Reason.STALE_CONTEXT
