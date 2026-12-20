"""Offline tests for separated evidence of effect, stale re-reads, and start binding."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from test_home_assistant import TARGET, FakeHA, FakeState, hand_over

from chargeutils.home_assistant import Handoff, OcppAdapter, ProfileType
from chargeutils.model import Action, Capabilities, Command, Context, Outcome, Snapshot
from chargeutils.simulator import Simulator
from chargeutils.verify import (
    PowerEvidence,
    ProtocolStatus,
    Request,
    Sample,
    Verdict,
    assess,
    bind_start_session,
    judge,
    protocol_status_from_outcome,
    sample_from_reading,
)

T0 = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
CTX = Context(TARGET, "epoch-a", "42")
IDLE_CTX = Context(TARGET, "epoch-idle", None)


def make_sample(
    seconds: int,
    *,
    ctx: Context = CTX,
    connected: bool | None = True,
    charging: bool | None = True,
    ma: int | None = None,
    offered_w: int | None = None,
    power_w: int | None = None,
    source_seconds: int | None = None,
    updated_seconds: int | None = None,
    power_source_seconds: int | None = None,
    generation: int | None = None,
) -> Sample:
    snap = Snapshot(
        ctx,
        Capabilities(),
        T0 + timedelta(seconds=seconds),
        connected=connected,
        charging=charging,
        power_w=power_w,
        current_limit_ma=ma,
    )
    return Sample(
        snap,
        source_at=(
            T0 + timedelta(seconds=source_seconds)
            if source_seconds is not None
            else None
        ),
        updated_at=(
            T0 + timedelta(seconds=updated_seconds)
            if updated_seconds is not None
            else None
        ),
        power_source_at=(
            T0 + timedelta(seconds=power_source_seconds)
            if power_source_seconds is not None
            else None
        ),
        offered_power_w=offered_w,
        charger_generation=generation,
    )


def test_keeps_ha_reply_protocol_offered_limit_and_measured_power_apart() -> None:
    req = Request(CTX, T0, T0 + timedelta(seconds=90), watts=6900)
    # HA returned, charger reports offered 6900 W, but car is drawing 7500 W (above limit!).
    samples = [
        make_sample(
            20,
            offered_w=6900,
            power_w=7500,
            source_seconds=20,
            power_source_seconds=20,
        )
    ]
    result = assess(
        req,
        samples,
        now=T0 + timedelta(seconds=30),
        ha_reply=Handoff.HA_COMPLETED,
    )
    assert result.ha_reply is Handoff.HA_COMPLETED
    # HA completing a service call is NEVER protocol acceptance.
    assert result.protocol_acceptance is ProtocolStatus.NOT_OBSERVED
    assert result.offered_limit_w == 6900
    assert result.measured_power_w == 7500
    assert result.power_evidence is PowerEvidence.ABOVE_LIMIT
    assert result.verdict is Verdict.CONFIRMED

    # Idle car drawing 0 W without any offered limit cannot confirm the limit.
    idle_only = [make_sample(20, offered_w=None, power_w=0, power_source_seconds=20)]
    idle_res = assess(
        req,
        idle_only,
        now=T0 + timedelta(seconds=30),
        ha_reply=Handoff.HA_COMPLETED,
    )
    assert idle_res.offered_limit_w is None
    assert idle_res.measured_power_w == 0
    assert idle_res.power_evidence is PowerEvidence.WITHIN_LIMIT
    assert idle_res.verdict is Verdict.PENDING


def test_reread_of_same_old_value_is_not_evidence() -> None:
    req = Request(CTX, T0, T0 + timedelta(seconds=90), watts=6900)

    # Case 1: Pre-send already had 6900 W; post-send poll has same value, no source_at.
    reread_same = [
        make_sample(-10, offered_w=6900),
        make_sample(20, offered_w=6900),
    ]
    assert judge(req, reread_same, now=T0 + timedelta(seconds=30)) is Verdict.PENDING
    assert judge(req, reread_same, now=T0 + timedelta(seconds=100)) is Verdict.UNKNOWN

    # Case 2: Post-send poll carries pre-send source_at (old source timestamp).
    stale_source = [
        make_sample(25, offered_w=6900, source_seconds=-5),
    ]
    assert judge(req, stale_source, now=T0 + timedelta(seconds=30)) is Verdict.PENDING
    assert judge(req, stale_source, now=T0 + timedelta(seconds=100)) is Verdict.UNKNOWN

    # Case 3: Post-send poll carries unchanged pre-send HA updated_at.
    stale_updated = [
        make_sample(25, offered_w=6900, updated_seconds=-1),
    ]
    assert judge(req, stale_updated, now=T0 + timedelta(seconds=30)) is Verdict.PENDING
    assert judge(req, stale_updated, now=T0 + timedelta(seconds=100)) is Verdict.UNKNOWN

    # Case 4: Same source_at as pre-send sample repeated after send.
    same_source = [
        make_sample(-5, offered_w=6900, source_seconds=-5),
        make_sample(25, offered_w=6900, source_seconds=-5),
    ]
    assert judge(req, same_source, now=T0 + timedelta(seconds=100)) is Verdict.UNKNOWN

    # Case 5: Genuine fresh post-send source_at confirms even when value stays 6900 W.
    fresh_same_value = [
        make_sample(-5, offered_w=6900, source_seconds=-5),
        make_sample(25, offered_w=6900, source_seconds=25),
    ]
    assert (
        judge(req, fresh_same_value, now=T0 + timedelta(seconds=30))
        is Verdict.CONFIRMED
    )


def test_source_time_required_for_measured_power_evidence() -> None:
    req = Request(CTX, T0, T0 + timedelta(seconds=90), watts=6900)
    # Pre-send power source_at is ignored even when observed_at is post-send.
    stale_power = [
        make_sample(
            20,
            offered_w=6900,
            source_seconds=20,
            power_w=6800,
            power_source_seconds=-10,
        )
    ]
    res = assess(
        req,
        stale_power,
        now=T0 + timedelta(seconds=30),
        ha_reply=Handoff.HA_COMPLETED,
    )
    assert res.verdict is Verdict.CONFIRMED
    assert res.measured_power_w is None
    assert res.power_evidence is PowerEvidence.UNKNOWN

    # Fresh post-send power source_at is accepted.
    fresh_power = [
        make_sample(
            20,
            offered_w=6900,
            source_seconds=20,
            power_w=6800,
            power_source_seconds=18,
        )
    ]
    res2 = assess(
        req,
        fresh_power,
        now=T0 + timedelta(seconds=30),
        ha_reply=Handoff.HA_COMPLETED,
    )
    assert res2.measured_power_w == 6800
    assert res2.power_evidence is PowerEvidence.WITHIN_LIMIT


def test_timeout_and_protocol_rejection_cannot_confirm() -> None:
    req = Request(CTX, T0, T0 + timedelta(seconds=90), watts=6900)
    matching = [
        make_sample(
            20,
            offered_w=6900,
            power_w=6800,
            source_seconds=20,
            power_source_seconds=20,
        )
    ]
    # HA timeout: verdict stays UNKNOWN, while offered/measured readings stay visible.
    ha_timeout = assess(
        req, matching, now=T0 + timedelta(seconds=30), ha_reply=Handoff.UNKNOWN
    )
    assert ha_timeout.ha_reply is Handoff.UNKNOWN
    assert ha_timeout.protocol_acceptance is ProtocolStatus.NOT_OBSERVED
    assert ha_timeout.verdict is Verdict.UNKNOWN
    assert ha_timeout.offered_limit_w == 6900
    assert ha_timeout.measured_power_w == 6800

    # Protocol timeout: verdict stays UNKNOWN.
    proto_timeout = assess(
        req,
        matching,
        now=T0 + timedelta(seconds=30),
        protocol_acceptance=protocol_status_from_outcome(Outcome.UNKNOWN),
    )
    assert proto_timeout.protocol_acceptance is ProtocolStatus.UNKNOWN
    assert proto_timeout.verdict is Verdict.UNKNOWN

    # Protocol rejection: NOT_CONFIRMED.
    proto_rejected = assess(
        req,
        matching,
        now=T0 + timedelta(seconds=30),
        protocol_acceptance=protocol_status_from_outcome(Outcome.REJECTED),
    )
    assert proto_rejected.protocol_acceptance is ProtocolStatus.REJECTED
    assert proto_rejected.verdict is Verdict.NOT_CONFIRMED

    # NOT_SENT cannot confirm.
    not_sent = assess(
        req, matching, now=T0 + timedelta(seconds=30), ha_reply=Handoff.NOT_SENT
    )
    assert not_sent.verdict is Verdict.UNKNOWN


def test_reconnect_and_reused_transaction_id_report_context_changed() -> None:
    # Limit request: reconnect with reused transaction id ("42") changes epoch.
    limit_req = Request(CTX, T0, T0 + timedelta(seconds=90), watts=6900)
    reused_epoch = Context(TARGET, "epoch-b", "42")
    res = assess(
        limit_req,
        [make_sample(20, ctx=reused_epoch, offered_w=6900, source_seconds=20)],
        now=T0 + timedelta(seconds=30),
        ha_reply=Handoff.HA_COMPLETED,
    )
    assert res.verdict is Verdict.CONTEXT_CHANGED
    assert res.bound_context is None

    # Start request: reused transaction id ("42") from prior_session_ids cannot bind.
    start_req = Request(
        IDLE_CTX,
        T0,
        T0 + timedelta(seconds=90),
        action=Action.START,
        prior_session_ids=frozenset({"42"}),
        charger_generation=3,
    )
    reused_start = [
        make_sample(
            20, ctx=Context(TARGET, "epoch-b", "42"), charging=True, generation=3
        )
    ]
    assert (
        judge(start_req, reused_start, now=T0 + timedelta(seconds=30))
        is Verdict.CONTEXT_CHANGED
    )

    # Start request: charger reconnect (generation 3 -> 4) cannot bind.
    reconnected_start = [
        make_sample(
            20, ctx=Context(TARGET, "epoch-b", "43"), charging=True, generation=4
        )
    ]
    assert (
        judge(start_req, reconnected_start, now=T0 + timedelta(seconds=30))
        is Verdict.CONTEXT_CHANGED
    )

    # Start request: unplug (connected=False) then replug cannot bind.
    unplugged_then_started = [
        make_sample(10, ctx=IDLE_CTX, connected=False, charging=False, generation=3),
        make_sample(
            30,
            ctx=Context(TARGET, "epoch-b", "43"),
            connected=True,
            charging=True,
            generation=3,
        ),
    ]
    assert (
        judge(start_req, unplugged_then_started, now=T0 + timedelta(seconds=40))
        is Verdict.CONTEXT_CHANGED
    )

    # Start request without session id (e.g. Matter replug changing epoch): CONTEXT_CHANGED.
    replug_no_session = [
        make_sample(20, ctx=Context(TARGET, "epoch-b", None), charging=True)
    ]
    assert (
        judge(start_req, replug_no_session, now=T0 + timedelta(seconds=30))
        is Verdict.CONTEXT_CHANGED
    )


def test_legitimate_session_change_at_start_binds_before_confirming() -> None:
    start_req = Request(
        IDLE_CTX,
        T0,
        T0 + timedelta(seconds=90),
        action=Action.START,
        prior_session_ids=frozenset({"41"}),
        charger_generation=3,
    )
    new_ctx = Context(TARGET, "epoch-b", "43")

    # Step 1: New session appears while still ramping (charging=False) -> bound, PENDING.
    s1 = make_sample(
        15,
        ctx=new_ctx,
        connected=True,
        charging=False,
        power_w=0,
        power_source_seconds=15,
        generation=3,
    )
    bound, changed = bind_start_session(start_req, [s1], now=T0 + timedelta(seconds=20))
    assert not changed and bound == new_ctx
    pending = assess(
        start_req,
        [s1],
        now=T0 + timedelta(seconds=20),
        ha_reply=Handoff.HA_COMPLETED,
    )
    assert pending.verdict is Verdict.PENDING
    assert pending.bound_context == new_ctx
    assert pending.power_evidence is PowerEvidence.IDLE

    # Step 2: Same bound session begins charging -> CONFIRMED with bound_context.
    s2 = make_sample(
        45,
        ctx=new_ctx,
        connected=True,
        charging=True,
        power_w=6900,
        source_seconds=45,
        power_source_seconds=45,
        generation=3,
    )
    confirmed = assess(
        start_req,
        [s1, s2],
        now=T0 + timedelta(seconds=50),
        ha_reply=Handoff.HA_COMPLETED,
    )
    assert confirmed.verdict is Verdict.CONFIRMED
    assert confirmed.bound_context == new_ctx
    assert confirmed.measured_power_w == 6900
    assert confirmed.power_evidence is PowerEvidence.CHARGING
    assert confirmed.ha_reply is Handoff.HA_COMPLETED
    assert confirmed.protocol_acceptance is ProtocolStatus.NOT_OBSERVED

    # Step 3: If a second competing session appears afterwards -> CONTEXT_CHANGED.
    s3 = make_sample(
        55,
        ctx=Context(TARGET, "epoch-c", "44"),
        connected=True,
        charging=True,
        generation=3,
    )
    ambiguous = assess(
        start_req,
        [s1, s2, s3],
        now=T0 + timedelta(seconds=60),
        ha_reply=Handoff.HA_COMPLETED,
    )
    assert ambiguous.verdict is Verdict.CONTEXT_CHANGED
    assert ambiguous.bound_context is None


def test_start_binding_end_to_end_with_ocpp_adapter_and_simulator() -> None:
    # End-to-end OCPP adapter: Preparing -> START -> Charging with new transaction_id.
    ha = FakeHA()
    old_time = datetime.now(UTC) - timedelta(seconds=60)
    ha.states["sensor.status"] = FakeState("Preparing", last_changed=old_time)
    ha.states["switch.control"] = FakeState("off", last_changed=old_time)
    ha.states["number.session_power"] = FakeState("unavailable", last_changed=old_time)
    clock_now = datetime.now(UTC)
    adapter = OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        clock=lambda: clock_now,
        session_power="number.session_power",
        charge_control="switch.control",
        power="sensor.power",
        allow_manual=True,
        manual_guard=hand_over(ha),
        phases=3,
        profile_type=ProfileType.WATTS,
    )
    before = adapter.read()
    assert before.snapshot.context.session_id is None
    handoff = asyncio.run(adapter.request_switch(before.snapshot.context, Action.START))
    assert handoff is Handoff.HA_COMPLETED
    sent_at = datetime.now(UTC)
    req = Request(
        before.snapshot.context,
        sent_at,
        sent_at + timedelta(seconds=90),
        action=Action.START,
        prior_session_ids=frozenset({"42"}),
        baseline=sample_from_reading(before, for_action=True),
    )

    # Re-reading the unchanged Preparing state is not evidence.
    stale_reread = sample_from_reading(adapter.read(), for_action=True)
    mid = assess(
        req,
        [stale_reread],
        now=sent_at + timedelta(seconds=10),
        ha_reply=handoff,
    )
    assert mid.verdict is Verdict.PENDING

    # Charger transitions to Charging with fresh transaction_id=43.
    after_time = sent_at + timedelta(seconds=20)
    ha.states["sensor.status"] = FakeState(
        "Charging",
        {"source_timestamp": after_time.isoformat()},
        last_changed=after_time,
    )
    ha.states["switch.control"] = FakeState("on", last_changed=after_time)
    ha.states["number.session_power"] = FakeState(
        "6900",
        {
            "unit_of_measurement": "W",
            "min": 4140,
            "max": 11040,
            "step": 1,
            "confirmed_power": 6900,
            "transaction_id": 43,
            "charger_generation": 3,
        },
        last_changed=after_time,
    )
    clock_now = after_time
    fresh = sample_from_reading(adapter.read(), for_action=True)
    final = assess(
        req,
        [stale_reread, fresh],
        now=sent_at + timedelta(seconds=25),
        ha_reply=handoff,
    )
    assert final.verdict is Verdict.CONFIRMED
    assert final.bound_context is not None
    assert final.bound_context.session_id == "43"
    assert final.protocol_acceptance is ProtocolStatus.NOT_OBSERVED

    # Simulator protocol acceptance vs reused session id.
    now = T0
    sim = Simulator(clock=lambda: now)
    initial = asyncio.run(sim.snapshot(sim.target))
    cmd = Command(initial.context, 1, Action.LIMIT, now + timedelta(seconds=60), 6900)
    sim_res = asyncio.run(sim.apply(cmd))
    now = T0 + timedelta(seconds=5)
    after_sim = asyncio.run(sim.snapshot(sim.target))
    sim_req = Request(initial.context, T0, T0 + timedelta(seconds=60), watts=6900)
    sim_assessment = assess(
        sim_req,
        [Sample(after_sim, source_at=now, power_source_at=now, offered_power_w=6900)],
        now=now,
        protocol_acceptance=protocol_status_from_outcome(sim_res.outcome),
    )
    assert sim_assessment.ha_reply is None
    assert sim_assessment.protocol_acceptance is ProtocolStatus.ACCEPTED
    assert sim_assessment.verdict is Verdict.CONFIRMED
    assert sim_assessment.measured_power_w == 6900
    assert sim_assessment.power_evidence is PowerEvidence.WITHIN_LIMIT

    # Simulator change_session reuses transaction_id "42" with new epoch -> CONTEXT_CHANGED.
    sim.change_session()
    now = T0 + timedelta(seconds=10)
    after_reconnect = asyncio.run(sim.snapshot(sim.target))
    reconnect_assessment = assess(
        sim_req,
        [Sample(after_reconnect, source_at=now, offered_power_w=6900)],
        now=now,
        protocol_acceptance=protocol_status_from_outcome(sim_res.outcome),
    )
    assert reconnect_assessment.verdict is Verdict.CONTEXT_CHANGED


def test_request_validation_for_watts_and_generation() -> None:
    with pytest.raises(ValueError):
        Request(CTX, T0, T0 + timedelta(seconds=10), watts=0)
    with pytest.raises(ValueError):
        Request(CTX, T0, T0 + timedelta(seconds=10), milliamps=10000, watts=6900)
    with pytest.raises(ValueError):
        Request(
            CTX,
            T0,
            T0 + timedelta(seconds=10),
            action=Action.START,
            charger_generation=-1,
        )
    with pytest.raises(ValueError):
        Request(
            CTX,
            T0,
            T0 + timedelta(seconds=10),
            action=Action.START,
            expected_session_id=" ",
        )


def test_review_untimed_mismatch_and_measurement_are_not_evidence() -> None:
    req = Request(CTX, T0, T0 + timedelta(seconds=90), watts=6900)
    samples = [make_sample(t, offered_w=11040, power_w=6800) for t in (-10, 20)]
    result = assess(req, samples, now=T0 + timedelta(seconds=100))
    assert result.verdict is Verdict.UNKNOWN
    assert result.offered_limit_w is result.measured_power_w is None
    assert result.power_evidence is PowerEvidence.UNKNOWN


def test_stale_limit_cannot_date_meter_or_hide_a_fresh_measurement() -> None:
    req = Request(CTX, T0, T0 + timedelta(seconds=90), watts=6900)
    stale = make_sample(10, offered_w=6900, source_seconds=-1, power_w=7500)
    fresh = make_sample(
        20, offered_w=6900, source_seconds=-1, power_w=6800, power_source_seconds=19
    )
    late = make_sample(
        91, offered_w=6900, source_seconds=91, power_w=7500, power_source_seconds=91
    )
    result = assess(req, [stale, fresh, late], now=T0 + timedelta(seconds=100))
    assert result.verdict is Verdict.UNKNOWN
    assert result.offered_limit_w is None
    assert result.measured_power_w == 6800
    assert result.power_evidence is PowerEvidence.WITHIN_LIMIT


def test_invalid_or_future_evidence_is_not_confirmation() -> None:
    for invalid in (-1, True):
        with pytest.raises(ValueError):
            make_sample(1, offered_w=invalid)
        with pytest.raises(ValueError):
            make_sample(1, generation=invalid)
    request = Request(CTX, T0, T0 + timedelta(seconds=60), watts=6900)
    stale = make_sample(10, offered_w=6900, source_seconds=5, updated_seconds=-1)
    future = make_sample(40, offered_w=6900, source_seconds=35)
    result = assess(request, [stale, future], now=T0 + timedelta(seconds=30))
    assert result.verdict is Verdict.PENDING
    assert result.offered_limit_w is None


def test_generation_change_invalidates_matching_limit() -> None:
    request = Request(
        CTX, T0, T0 + timedelta(seconds=30), watts=6900, charger_generation=3
    )
    sample = make_sample(4, offered_w=6900, source_seconds=3, generation=4)
    assert (
        assess(request, [sample], now=T0 + timedelta(seconds=5)).verdict
        is Verdict.CONTEXT_CHANGED
    )


def test_reverted_offer_invalidates_earlier_match() -> None:
    from dataclasses import replace

    request = Request(CTX, T0, T0 + timedelta(seconds=60), milliamps=10000)
    samples = [
        replace(make_sample(t, ma=ma), changed_at=T0 + timedelta(seconds=t))
        for t, ma in [(-1, 12000), (5, 10000), (10, 12000)]
    ]
    result = assess(request, samples, now=T0 + timedelta(seconds=65))
    assert result.verdict is Verdict.NOT_CONFIRMED
    assert result.offered_limit_ma == 12000


def test_reading_selects_only_the_requested_channel() -> None:
    from chargeutils.home_assistant import Reading

    for profile in (ProfileType.WATTS, ProfileType.AMPS):
        r = Reading(
            make_sample(1, ma=10000).snapshot,
            None,
            None,
            confirmed_power_limit_w=6900,
            profile_type=profile,
            read_at=T0 + timedelta(seconds=4),
        )
        sample = sample_from_reading(r)
        assert sample.snapshot.observed_at == T0 + timedelta(seconds=4)
        assert sample.offered_power_w == (
            6900 if profile is ProfileType.WATTS else None
        )
        assert sample.snapshot.current_limit_ma == (
            10000 if profile is ProfileType.AMPS else None
        )
        action = sample_from_reading(r, for_action=True)
        assert action.snapshot.current_limit_ma is action.offered_power_w is None


def test_start_rejects_replayed_id_from_pre_dispatch_samples() -> None:
    req = Request(IDLE_CTX, T0, T0 + timedelta(seconds=60), action=Action.START)
    result = assess(
        req,
        [
            make_sample(-20, ctx=CTX),
            make_sample(-10, ctx=IDLE_CTX),
            make_sample(3, ctx=CTX, source_seconds=2),
        ],
        now=T0 + timedelta(seconds=4),
    )
    assert result.verdict is Verdict.CONTEXT_CHANGED


def test_generation_loss_and_conflict_invalidate_measurements() -> None:
    from dataclasses import replace

    request = Request(
        CTX, T0, T0 + timedelta(seconds=30), watts=6900, charger_generation=3
    )
    sample = make_sample(4, offered_w=6900, source_seconds=3, generation=3)
    for changed in (
        replace(sample, transaction_conflict=True),
        replace(sample, charger_generation=None),
    ):
        assert (
            assess(request, [changed], now=T0 + timedelta(seconds=5)).verdict
            is Verdict.CONTEXT_CHANGED
        )


def test_other_outlet_can_share_the_same_transaction_number() -> None:
    from chargeutils.model import Target

    req = Request(IDLE_CTX, T0, T0 + timedelta(seconds=60), action=Action.START)
    other = Context(Target("garage", "2"), "epoch-a", "42")
    result = assess(
        req,
        [make_sample(-10, ctx=other), make_sample(3, ctx=CTX, source_seconds=2)],
        now=T0 + timedelta(seconds=4),
    )
    assert result.verdict is Verdict.CONFIRMED


def test_first_observed_generation_pins_a_pending_limit() -> None:
    req = Request(CTX, T0, T0 + timedelta(seconds=30), watts=6900)
    samples = [
        make_sample(2, generation=3),
        make_sample(5, generation=4, offered_w=6900, source_seconds=4),
    ]
    assert (
        assess(req, samples, now=T0 + timedelta(seconds=6)).verdict
        is Verdict.CONTEXT_CHANGED
    )


def test_unsent_outcome_cannot_be_confirmed_by_matching_state() -> None:
    req = Request(CTX, T0, T0 + timedelta(seconds=30), watts=6900)
    result = assess(
        req,
        [make_sample(4, offered_w=6900, source_seconds=3)],
        now=T0 + timedelta(seconds=6),
        protocol_acceptance=protocol_status_from_outcome(Outcome.NOT_SENT),
    )
    assert result.verdict is Verdict.UNKNOWN


def test_expected_session_must_arrive_before_confirmation() -> None:
    req = Request(
        IDLE_CTX,
        T0,
        T0 + timedelta(seconds=30),
        action=Action.START,
        expected_session_id="43",
    )
    first = make_sample(2, ctx=IDLE_CTX, source_seconds=1)
    assert (
        assess(req, [first], now=T0 + timedelta(seconds=3)).verdict is Verdict.PENDING
    )
    for tx, expected in [("42", Verdict.CONTEXT_CHANGED), ("43", Verdict.CONFIRMED)]:
        second = make_sample(5, ctx=Context(TARGET, "b", tx), source_seconds=4)
        assert (
            assess(req, [first, second], now=T0 + timedelta(seconds=6)).verdict
            is expected
        )


def test_known_generation_cannot_bridge_an_unrelated_idle_epoch() -> None:
    from chargeutils.home_assistant import OcppSnapshot

    req = Request(
        IDLE_CTX,
        T0,
        T0 + timedelta(seconds=30),
        action=Action.START,
        charger_generation=3,
    )
    observations = []
    for t, tx in [(1, None), (3, "43")]:
        now = T0 + timedelta(seconds=t)
        snap = OcppSnapshot(
            Context(TARGET, "new", tx),
            Capabilities(),
            now,
            connected=True,
            charging=True,
        )
        observations.append(
            Sample(snap, charger_generation=3, source_at=now, transaction_at=now)
        )
    assert (
        assess(req, observations, now=T0 + timedelta(seconds=4)).verdict
        is Verdict.CONTEXT_CHANGED
    )


def test_first_observed_connection_binds_without_baseline() -> None:
    from chargeutils.home_assistant import OcppSnapshot

    req = Request(IDLE_CTX, T0, T0 + timedelta(seconds=30), action=Action.START)
    observations = []
    for t, ctx, epoch in [(1, IDLE_CTX, "a"), (3, Context(TARGET, "new", "43"), "b")]:
        now = T0 + timedelta(seconds=t)
        snap = OcppSnapshot(ctx, Capabilities(), now, connected=True, charging=True)
        observations.append(
            Sample(
                snap,
                charger_generation=3,
                source_at=now,
                transaction_at=now,
                connection_epoch=epoch,
            )
        )
    assert (
        assess(req, observations, now=T0 + timedelta(seconds=4)).verdict
        is Verdict.CONTEXT_CHANGED
    )
    assert (
        assess(req, observations[1:], now=T0 + timedelta(seconds=4)).verdict
        is Verdict.CONTEXT_CHANGED
    )
