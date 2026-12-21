"""One physical state may represent several different control outcomes."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from test_home_assistant import TARGET, FakeHA, FakeState, matter, ocpp

from chargeutils.home_assistant import Handoff, OcppSnapshot
from chargeutils.model import Action, Capabilities, Context, Operation
from chargeutils.verify import (
    ObservationWindow,
    Request,
    Sample,
    Verdict,
    sample_from_reading,
)

T = datetime(2030, 1, 1, tzinfo=UTC)
LATER = T + timedelta(seconds=1)
END = T + timedelta(seconds=30)
IDLE = Context(TARGET, "idle")
ACTIVE = Context(TARGET, "active", "42")


def transaction(
    ctx: Context, when: datetime, charging: bool, generation: int = 2
) -> Sample:
    return Sample(
        OcppSnapshot(
            ctx, Capabilities(), when, connected=True, charging=charging, power_w=0
        ),
        source_at=when,
        power_source_at=when,
        charger_generation=generation,
        transaction_at=when if ctx.session_id else None,
        connection_epoch="plugged",
    )


def test_suspension_is_not_a_stop() -> None:
    window = ObservationWindow(
        Request(
            ACTIVE, T, END, action=Action.STOP, baseline=transaction(ACTIVE, T, True)
        )
    )
    window.observe(transaction(ACTIVE, LATER, False))
    assert window.assess(now=LATER).verdict is Verdict.PENDING
    assert window.assess(now=END).verdict is not Verdict.CONFIRMED


def test_new_session_can_start_without_power() -> None:
    window = ObservationWindow(
        Request(IDLE, T, END, action=Action.START, baseline=transaction(IDLE, T, False))
    )
    window.observe(transaction(ACTIVE, LATER, False))
    result = window.assess(now=LATER)
    assert result.verdict is Verdict.CONFIRMED
    assert result.measured_power_w == 0
    assert result.bound_context == ACTIVE


@pytest.mark.parametrize("enable", [True, False])
def test_matter_requires_a_fresh_permission_transition(enable: bool) -> None:
    ha = FakeHA()
    before = "off" if enable else "on"
    after = "on" if enable else "off"
    ha.states["binary_sensor.enabled"] = FakeState(before, last_changed=T)
    adapter = matter(ha, start=True)
    now = T
    adapter._clock = lambda: now
    baseline = sample_from_reading(adapter.read(), for_action=True)
    request = Request(
        baseline.snapshot.context,
        T,
        END,
        action=Action.START if enable else Action.STOP,
        baseline=baseline,
    )
    window = ObservationWindow(request)
    now = LATER
    ha.states["binary_sensor.charging"] = FakeState("off", last_changed=now)
    window.observe(sample_from_reading(adapter.read(), for_action=True))
    assert window.assess(now=now).verdict is Verdict.PENDING
    now += timedelta(seconds=1)
    ha.states["binary_sensor.enabled"] = FakeState(after, last_changed=now)
    window.observe(sample_from_reading(adapter.read(), for_action=True))
    assert window.assess(now=now).verdict is Verdict.CONFIRMED


def test_explicit_stop_event_requires_the_exact_session_and_fresh_time() -> None:
    window = ObservationWindow(
        Request(
            ACTIVE, T, END, action=Action.STOP, baseline=transaction(ACTIVE, T, True)
        )
    )
    for context, end, receive in (
        (Context(TARGET, "old", "42"), LATER, LATER),
        (Context(TARGET, "active", "43"), LATER, LATER),
        (ACTIVE, T, LATER),
        (ACTIVE, END, LATER),
        (ACTIVE, LATER, END + timedelta(seconds=1)),
    ):
        window.observe_transaction_end(context, ended_at=end, observed_at=receive)
        assert window.assess(now=LATER).verdict is Verdict.PENDING
    window.observe_transaction_end(ACTIVE, ended_at=LATER, observed_at=LATER)
    assert window.assess(now=T).verdict is Verdict.PENDING
    assert window.assess(now=LATER).verdict is Verdict.CONFIRMED


@pytest.mark.parametrize(
    "next_state",
    [
        transaction(IDLE, LATER, False),
        transaction(ACTIVE, LATER, False, generation=3),
    ],
)
def test_lost_transaction_or_reconnect_never_proves_stop(next_state: Sample) -> None:
    window = ObservationWindow(
        Request(
            ACTIVE, T, END, action=Action.STOP, baseline=transaction(ACTIVE, T, True)
        )
    )
    window.observe(next_state)
    window.observe_transaction_end(ACTIVE, ended_at=LATER, observed_at=LATER)
    assert window.assess(now=LATER).verdict is Verdict.CONTEXT_CHANGED


def test_wrong_operation_never_reaches_a_switch() -> None:
    ha = FakeHA()
    for adapter, unsupported, supported in (
        (matter(ha), Operation.STOP_TRANSACTION, Operation.DISABLE_CHARGING),
        (ocpp(ha), Operation.DISABLE_CHARGING, Operation.STOP_TRANSACTION),
    ):
        context = adapter.read().snapshot.context
        ha.services.calls.clear()
        assert (
            asyncio.run(adapter.request_operation(context, unsupported))
            is Handoff.NOT_SENT
        )
        assert (
            asyncio.run(adapter.dispatch(context, action=Action.CLEAR))
            is Handoff.NOT_SENT
        )
        assert not ha.services.calls
        assert (
            asyncio.run(adapter.request_operation(context, supported))
            is Handoff.HA_COMPLETED
        )
        assert ha.services.calls == [
            ("switch", "turn_off", {"entity_id": "switch.control"})
        ]


def test_no_matter_confirmation_from_a_restored_permission() -> None:
    ha = FakeHA()
    adapter = matter(ha)
    now = T
    adapter._clock = lambda: now
    baseline = sample_from_reading(adapter.read(), for_action=True)
    window = ObservationWindow(
        Request(
            baseline.snapshot.context, T, END, action=Action.STOP, baseline=baseline
        )
    )
    now = LATER
    ha.states["binary_sensor.enabled"] = FakeState(
        "off", {"restored": True}, last_changed=LATER
    )
    window.observe(sample_from_reading(adapter.read(), for_action=True))
    assert window.assess(now=END).verdict is Verdict.UNKNOWN


def test_limit_timestamps_cannot_confirm_actions() -> None:
    ha = FakeHA()
    permission = matter(ha).read()
    assert permission.snapshot.enabled is True
    assert sample_from_reading(permission).snapshot.enabled is None
    session = ocpp(ha).read()
    assert session.transaction_at is not None
    assert sample_from_reading(session).transaction_at is None
