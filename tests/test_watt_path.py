"""Offline tests for the explicit Watt path (W = A * phases * 230)."""

from __future__ import annotations

import asyncio

import pytest
from test_home_assistant import TARGET, FakeHA, FakeState, hand_over

from chargeutils.home_assistant import (
    Handoff,
    MatterAdapter,
    OcppAdapter,
    PowerRange,
    ProfilePurpose,
    ProfileType,
    amps_to_watts,
    watt_limit_for_ceiling,
)


def watt_ocpp(
    ha: FakeHA,
    *,
    phases: int | None = 3,
    profile_type: ProfileType | str | None = ProfileType.WATTS,
    include_current: bool = True,
    manual: bool = True,
    guard: str | None = "input_boolean.manual",
) -> OcppAdapter:
    if guard is not None:
        ha.states.setdefault(guard, FakeState("on"))
    ha.states.setdefault(
        "number.session_power",
        FakeState(
            "11040",
            {
                "unit_of_measurement": "W",
                "min": 4140,
                "max": 11040,
                "step": 1,
                "confirmed_power": 11040,
                "transaction_id": 42,
                "charger_generation": 3,
                "charging_profile_purpose": ProfilePurpose.TX_PROFILE,
            },
        ),
    )
    return OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        session_current="number.session" if include_current else None,
        session_power="number.session_power",
        charge_control="switch.control",
        power="sensor.power",
        allow_manual=manual,
        manual_guard=guard,
        phases=phases,
        profile_type=profile_type,
    )


def test_amps_to_watts_and_ceiling_math() -> None:
    assert amps_to_watts(10, phases=3) == 6900
    assert amps_to_watts(10, phases=1) == 2300
    assert amps_to_watts(10, phases=None) is None
    assert amps_to_watts(10, phases=2) is None
    assert amps_to_watts(0, phases=3) is None
    assert amps_to_watts(-6, phases=3) is None
    assert amps_to_watts(True, phases=3) is None

    three_phase = PowerRange(4140, 11040, 1)
    assert watt_limit_for_ceiling(6900, phases=3, power_range=three_phase) == 6900
    assert watt_limit_for_ceiling(7000, phases=3, power_range=three_phase) == 6900
    assert watt_limit_for_ceiling(6899, phases=3, power_range=three_phase) == 6210
    assert watt_limit_for_ceiling(4140, phases=3, power_range=three_phase) == 4140
    # Never rounds up past a requested ceiling below minimum.
    assert watt_limit_for_ceiling(4139, phases=3, power_range=three_phase) is None
    assert watt_limit_for_ceiling(3000, phases=3, power_range=three_phase) is None
    # Out of range above maximum is refused.
    assert watt_limit_for_ceiling(11041, phases=3, power_range=three_phase) is None
    # Unknown or invalid phases refused.
    assert watt_limit_for_ceiling(6900, phases=None, power_range=three_phase) is None
    assert watt_limit_for_ceiling(6900, phases=2, power_range=three_phase) is None
    assert watt_limit_for_ceiling(0, phases=3, power_range=three_phase) is None

    # Coarse step in W: steps down to a valid W = A * phases * 230 multiple, never up.
    stepped = PowerRange(4200, 11040, 100)
    assert watt_limit_for_ceiling(7000, phases=3, power_range=stepped) == 6900
    assert watt_limit_for_ceiling(6800, phases=3, power_range=stepped) is None


def test_watt_only_charger_sends_watts_and_blocks_amps() -> None:
    ha = FakeHA()
    adapter = watt_ocpp(ha, phases=3, profile_type=ProfileType.WATTS)
    reading = adapter.read()
    assert reading.profile_type is ProfileType.WATTS
    assert reading.adjustable_power == PowerRange(4140, 11040, 1)
    assert reading.adjustable_current is None
    assert reading.confirmed_power_limit_w == 11040

    # A value in A must never be sent to a W-only charger.
    assert (
        asyncio.run(adapter.request_current(reading.snapshot.context, 10000))
        is Handoff.NOT_SENT
    )
    assert not ha.services.calls

    # Ceiling of 7000 W floors to 10 A * 3 * 230 = 6900 W (never exceeds ceiling).
    assert (
        asyncio.run(adapter.request_power(reading.snapshot.context, 7000))
        is Handoff.HA_COMPLETED
    )
    assert ha.services.calls == [
        ("number", "set_value", {"entity_id": "number.session_power", "value": 6900})
    ]

    # Explicit whole-amp conversion to W also sends W, never A, and respects ceiling.
    assert (
        asyncio.run(
            adapter.request_power_for_amps(reading.snapshot.context, 8, ceiling_w=5520)
        )
        is Handoff.HA_COMPLETED
    )
    assert ha.services.calls[-1] == (
        "number",
        "set_value",
        {"entity_id": "number.session_power", "value": 5520},
    )
    assert (
        asyncio.run(
            adapter.request_power_for_amps(reading.snapshot.context, 10, ceiling_w=6500)
        )
        is Handoff.NOT_SENT
    )
    assert len(ha.services.calls) == 2


def test_watt_only_ocpp_works_without_session_current_entity() -> None:
    ha = FakeHA()
    adapter = watt_ocpp(ha, phases=1, include_current=False)
    ha.states["number.session_power"].attributes.update(
        {"min": 1380, "max": 3680, "step": 230, "confirmed_power": 3680}
    )
    reading = adapter.read()
    assert reading.snapshot.context.session_id == "42"
    assert reading.confirmed_power_limit_w == 3680
    assert (
        asyncio.run(adapter.request_power(reading.snapshot.context, 2400))
        is Handoff.HA_COMPLETED
    )
    assert ha.services.calls == [
        ("number", "set_value", {"entity_id": "number.session_power", "value": 2300})
    ]


def test_entity_declared_watt_profile_blocks_amp_writes() -> None:
    ha = FakeHA()
    ha.states["number.session"].attributes["charging_rate_unit"] = "W"
    adapter = OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        session_current="number.session",
        allow_manual=True,
        manual_guard=hand_over(ha),
    )
    reading = adapter.read()
    assert reading.profile_type is ProfileType.WATTS
    assert reading.adjustable_current is None
    assert (
        asyncio.run(adapter.request_current(reading.snapshot.context, 10000))
        is Handoff.NOT_SENT
    )
    assert not ha.services.calls


def test_refuses_when_phase_count_is_unknown() -> None:
    ha = FakeHA()
    adapter = watt_ocpp(ha, phases=None, profile_type=ProfileType.WATTS)
    reading = adapter.read()
    assert reading.adjustable_power is None
    ctx = reading.snapshot.context
    assert asyncio.run(adapter.request_power(ctx, 6900)) is Handoff.NOT_SENT
    assert asyncio.run(adapter.request_power_for_amps(ctx, 10)) is Handoff.NOT_SENT
    assert not ha.services.calls


@pytest.mark.parametrize(
    ("configured", "attr_value"),
    [
        (None, None),
        (None, "unknown"),
        (None, "A"),
        (ProfileType.AMPS, None),
        (ProfileType.WATTS, "A"),
        (ProfileType.WATTS, "unknown"),
    ],
)
def test_refuses_when_profile_type_is_unknown_or_not_watts(
    configured: ProfileType | None, attr_value: str | None
) -> None:
    ha = FakeHA()
    adapter = watt_ocpp(ha, phases=3, profile_type=configured)
    if attr_value is not None:
        ha.states["number.session_power"].attributes["profile_type"] = attr_value
    reading = adapter.read()
    assert reading.adjustable_power is None
    assert (
        asyncio.run(adapter.request_power(reading.snapshot.context, 6900))
        is Handoff.NOT_SENT
    )
    assert not ha.services.calls


@pytest.mark.parametrize(
    "purpose",
    [
        ProfilePurpose.CHARGE_POINT_MAX_PROFILE,
        ProfilePurpose.TX_DEFAULT_PROFILE,
        "unknown",
        "",
        None,
    ],
)
def test_never_uses_station_maximum_or_default_profile_as_session_limit(
    purpose: str | None,
) -> None:
    ha = FakeHA()
    adapter = watt_ocpp(ha, phases=3, profile_type=ProfileType.WATTS)
    ha.states["number.session_power"].attributes["charging_profile_purpose"] = purpose
    reading = adapter.read()
    assert reading.adjustable_power is None
    assert reading.confirmed_power_limit_w is None
    assert (
        asyncio.run(adapter.request_power(reading.snapshot.context, 6900))
        is Handoff.NOT_SENT
    )
    assert not ha.services.calls


def test_watt_path_requires_bound_session_and_watt_unit() -> None:
    ha = FakeHA()
    adapter = watt_ocpp(
        ha, phases=3, profile_type=ProfileType.WATTS, include_current=False
    )
    del ha.states["number.session_power"].attributes["transaction_id"]
    ctx = adapter.read().snapshot.context
    assert adapter.read().adjustable_power is None
    assert asyncio.run(adapter.request_power(ctx, 6900)) is Handoff.NOT_SENT

    ha.states["number.session_power"].attributes["transaction_id"] = 42
    ha.states["number.session_power"].attributes["unit_of_measurement"] = "A"
    ctx = adapter.read().snapshot.context
    assert adapter.read().adjustable_power is None
    assert asyncio.run(adapter.request_power(ctx, 6900)) is Handoff.NOT_SENT
    assert not ha.services.calls


def test_session_metadata_conflict_fails_closed() -> None:
    ha = FakeHA()
    adapter = watt_ocpp(ha, phases=3, profile_type=ProfileType.WATTS)
    ha.states["number.session_power"].attributes["transaction_id"] = 99
    reading = adapter.read()
    assert reading.adjustable_power is None
    assert reading.adjustable_current is None
    assert (
        asyncio.run(adapter.request_power(reading.snapshot.context, 6900))
        is Handoff.NOT_SENT
    )
    assert not ha.services.calls


@pytest.mark.parametrize("guard_state", [None, "off", "unknown", "unavailable"])
def test_watt_path_respects_hand_over_guard(guard_state: str | None) -> None:
    ha = FakeHA()
    adapter = watt_ocpp(ha, phases=3, profile_type=ProfileType.WATTS, guard=None)
    assert (
        asyncio.run(adapter.request_power(adapter.read().snapshot.context, 6900))
        is Handoff.NOT_SENT
    )

    ha2 = FakeHA()
    adapter2 = watt_ocpp(ha2, include_current=False)
    ctx = adapter2.read().snapshot.context
    # Positive control proves this exact TxProfile is usable with permission.
    assert asyncio.run(adapter2.request_power(ctx, 6900)) is Handoff.HA_COMPLETED
    if guard_state is None:
        del ha2.states["input_boolean.manual"]
    else:
        ha2.states["input_boolean.manual"] = FakeState(guard_state)
    assert asyncio.run(adapter2.request_power(ctx, 6900)) is Handoff.NOT_SENT
    assert not ha.services.calls and len(ha2.services.calls) == 1


def test_matter_watt_path_and_invalid_constructor_args() -> None:
    ha = FakeHA()
    ha.states["number.power_limit"] = FakeState(
        "3680",
        {"unit_of_measurement": "W", "min": 1380, "max": 3680, "step": 230},
    )
    adapter = MatterAdapter(
        ha,
        TARGET,
        plug="binary_sensor.plug",
        charging="binary_sensor.charging",
        supply="binary_sensor.enabled",
        current_limit="number.session",
        power_limit="number.power_limit",
        allow_manual=True,
        manual_guard=hand_over(ha),
        phases=1,
        profile_type=ProfileType.WATTS,
    )
    reading = adapter.read()
    assert reading.adjustable_current is None
    assert reading.adjustable_power == PowerRange(1380, 3680, 230)
    from chargeutils.model import LimitMeaning, LimitUnit

    (watts,) = (
        limit for limit in reading.snapshot.limits if limit.unit is LimitUnit.WATT
    )
    assert watts.value == 3680 and watts.session is None
    assert watts.meaning is LimitMeaning.USER_MAXIMUM
    assert (
        asyncio.run(adapter.request_current(reading.snapshot.context, 10000))
        is Handoff.NOT_SENT
    )
    assert (
        asyncio.run(adapter.request_power(reading.snapshot.context, 2400))
        is Handoff.HA_COMPLETED
    )
    assert ha.services.calls == [
        ("number", "set_value", {"entity_id": "number.power_limit", "value": 2300})
    ]

    with pytest.raises(ValueError):
        OcppAdapter(ha, TARGET, status="sensor.status", phases=2)
    with pytest.raises(ValueError):
        OcppAdapter(ha, TARGET, status="sensor.status", profile_type="kW")


def test_mapped_station_number_cannot_borrow_current_session() -> None:
    ha = FakeHA()
    ha.states["number.station_max"] = FakeState(
        "11040",
        {
            "unit_of_measurement": "W",
            "min": 4140,
            "max": 11040,
            "step": 1,
            "confirmed_power": 11040,
        },
    )
    adapter = OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        session_current="number.session",
        session_power="number.station_max",
        allow_manual=True,
        manual_guard=hand_over(ha),
        phases=3,
        profile_type="W",
    )
    reading = adapter.read()
    assert reading.confirmed_power_limit_w is None
    assert (
        asyncio.run(adapter.request_power(reading.snapshot.context, 7000))
        is Handoff.NOT_SENT
    )
    assert not ha.services.calls


def test_current_target_needs_own_session_and_positive_amp_profile() -> None:
    ha = FakeHA()
    adapter = watt_ocpp(ha, profile_type=None)
    ctx = adapter.read().snapshot.context
    assert asyncio.run(adapter.request_current(ctx, 10000)) is Handoff.NOT_SENT
    attrs = ha.states["number.session"].attributes
    attrs["charging_rate_unit"] = "A"
    assert adapter.read().adjustable_current is not None
    del attrs["transaction_id"], attrs["charger_generation"]
    assert adapter.read().snapshot.current_limit_ma is None
    assert asyncio.run(adapter.request_current(ctx, 10000)) is Handoff.NOT_SENT
    assert not ha.services.calls


@pytest.mark.parametrize("phases", [1, 3])
@pytest.mark.parametrize("step", [1, 100, 230])
def test_every_whole_watt_ceiling(phases: int, step: int) -> None:
    limits = PowerRange(1380, 11040, step)
    best = None
    for ceiling in range(11042):
        if ceiling > limits.maximum_w:
            best = None
        elif (
            ceiling >= 1380
            and ceiling % (230 * phases) == 0
            and (ceiling - 1380) % step == 0
        ):
            best = ceiling
        assert (
            watt_limit_for_ceiling(ceiling, phases=phases, power_range=limits) == best
        )


def test_runtime_permission_and_pre_dispatch_checks() -> None:
    ha = FakeHA()
    adapter = watt_ocpp(ha)
    ctx = adapter.read().snapshot.context
    assert adapter.allow_manual
    assert adapter.configured_profile_type is ProfileType.WATTS
    assert adapter.phases == 3
    assert watt_limit_for_ceiling(7000, phases=3, power_range=None) == 6900
    assert asyncio.run(adapter.dispatch(ctx)) is Handoff.NOT_SENT
    assert (
        asyncio.run(adapter.dispatch(ctx, ma=10000, ceiling_w=6900)) is Handoff.NOT_SENT
    )
    adapter.set_manual(False)
    assert not adapter.allow_manual
    assert asyncio.run(adapter.request_power(ctx, 6900)) is Handoff.NOT_SENT
    adapter.set_manual(True)
    assert (
        asyncio.run(
            adapter.dispatch(
                ctx, ceiling_w=6900, on_send=lambda *_: adapter.set_manual(False)
            )
        )
        is Handoff.NOT_SENT
    )
    assert ha.services.calls == []


@pytest.mark.parametrize(
    "changes",
    [
        {"step": 0},
        {"min": -1},
        {"max": 4140},
        {"charging_rate_unit": 1},
        {"charging_rate_unit": "A", "profile_type": "W"},
    ],
)
def test_bad_limit_metadata_never_reaches_service(changes: dict[str, object]) -> None:
    ha = FakeHA()
    adapter = watt_ocpp(ha)
    ha.states["number.session_power"].attributes.update(changes)
    reading = adapter.read()
    assert reading.adjustable_power is None
    assert (
        asyncio.run(adapter.request_power(reading.snapshot.context, 6900))
        is Handoff.NOT_SENT
    )
    assert not ha.services.calls


def test_recheck_range_before_dispatch_and_do_not_retry_timeout() -> None:
    ha = FakeHA()
    adapter = watt_ocpp(ha)
    ctx = adapter.read().snapshot.context
    state = ha.states["number.session_power"]
    assert (
        asyncio.run(
            adapter.dispatch(
                ctx,
                ceiling_w=6900,
                on_send=lambda *_: state.attributes.update(max=6200),
            )
        )
        is Handoff.NOT_SENT
    )
    assert not ha.services.calls
    ha.services.timeout = True
    assert asyncio.run(adapter.request_power(ctx, 5520)) is Handoff.UNKNOWN
    assert len(ha.services.calls) == 1


def test_incompatible_large_watt_range() -> None:
    assert (
        watt_limit_for_ceiling(
            9999999999, phases=1, power_range=PowerRange(1, 9999999999, 2)
        )
        is None
    )
    assert (
        watt_limit_for_ceiling(7000, phases=1, power_range=PowerRange(0, 8000, 0))
        is None
    )


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("charger_generation", 3.0),
        ("charging_profile_purpose", "ChargePointMaxProfile"),
    ],
)
def test_invalid_profile_cannot_preserve_a_queued_command(
    field: str, bad: object
) -> None:
    async def run() -> None:
        ha = FakeHA()
        adapter = watt_ocpp(ha, include_current=False)
        context = adapter.read().snapshot.context
        ha.services.gate.clear()
        first = asyncio.create_task(adapter.request_power(context, 6900))
        await asyncio.sleep(0)
        second = asyncio.create_task(adapter.request_power(context, 5520))
        await asyncio.sleep(0)
        attrs = ha.states["number.session_power"].attributes
        original = attrs[field]
        attrs[field] = bad
        assert adapter.read().adjustable_power is None
        attrs[field] = original
        ha.services.gate.set()
        assert await first is Handoff.HA_COMPLETED
        assert await second is Handoff.NOT_SENT
        assert len(ha.services.calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize("tx", [True, False, 42.0, " "])
def test_malformed_transaction_never_authorizes_start(tx: object) -> None:
    from chargeutils.model import Action

    ha = FakeHA()
    adapter = watt_ocpp(ha, include_current=False)
    ha.states["number.session_power"].attributes["transaction_id"] = tx
    ha.states["sensor.status"] = FakeState("Occupied")
    ha.states["switch.control"] = FakeState("off")
    assert (
        asyncio.run(
            adapter.request_switch(adapter.read().snapshot.context, Action.START)
        )
        is Handoff.NOT_SENT
    )
    assert not ha.services.calls


def test_live_w_metadata_is_not_operator_permission() -> None:
    ha = FakeHA()
    adapter = watt_ocpp(ha, profile_type=None)
    ha.states["number.session_power"].attributes["charging_rate_unit"] = "W"
    reading = adapter.read()
    assert reading.profile_type is ProfileType.WATTS
    assert (
        asyncio.run(adapter.request_power(reading.snapshot.context, 7000))
        is Handoff.NOT_SENT
    )
    assert not ha.services.calls


@pytest.mark.parametrize(
    "transition", ["Available", "Finishing", "Preparing", "unavailable Preparing"]
)
def test_replug_cannot_reuse_previous_watt_profile(transition: str) -> None:
    ha = FakeHA()
    adapter = watt_ocpp(ha, include_current=False)
    for status in ("Charging", *transition.split(), "Occupied"):
        ha.states["sensor.status"] = FakeState(status)
        reading = adapter.read()
    assert (
        asyncio.run(adapter.request_power(reading.snapshot.context, 7000))
        is Handoff.NOT_SENT
    )
    assert not ha.services.calls
    ha.states["number.session_power"].attributes["transaction_id"] = 43
    fresh = adapter.read()
    assert (
        asyncio.run(adapter.request_power(fresh.snapshot.context, 7000))
        is Handoff.HA_COMPLETED
    )
    assert len(ha.services.calls) == 1


def test_replay_after_two_disconnects_is_not_a_new_session() -> None:
    ha = FakeHA()
    adapter = watt_ocpp(ha, include_current=False)
    for tx in (42, 43):
        ha.states["number.session_power"].attributes["transaction_id"] = tx
        for state in ("Charging", "Available"):
            ha.states["sensor.status"] = FakeState(state)
            adapter.read()
    ha.states["number.session_power"].attributes["transaction_id"] = 42
    ha.states["sensor.status"] = FakeState("Occupied")
    replay = adapter.read()
    assert replay.adjustable_power is None
    assert replay.transaction_conflict
    assert replay.transaction_at is None
    assert (
        asyncio.run(adapter.request_power(replay.snapshot.context, 7000))
        is Handoff.NOT_SENT
    )
    assert not ha.services.calls


@pytest.mark.parametrize("current", [False, True])
def test_reported_watt_limit(current: bool) -> None:
    from chargeutils.model import LimitMeaning, LimitUnit

    ha = FakeHA()
    adapter = watt_ocpp(ha, include_current=current)
    reading = adapter.read()
    assert reading.confirmed_power_limit_w == 11040
    limits = reading.snapshot.limits
    assert len(limits) == 1 + int(current)
    (watts,) = (limit for limit in limits if limit.unit is LimitUnit.WATT)
    assert watts.value == 11040
    assert watts.source == "number.session_power"
    assert watts.session == reading.snapshot.context
    assert watts.meaning is LimitMeaning.ACCEPTED_SETTING
    ha.states["number.session_power"].attributes["charging_profile_purpose"] = (
        "TxDefaultProfile"
    )
    assert not any(
        limit.unit is LimitUnit.WATT for limit in adapter.read().snapshot.limits
    )


def test_other_limit_cannot_hide_temporary_loss_of_power_source() -> None:
    async def run() -> None:
        ha = FakeHA()
        adapter = watt_ocpp(ha, include_current=True)
        ctx = adapter.read().snapshot.context
        ha.services.gate.clear()
        first = asyncio.create_task(adapter.request_power(ctx, 6900))
        await asyncio.sleep(0)
        second = asyncio.create_task(adapter.request_power(ctx, 5520))
        await asyncio.sleep(0)
        original = ha.states["number.session_power"]
        ha.states["number.session_power"] = FakeState("unavailable")
        assert adapter.read().adjustable_power is None
        ha.states["number.session_power"] = original
        ha.services.gate.set()
        assert await first is Handoff.HA_COMPLETED
        assert await second is Handoff.NOT_SENT
        assert len(ha.services.calls) == 1

    asyncio.run(run())


def test_invalid_profile_at_enqueue_cannot_become_authorized() -> None:
    async def run() -> None:
        ha = FakeHA()
        adapter = watt_ocpp(ha, include_current=False)
        valid = adapter.read().snapshot.context
        ha.services.gate.clear()
        first = asyncio.create_task(adapter.request_power(valid, 6900))
        await asyncio.sleep(0)
        attrs = ha.states["number.session_power"].attributes
        attrs["charging_profile_purpose"] = "ChargePointMaxProfile"
        invalid = adapter.read()
        assert invalid.adjustable_power is None
        queued = asyncio.create_task(
            adapter.request_power(invalid.snapshot.context, 5520)
        )
        await asyncio.sleep(0)
        attrs["charging_profile_purpose"] = "TxProfile"
        ha.services.gate.set()
        assert await first is Handoff.HA_COMPLETED
        assert await queued is Handoff.NOT_SENT
        assert len(ha.services.calls) == 1

    asyncio.run(run())


def test_fractional_overdraw_is_reported_above_limit() -> None:
    from datetime import UTC, datetime, timedelta

    from chargeutils.verify import (
        ObservationWindow,
        PowerEvidence,
        Request,
        sample_from_reading,
    )

    ha = FakeHA()
    adapter = watt_ocpp(ha, include_current=False)
    before = adapter.read()
    sent = datetime.now(UTC)
    window = ObservationWindow(
        Request(
            context=before.snapshot.context,
            sent_at=sent,
            deadline=sent + timedelta(seconds=90),
            watts=6900,
            baseline=sample_from_reading(before),
        )
    )
    for value, expected in (
        ("6.900000000000001", PowerEvidence.WITHIN_LIMIT),
        ("6.9004", PowerEvidence.ABOVE_LIMIT),
    ):
        ha.states["sensor.power"] = FakeState(
            value,
            {
                "unit_of_measurement": "kW",
                "source_timestamp": datetime.now(UTC).isoformat(),
            },
        )
        window.observe(sample_from_reading(adapter.read()))
        evidence = window.assess(now=datetime.now(UTC)).power_evidence
        assert evidence is expected
