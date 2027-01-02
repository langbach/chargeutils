"""Mapped service calls, their admission checks and fresh feedback."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest
from test_entity_adapter import OUTLET, State

from chargeutils.home_assistant import (
    CurrentRange,
    EntityAdapter,
    EntityCapabilities,
    Handoff,
    PowerRange,
)
from chargeutils.model import Action, Command, Operation, Outcome, Reason, Result
from chargeutils.verify import (
    ObservationWindow,
    PowerEvidence,
    Request,
    Verdict,
    sample_from_reading,
)

NOW = datetime(2030, 1, 1, tzinfo=UTC)
GUARD = "input_boolean.guard"
PLUG = "binary_sensor.connected"
SWITCH = "switch.paused"
LIMIT = "number.current"
PHASE = "number.phases"
AMPS: dict[str, object] = {
    "unit_of_measurement": "A",
    "min": 6.25,
    "max": 16.25,
    "step": 0.5,
}
WATTS: dict[str, object] = {
    "unit_of_measurement": "W",
    "min": 1200,
    "max": 8100,
    "step": 250,
}


class Rig:
    def __init__(self) -> None:
        self.now = NOW
        self.states = {
            GUARD: State("on"),
            PLUG: State("on"),
            SWITCH: State("on"),
            LIMIT: State("6.25", AMPS.copy()),
            PHASE: State("3.0"),
        }
        for state in self.states.values():
            state.last_updated = NOW
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.feedback: Callable[[], None] | None = None

    async def async_call(
        self, domain: str, service: str, data: dict[str, object], /, *, blocking: bool
    ) -> None:
        assert blocking
        self.calls.append((domain, service, data))
        self.now += timedelta(seconds=1)
        if self.feedback:
            self.feedback()

    def report(self, entity: str, raw: str) -> None:
        self.states[entity].state = raw
        self.states[entity].last_reported = self.now

    def adapter(
        self,
        *,
        armed: bool = True,
        voltage: int | None = 240,
        roles: dict[str, str] | None = None,
        fixed: int | None = None,
        ages: dict[str, int] | None = None,
    ) -> EntityAdapter:
        if roles is None:
            roles = {
                "enabled": SWITCH,
                "charge_control": SWITCH,
                "limit": LIMIT,
                "limit_control": LIMIT,
                "active_phases": PHASE,
                "phase_control": PHASE,
            }
        return EntityAdapter(
            self.states,
            OUTLET,
            {"connected": PLUG, **roles},
            services=self,
            manual_guard=GUARD,
            allow_manual=armed,
            inverted=True,
            limit_scope="outlet",
            control_scope="outlet",
            voltage=voltage,
            phases=fixed,
            max_age=ages,
            clock=lambda: self.now,
        )


def command(
    adapter: EntityAdapter,
    action: Action,
    watts: int | None = None,
    revision: int = 1,
) -> Command:
    snapshot = adapter.read().snapshot
    return Command(
        snapshot.context,
        revision,
        action,
        snapshot.observed_at + timedelta(seconds=60),
        watts,
    )


def apply(adapter: EntityAdapter, cmd: Command) -> Result:
    return asyncio.run(adapter.apply(cmd))


def test_mapping_and_ranges_are_independent_of_arming() -> None:
    rig = Rig()
    adapter = rig.adapter(armed=False)
    reading = adapter.read()
    assert reading.active_phases == 3
    assert reading.snapshot.enabled is False
    assert reading.adjustable_current == CurrentRange(6250, 16250, 500, "A")
    caps = reading.snapshot.capabilities
    assert isinstance(caps, EntityCapabilities)
    assert caps.actions == frozenset(Action)
    assert caps.phase_counts == (1, 3)
    assert caps.current == reading.adjustable_current
    assert (caps.min_power_w, caps.max_power_w, caps.power_step_w) == (4500, 11700, 360)
    assert not caps.guarded_send
    assert not rig.calls


@pytest.mark.parametrize(
    ("roles", "actions"),
    [
        ({"charge_control": SWITCH}, {Action.START, Action.STOP}),
        ({"limit_control": LIMIT}, {Action.LIMIT, Action.CLEAR}),
        ({"phase_control": PHASE}, set()),
        ({"enabled": SWITCH, "limit": LIMIT}, set()),
    ],
)
def test_only_mapped_actions(roles: dict[str, str], actions: set[Action]) -> None:
    rig = Rig()
    adapter = rig.adapter(roles=roles)
    snapshot = adapter.read().snapshot
    assert snapshot.capabilities.actions == actions
    for action in set(Action) - actions:
        result = apply(
            adapter, command(adapter, action, 7000 if action is Action.LIMIT else None)
        )
        assert (result.outcome, result.reason) == (Outcome.NOT_SENT, Reason.UNSUPPORTED)
    if "phase_control" not in roles:
        assert asyncio.run(adapter.request_phases(snapshot.context, 3)) == "not_sent"
    assert not rig.calls


@pytest.mark.parametrize("watts", [4499, 11701, 12000])
def test_range_checked_before_quantization(watts: int) -> None:
    rig = Rig()
    adapter = rig.adapter()
    result = apply(adapter, command(adapter, Action.LIMIT, watts))
    assert (result.outcome, result.reason) == (Outcome.NOT_SENT, Reason.OUT_OF_RANGE)
    assert not rig.calls


def test_fractional_minimum_step_and_conversion() -> None:
    rig = Rig()
    adapter = rig.adapter()
    rig.feedback = lambda: rig.report(LIMIT, "6.750")
    result = apply(adapter, command(adapter, Action.LIMIT, 5219))
    assert result.outcome is Outcome.ACCEPTED and result.sent_at == NOW
    assert rig.calls == [("number", "set_value", {"entity_id": LIMIT, "value": 6.75})]
    ctx = result.command.context
    assert asyncio.run(adapter.request_current(ctx, 7310)) is Handoff.HA_COMPLETED
    assert rig.calls[-1][2]["value"] == 7.25
    assert asyncio.run(adapter.request_current(ctx, 16251)) is Handoff.NOT_SENT
    assert asyncio.run(adapter.request_phases(ctx, 2)) is Handoff.NOT_SENT
    rig.feedback = lambda: rig.report(PHASE, "1.0")
    assert asyncio.run(adapter.request_phases(ctx, 1)) is Handoff.HA_COMPLETED
    assert rig.calls[-1][2] == {"entity_id": PHASE, "value": 1}
    assert adapter.read().active_phases is None


@pytest.mark.parametrize("voltage", [None, 240])
def test_missing_conversion_input(voltage: int | None) -> None:
    rig = Rig()
    if voltage:
        rig.report(PHASE, "0")
    adapter = rig.adapter(voltage=voltage)
    ctx = adapter.read().snapshot.context
    assert asyncio.run(adapter.request_power(ctx, 5000)) is Handoff.NOT_SENT
    assert asyncio.run(adapter.request_power_for_amps(ctx, 7)) is Handoff.NOT_SENT
    assert not rig.calls
    assert asyncio.run(adapter.request_current(ctx, 7000)) is Handoff.HA_COMPLETED


def test_watts_without_phases_and_clear() -> None:
    rig = Rig()
    rig.states[LIMIT] = State("1200", WATTS.copy(), last_updated=NOW)
    adapter = rig.adapter(roles={"limit_control": LIMIT}, voltage=None)
    reading = adapter.read()
    assert reading.adjustable_power == PowerRange(1200, 8100, 250)
    assert not reading.adjustable_current
    assert reading.snapshot.capabilities.power_step_w == 250
    ctx = reading.snapshot.context
    assert asyncio.run(adapter.request_current(ctx, 7000)) is Handoff.NOT_SENT
    assert apply(adapter, command(adapter, Action.LIMIT, 8101)).reason == "out_of_range"
    rig.feedback = lambda: rig.report(LIMIT, "1450")
    assert apply(adapter, command(adapter, Action.LIMIT, 1699)).outcome == "accepted"
    rig.feedback = lambda: rig.report(LIMIT, "7950")
    clear = command(adapter, Action.CLEAR, revision=2)
    assert apply(adapter, clear).outcome is Outcome.ACCEPTED
    assert [call[2]["value"] for call in rig.calls] == [1450, 7950]
    adapter = rig.adapter(roles={"limit_control": LIMIT}, fixed=1)
    ctx = adapter.read().snapshot.context
    convert = adapter.request_power_for_amps
    assert asyncio.run(convert(ctx, 10, ceiling_w=2399)) is Handoff.NOT_SENT
    assert asyncio.run(convert(ctx, 10)) is Handoff.HA_COMPLETED
    assert rig.calls[-1][2]["value"] == 2200


@pytest.mark.parametrize(
    "invalid",
    [
        {"step": 0},
        {"unit_of_measurement": "kW"},
        {"unit_of_measurement": "mA"},
        {"min": None},
    ],
)
def test_invalid_range_never_writes(invalid: dict[str, object]) -> None:
    rig = Rig()
    rig.states[LIMIT].attributes.update(invalid)
    adapter = rig.adapter()
    assert apply(adapter, command(adapter, Action.CLEAR)).outcome is Outcome.NOT_SENT
    assert not rig.calls


@pytest.mark.parametrize("scope", ["site", None])
def test_site_never_writable(scope: str | None) -> None:
    rig = Rig()
    with pytest.raises(ValueError, match="outlet_only"):
        EntityAdapter(rig.states, OUTLET, {"limit_control": LIMIT}, control_scope=scope)
    with pytest.raises(ValueError, match="duplicate"):
        EntityAdapter(
            rig.states,
            OUTLET,
            {"limit": LIMIT, "limit_control": LIMIT},
            limit_scope="site",
            control_scope="outlet",
        )
    assert not rig.calls


def test_only_post_send_target_confirms() -> None:
    rig = Rig()
    adapter = rig.adapter()
    rig.feedback = lambda: rig.report(PHASE, "3")
    result = apply(adapter, command(adapter, Action.LIMIT, 4500))
    assert result.sent_at == NOW and result.outcome is Outcome.UNKNOWN
    rig.feedback = lambda: rig.report(LIMIT, "6.25")
    assert apply(adapter, command(adapter, Action.LIMIT, 4500, 2)).outcome == "accepted"
    rig.feedback = lambda: rig.report(LIMIT, "7.25")
    assert apply(adapter, command(adapter, Action.LIMIT, 4500, 3)).outcome == "unknown"
    rig.feedback = lambda: rig.report(SWITCH, "on")
    assert apply(adapter, command(adapter, Action.START)).outcome is Outcome.UNKNOWN
    rig.feedback = lambda: rig.report(SWITCH, "off")
    result = apply(adapter, command(adapter, Action.START, revision=2))
    assert result.outcome is Outcome.ACCEPTED
    start = rig.calls[-1]
    assert start == ("switch", "turn_off", {"entity_id": SWITCH})


def test_timeout_after_change_is_unknown(caplog: pytest.LogCaptureFixture) -> None:
    rig = Rig()
    adapter = rig.adapter()
    rig.report(SWITCH, "off")

    def change_then_timeout() -> None:
        rig.report(SWITCH, "on")
        raise TimeoutError("private service details")

    rig.feedback = change_then_timeout
    result = apply(adapter, command(adapter, Action.STOP))
    assert result.outcome is Outcome.UNKNOWN and result.sent_at == NOW
    assert adapter.read().snapshot.enabled is False
    assert rig.calls[-1][1] == "turn_on"
    op = Operation.DISABLE_CHARGING
    request = adapter.request_operation(result.command.context, op)
    assert asyncio.run(request) is Handoff.UNKNOWN
    assert len(rig.calls) == 2
    assert "TimeoutError" in caplog.text
    assert "private service details" not in caplog.text


def test_max_age_per_role_and_report_precedence() -> None:
    rig = Rig()
    adapter = rig.adapter(ages={"enabled": 1, "limit_control": 3})
    rig.now += timedelta(seconds=2)
    assert adapter.read().snapshot.enabled is None
    assert adapter.read().control_enabled is False
    rig.report(SWITCH, "off")
    assert adapter.read().snapshot.enabled is True
    rig.now += timedelta(seconds=2)
    assert adapter.read().snapshot.current_limit_ma == 6250
    assert adapter.read().adjustable_current is None
    rig.now = NOW + timedelta(seconds=901)
    assert adapter.read().snapshot.connected is None
    rig.report(PLUG, "on")
    assert adapter.read().snapshot.connected is True
    rig.states[PLUG].last_reported = rig.now + timedelta(seconds=1)
    assert adapter.read().snapshot.connected is None
    with pytest.raises(ValueError, match="maximum age"):
        rig.adapter(ages={"power": 0})


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("unplug", Reason.STALE_CONTEXT),
        ("unavailable", Reason.STALE_CONTEXT),
        ("epoch", Reason.STALE_CONTEXT),
        ("age", Reason.STALE_CONTEXT),
        ("guard", Reason.UNGUARDED),
        ("disarm", Reason.UNGUARDED),
        ("expired", Reason.EXPIRED),
        ("phases", Reason.STALE_CONTEXT),
    ],
)
def test_recheck_at_send(change: str, reason: Reason) -> None:
    async def run() -> None:
        rig = Rig()
        adapter = rig.adapter(ages={"limit_control": 10} if change == "age" else None)
        cmd = command(adapter, Action.LIMIT, 5000)
        async with adapter._lock:
            task = asyncio.create_task(adapter.apply(cmd))
            await asyncio.sleep(0)
            assert not task.done()
            if change == "epoch":
                rig.report(PLUG, "off")
                adapter.read()
                rig.report(PLUG, "on")
            elif change == "unplug":
                rig.report(PLUG, "off")
            elif change == "unavailable":
                rig.report(LIMIT, "unavailable")
            elif change == "guard":
                rig.report(GUARD, "off")
            elif change == "disarm":
                adapter.set_manual(False)
                adapter.set_manual(True)
            elif change == "age":
                rig.now += timedelta(seconds=11)
            elif change == "phases":
                rig.report(PHASE, "1")
            else:
                rig.now = cmd.expires_at
        result = await task
        assert (result.outcome, result.reason) == (Outcome.NOT_SENT, reason)
        assert not rig.calls

    asyncio.run(run())


def test_new_revision_invalidates_queued_limit() -> None:
    async def run() -> None:
        rig = Rig()
        adapter = rig.adapter()
        cmd = command(adapter, Action.LIMIT, 5000)
        clear = command(adapter, Action.CLEAR, revision=2)
        async with adapter._lock:
            first = asyncio.create_task(adapter.apply(cmd))
            await asyncio.sleep(0)
            second = asyncio.create_task(adapter.apply(clear))
            await asyncio.sleep(0)
        assert (await first).reason is Reason.SUPERSEDED
        assert (await second).outcome is Outcome.UNKNOWN
        assert (await adapter.apply(clear)).reason is Reason.SUPERSEDED
        assert rig.calls == [
            ("number", "set_value", {"entity_id": LIMIT, "value": 16.25})
        ]

    asyncio.run(run())


def test_no_hidden_writes() -> None:
    rig = Rig()
    for adapter in (
        rig.adapter(armed=False),
        EntityAdapter(
            rig.states,
            OUTLET,
            {"connected": PLUG, "charge_control": SWITCH},
            manual_guard=GUARD,
            clock=lambda: rig.now,
        ),
    ):
        ctx = adapter.read().snapshot.context
        assert apply(adapter, command(adapter, Action.START)).reason is Reason.UNGUARDED
        assert asyncio.run(adapter.request_phases(ctx, 1)) is Handoff.NOT_SENT
        assert asyncio.run(adapter.request_current(ctx, 7250)) is Handoff.NOT_SENT
        assert asyncio.run(adapter.request_power(ctx, 5000)) is Handoff.NOT_SENT
        adapter.set_manual(True)
        adapter.set_manual(False)
    with pytest.raises(ValueError, match="independent"):
        EntityAdapter(rig.states, OUTLET, {"enabled": SWITCH}, manual_guard=SWITCH)
    assert not rig.calls


def test_switch_phase_control_and_invalid_values() -> None:
    rig = Rig()
    role = "switch.force_single"
    rig.states[role] = State("on", last_updated=NOW)
    roles = {"connected": PLUG, "active_phases": role, "phase_control": role}
    with pytest.raises(ValueError, match="invalid_phase_values"):
        rig.adapter(roles=roles)
    with pytest.raises(ValueError, match="conflict"):
        rig.adapter(roles={"phase_control": PHASE}, fixed=1)
    adapter = EntityAdapter(
        rig.states,
        OUTLET,
        roles,
        services=rig,
        manual_guard=GUARD,
        allow_manual=True,
        phase_values=("on", "off"),
        clock=lambda: rig.now,
    )
    ctx = adapter.read().snapshot.context
    assert adapter.read().active_phases == 1
    rig.feedback = lambda: rig.report(role, "off")
    assert asyncio.run(adapter.request_phases(ctx, 3)) == "ha_completed"
    assert rig.calls == [("switch", "turn_off", {"entity_id": role})]
    assert adapter.read().active_phases is None


def test_revalidate_inputs_before_manual_handoff() -> None:
    rig = Rig()
    adapter = rig.adapter()
    ctx = adapter.read().snapshot.context
    assert adapter.resolve_power_limit(5219) == 4860
    assert adapter.resolve_power_limit(1234) is None
    assert asyncio.run(adapter.dispatch(ctx, ma=7000, ceiling_w=5000)) == "not_sent"
    assert asyncio.run(adapter.dispatch(ctx, action=Action.LIMIT)) == "not_sent"
    assert asyncio.run(adapter.dispatch(ctx, action=Action.START, id_tag="x")) == (
        "not_sent"
    )
    rig.states[PHASE].attributes.update(min=1, max=2, step=1)
    assert asyncio.run(adapter.request_phases(ctx, 3)) is Handoff.NOT_SENT
    rig.states[PHASE].attributes["max"] = 3
    assert not rig.calls
    assert asyncio.run(adapter.request_phases(ctx, 3)) is Handoff.HA_COMPLETED


def test_apply_refuses_prior_deadline_and_unavailable_targets() -> None:
    rig = Rig()
    adapter = rig.adapter()
    cmd = command(adapter, Action.START)
    rig.now = cmd.expires_at
    assert apply(adapter, cmd).reason is Reason.EXPIRED
    rig.report(SWITCH, "unknown")
    rig.report(LIMIT, "unavailable")
    rig.report(PHASE, "unavailable")
    ctx = adapter.read().snapshot.context
    assert apply(adapter, command(adapter, Action.STOP)).reason is Reason.STALE_CONTEXT
    assert apply(adapter, command(adapter, Action.CLEAR)).reason is Reason.STALE_CONTEXT
    assert asyncio.run(adapter.request_phases(ctx, 1)) is Handoff.NOT_SENT
    assert not rig.calls


def test_number_native_watts_and_stale_feedback() -> None:
    rig = Rig()
    rig.states[LIMIT] = State("1200", WATTS.copy(), last_updated=NOW)
    adapter = rig.adapter()
    assert adapter.resolve_power_limit(1500) == 1450
    rig.feedback = lambda: rig.report(LIMIT, "1450")
    result = apply(adapter, command(adapter, Action.LIMIT, 1500))
    assert result.outcome is Outcome.ACCEPTED
    rig.report(LIMIT, "-1")
    assert apply(adapter, command(adapter, Action.CLEAR, revision=2)).reason == (
        Reason.STALE_CONTEXT
    )
    rig.states[LIMIT].attributes = AMPS.copy()
    assert apply(adapter, command(adapter, Action.CLEAR)).reason is Reason.STALE_CONTEXT
    rig.report(LIMIT, "7")
    rig.feedback = lambda: rig.report(PHASE, "1")
    result = apply(adapter, command(adapter, Action.LIMIT, 5000))
    assert result.outcome is Outcome.UNKNOWN


def test_select_requires_known_option_and_ignores_auto() -> None:
    rig = Rig()
    entity = "select.mode"
    rig.states[entity] = State("auto", {"options": ["auto", "1"]}, last_updated=NOW)
    adapter = rig.adapter(roles={"phase_control": entity, "active_phases": entity})
    ctx = adapter.read().snapshot.context
    assert adapter.read().active_phases is None
    assert adapter.resolve_power_limit(5000) is None
    assert asyncio.run(adapter.request_phases(ctx, 3)) is Handoff.NOT_SENT
    assert not rig.calls
    rig.feedback = lambda: rig.report(entity, "1")
    assert asyncio.run(adapter.request_phases(ctx, 1)) is Handoff.HA_COMPLETED
    assert adapter.read().active_phases is None
    assert rig.calls == [
        ("select", "select_option", {"entity_id": entity, "option": "1"})
    ]


def test_separate_phase_feedback_and_expiry() -> None:
    rig = Rig()
    # An unresolved switch control must not change how a separate number reads.
    feedback = EntityAdapter(
        rig.states,
        OUTLET,
        {"connected": PLUG, "active_phases": PHASE},
        phase_values=("on", "off"),
        clock=lambda: rig.now,
    )
    assert feedback.read().active_phases == 3
    rig.states["sensor.phases"] = State("1", last_updated=NOW)
    adapter = rig.adapter(
        roles={
            "active_phases": "sensor.phases",
            "phase_control": PHASE,
            "limit_control": LIMIT,
        },
        ages={"active_phases": 1},
    )
    assert adapter.read().active_phases == 1
    assert adapter.resolve_power_limit(1620) == 1620
    rig.now += timedelta(seconds=2)
    assert adapter.read().active_phases is None
    assert adapter.resolve_power_limit(1620) is None
    rig.report("sensor.phases", "2")
    assert adapter.read().active_phases == 2
    mode = rig.states.pop(PHASE)
    assert adapter.resolve_power_limit(3240) is None
    rig.states[PHASE] = mode
    assert adapter.resolve_power_limit(3240) == 3240
    assert (
        asyncio.run(adapter.request_phases(adapter.read().snapshot.context, 2))
        is Handoff.NOT_SENT
    )
    rig.report("sensor.phases", "3")
    assert adapter.read().active_phases == 3
    assert adapter.resolve_power_limit(1620) is None
    assert not rig.calls


def test_phase_feedback_on_its_own_cannot_write() -> None:
    rig = Rig()
    adapter = EntityAdapter(
        rig.states,
        OUTLET,
        {"connected": PLUG, "active_phases": SWITCH},
        services=rig,
        manual_guard=GUARD,
        allow_manual=True,
        phase_values=("on", "off"),
        max_age={"active_phases": 172800},
        clock=lambda: rig.now,
    )
    reading = adapter.read()
    assert reading.active_phases == 1
    assert not reading.snapshot.capabilities.actions
    request = adapter.request_phases(reading.snapshot.context, 3)
    assert asyncio.run(request) is Handoff.NOT_SENT
    assert not rig.calls


def test_conversion_context_before_send() -> None:
    rig = Rig()
    rig.report(PHASE, "1")
    adapter = rig.adapter()
    cmd = command(adapter, Action.LIMIT, 2400)
    rig.report(PHASE, "3")
    result = apply(adapter, cmd)
    assert (result.outcome, result.reason) == (Outcome.NOT_SENT, Reason.STALE_CONTEXT)
    assert not rig.calls


def test_conversion_context_during_send() -> None:
    rig = Rig()
    rig.report(PHASE, "1")
    adapter = rig.adapter()

    def feedback() -> None:
        rig.report(PHASE, "3")
        rig.report(LIMIT, "9.75")

    rig.feedback = feedback
    cmd = command(adapter, Action.LIMIT, 2400)
    assert apply(adapter, cmd).outcome is Outcome.UNKNOWN
    assert rig.calls[-1][2]["value"] == 9.75
    assert adapter.read().snapshot.context != cmd.context


def test_validate_both_phase_roles() -> None:
    rig = Rig()
    with pytest.raises(ValueError, match="active_phases"):
        rig.adapter(roles={"active_phases": SWITCH, "phase_control": PHASE})
    rig.states["select.active"] = State("2", last_updated=NOW)
    adapter = EntityAdapter(
        rig.states,
        OUTLET,
        {"active_phases": "select.active", "phase_control": PHASE},
        phase_values=("1", "2"),
        clock=lambda: rig.now,
    )
    assert adapter.read().active_phases == 3


def test_status_replug_between_reads() -> None:
    rig = Rig()
    status = "sensor.status"
    rig.states[status] = State("connected", last_changed=NOW, last_updated=NOW)
    adapter = EntityAdapter(
        rig.states,
        OUTLET,
        {"connected": status, "charge_control": SWITCH},
        connected_states=frozenset({"connected", "charging"}),
        services=rig,
        manual_guard=GUARD,
        allow_manual=True,
        clock=lambda: rig.now,
    )
    cmd = command(adapter, Action.START)
    for raw in ("idle", "connected"):
        rig.now += timedelta(seconds=1)
        rig.report(status, raw)
        rig.states[status].last_changed = rig.now
    assert apply(adapter, cmd).reason is Reason.STALE_CONTEXT
    assert not rig.calls


def test_no_services_no_write_capabilities() -> None:
    rig = Rig()
    adapter = EntityAdapter(
        rig.states,
        OUTLET,
        {
            "connected": PLUG,
            "limit_control": LIMIT,
            "phase_control": PHASE,
            "charge_control": SWITCH,
        },
        control_scope="outlet",
        clock=lambda: rig.now,
    )
    caps = adapter.read().snapshot.capabilities
    assert isinstance(caps, EntityCapabilities)
    assert not caps.actions and not caps.phase_counts
    assert caps.current is not None


def test_report_at_send_time_does_not_confirm() -> None:
    rig = Rig()
    adapter = rig.adapter()

    def feedback() -> None:
        rig.report(LIMIT, "6.75")
        rig.states[LIMIT].last_reported = NOW

    rig.feedback = feedback
    result = apply(adapter, command(adapter, Action.LIMIT, 5000))
    assert result.outcome is Outcome.UNKNOWN


@pytest.mark.parametrize("unit", ["A", "W"])
def test_zero_minimum_never_sends_zero(unit: str) -> None:
    rig = Rig()
    rig.states[LIMIT].state = "8"
    rig.states[LIMIT].attributes = {**(AMPS if unit == "A" else WATTS), "min": 0}
    adapter = rig.adapter()
    reading = adapter.read()
    if unit == "A":
        assert reading.adjustable_current == CurrentRange(500, 16250, 500, "A")
    else:
        assert reading.adjustable_power == PowerRange(250, 8100, 250, "W")
    ctx = reading.snapshot.context
    refusals: list[Reason] = []
    zero = adapter.dispatch(ctx, ceiling_w=0, on_refusal=refusals.append)
    assert asyncio.run(zero) is Handoff.NOT_SENT
    assert refusals == [Reason.OUT_OF_RANGE]
    assert asyncio.run(adapter.request_current(ctx, 0)) is Handoff.NOT_SENT
    result = apply(adapter, command(adapter, Action.LIMIT, 1))
    assert (result.outcome, result.reason) == (Outcome.NOT_SENT, Reason.OUT_OF_RANGE)
    assert not rig.calls


@pytest.mark.parametrize(
    "attrs",
    [
        {**AMPS, "min": 0.001, "max": 0.002, "step": 1},
        {**AMPS, "min": 0, "max": 1, "step": 2},
        {**WATTS, "min": 0, "max": 100, "step": 200},
    ],
)
def test_empty_whole_watt_interval_has_no_step(attrs: dict[str, object]) -> None:
    rig = Rig()
    rig.states[LIMIT].attributes = attrs
    reading = rig.adapter(voltage=100).read()
    if attrs["min"] == 0:
        assert reading.adjustable_current is None
        assert reading.adjustable_power is None
    caps = reading.snapshot.capabilities
    assert caps.min_power_w is caps.max_power_w is caps.power_step_w is None


@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_validate_converted_watts(value: int) -> None:
    ctx = Rig().adapter().read().snapshot.context
    with pytest.raises(ValueError):
        Request(ctx, NOW, NOW + timedelta(seconds=1), milliamps=1, converted_w=value)


def test_disarming_on_send_reports_unguarded() -> None:
    rig = Rig()
    adapter = rig.adapter()
    refusals: list[Reason] = []
    handoff = adapter.dispatch(
        adapter.read().snapshot.context,
        ma=7000,
        on_send=lambda *_: adapter.set_manual(False),
        on_refusal=refusals.append,
    )
    assert asyncio.run(handoff) is Handoff.NOT_SENT
    assert refusals == [Reason.UNGUARDED]
    assert not rig.calls


def test_refusal_callback_and_final_check() -> None:
    rig = Rig()
    adapter = rig.adapter()
    ctx = adapter.read().snapshot.context
    refusals: list[Reason] = []
    rejected = adapter.dispatch(ctx, ma=0, on_refusal=refusals.append)
    assert asyncio.run(rejected) is Handoff.NOT_SENT
    assert refusals == [Reason.OUT_OF_RANGE]
    request = adapter.dispatch(
        ctx,
        ma=7000,
        on_send=lambda *_: rig.report(PLUG, "off"),
        on_refusal=refusals.append,
    )
    assert asyncio.run(request) is Handoff.NOT_SENT
    assert refusals == [Reason.OUT_OF_RANGE, Reason.STALE_CONTEXT]
    assert not rig.calls
    rig.report(PLUG, "on")
    ctx = adapter.read().snapshot.context
    success = adapter.dispatch(ctx, ma=7000, on_send=lambda *_: None)
    assert asyncio.run(success) is Handoff.HA_COMPLETED


def test_reject_fraction_over_maximum_before_flooring() -> None:
    rig = Rig()
    rig.states[LIMIT].attributes["max"] = 16.251
    adapter = rig.adapter()
    # 16.251 A at 720 W/A is 11700.72 W. Truncating to mA first loses the excess.
    result = apply(adapter, command(adapter, Action.LIMIT, 11701))
    assert result.reason is Reason.OUT_OF_RANGE
    assert not rig.calls


def test_status_transition_and_queued_loss() -> None:
    rig = Rig()
    status = "sensor.status"
    rig.states[status] = State("connected", last_changed=NOW, last_updated=NOW)
    adapter = EntityAdapter(
        rig.states,
        OUTLET,
        {"connected": status},
        connected_states=frozenset({"connected", "charging"}),
        clock=lambda: rig.now,
    )
    ctx = adapter.read().snapshot.context
    rig.now += timedelta(seconds=1)
    rig.states[status] = State("charging", last_changed=rig.now, last_updated=rig.now)
    assert not adapter.connection_lost(rig.states[status])
    assert adapter.read().snapshot.context == ctx
    assert adapter.connection_lost(None)
    assert adapter.connection_lost(State("connected", {"restored": True}))
    assert adapter.connection_lost(State("idle"))
    rig.report(status, "unknown")
    assert adapter.read().snapshot.context != ctx


def test_clear_baseline_dates_the_number() -> None:
    rig = Rig()
    adapter = rig.adapter()
    rig.now += timedelta(seconds=1)
    rig.report(LIMIT, "8")
    before = adapter.read()
    request = Request.for_entity(
        before, rig.now, rig.now + timedelta(seconds=5), 16250, Action.CLEAR
    )
    assert request.action is None and request.milliamps == 16250
    assert request.baseline is not None
    assert request.baseline == sample_from_reading(before)


def test_milliamp_range_cannot_drive_an_amp_control() -> None:
    rig = Rig()
    rig.states[LIMIT].attributes.update(
        min=6000, max=16000, step=1000, unit_of_measurement="mA"
    )
    adapter = rig.adapter()
    assert adapter.read().adjustable_current is None
    assert apply(adapter, command(adapter, Action.CLEAR)).reason is Reason.UNSUPPORTED
    assert not rig.calls


@pytest.mark.parametrize("invalid", ["missing", "none", "naive", "string"])
def test_invalid_phase_change_time_blocks_conversion(invalid: str) -> None:
    rig = Rig()
    sensor = "sensor.phases"
    rig.states[sensor] = State("1", last_updated=NOW)
    mode = rig.states[PHASE]
    if invalid == "missing":
        del mode.last_changed
    elif invalid == "naive":
        mode.last_changed = NOW.replace(tzinfo=None)
    else:
        vars(mode)["last_changed"] = None if invalid == "none" else "yesterday"
    adapter = rig.adapter(
        roles={"active_phases": sensor, "phase_control": PHASE, "limit_control": LIMIT}
    )
    reading = adapter.read()
    assert reading.active_phases is None
    assert reading.watts_per_amp is None
    request = adapter.request_power(reading.snapshot.context, 2400)
    assert asyncio.run(request) is Handoff.NOT_SENT
    assert not rig.calls


@pytest.mark.parametrize("outcome", ["completed", "error", "cancel"])
def test_phase_boundary_survives_clock_rollback(outcome: str) -> None:
    rig = Rig()
    adapter = rig.adapter()
    rig.now += timedelta(seconds=5)
    assert (
        asyncio.run(adapter.request_phases(adapter.read().snapshot.context, 1))
        is Handoff.HA_COMPLETED
    )
    rig.now = NOW

    def fail() -> None:
        if outcome == "cancel":
            raise asyncio.CancelledError
        raise TimeoutError

    if outcome != "completed":
        rig.feedback = fail
    request = adapter.request_phases(adapter.read().snapshot.context, 1)
    if outcome == "cancel":
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(request)
    else:
        assert asyncio.run(request) is (
            Handoff.UNKNOWN if outcome == "error" else Handoff.HA_COMPLETED
        )
    rig.now += timedelta(seconds=1)  # After the second call, before the first end.
    rig.report(PHASE, "3")
    assert adapter.read().active_phases is None


def test_cancelled_current_write_keeps_phase_count() -> None:
    rig = Rig()
    adapter = rig.adapter()

    def cancel() -> None:
        raise asyncio.CancelledError

    rig.feedback = cancel
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(adapter.request_current(adapter.read().snapshot.context, 7000))
    assert adapter.read().active_phases == 3


def test_missing_feedback_after_phase_write() -> None:
    rig = Rig()
    adapter = rig.adapter()
    ctx = adapter.read().snapshot.context
    assert asyncio.run(adapter.request_phases(ctx, 1)) is Handoff.HA_COMPLETED
    rig.states.pop(PHASE)
    result = apply(adapter, command(adapter, Action.LIMIT, 2400))
    assert result.reason is Reason.PHASE_COUNT_UNCONFIRMED
    assert len(rig.calls) == 1


@pytest.mark.parametrize(
    "change",
    [
        "external",
        "write",
        "error",
        "shared",
        "poll",
        "shared_poll",
        "shared_sync",
        "shared_error",
        "cancel",
        "shared_cancel",
    ],
)
def test_watt_conversion_waits_for_phase_report(change: str) -> None:
    rig = Rig()
    sensor = PHASE if change.startswith("shared") else "sensor.phases"
    rig.states[sensor] = State("1", last_updated=NOW)
    rig.states[PHASE].state = "1"
    rig.states[PHASE].last_changed = NOW - timedelta(seconds=1)
    rig.states[LIMIT].attributes.update(min=6, max=32, step=1)
    roles = {"active_phases": sensor, "phase_control": PHASE, "limit_control": LIMIT}
    adapter = rig.adapter(roles=roles)
    assert adapter.resolve_power_limit(2400) == 2400

    def change_mode() -> None:
        rig.report(PHASE, "3")
        rig.states[PHASE].last_changed = rig.now

    during_call: list[int | None] = []

    def poll_during_call() -> None:
        rig.report(sensor, "1")
        during_call.append(adapter.read().active_phases)
        rig.now += timedelta(seconds=2)
        if change.endswith("cancel"):
            raise asyncio.CancelledError
        if change.endswith("error"):
            raise TimeoutError

    if change == "external":
        rig.now += timedelta(seconds=1)
        change_mode()
        rig.report(sensor, "1")  # Same timestamp as the external change.
        adapter = rig.adapter(roles=roles)
    else:
        if change in ("write", "shared_sync"):
            rig.feedback = change_mode
        elif change.endswith(("error", "poll", "cancel")):
            rig.feedback = poll_during_call
        request = adapter.request_phases(adapter.read().snapshot.context, 3)
        if change.endswith("cancel"):
            with pytest.raises(asyncio.CancelledError):
                asyncio.run(request)
        else:
            assert asyncio.run(request) is (
                Handoff.UNKNOWN if change.endswith("error") else Handoff.HA_COMPLETED
            )
        if rig.feedback is poll_during_call:
            assert during_call == [None]
        rig.feedback = None
    reading = adapter.read()
    assert reading.active_phases is None
    assert reading.watts_per_amp is None
    assert (
        asyncio.run(adapter.request_power(reading.snapshot.context, 2400))
        is Handoff.NOT_SENT
    )
    assert all(call[2]["entity_id"] == PHASE for call in rig.calls)
    result = apply(adapter, command(adapter, Action.LIMIT, 2400))
    assert result.outcome is Outcome.NOT_SENT
    assert result.reason is Reason.PHASE_COUNT_UNCONFIRMED
    assert (
        asyncio.run(adapter.request_current(reading.snapshot.context, 7000))
        is Handoff.HA_COMPLETED
    )
    assert rig.calls[-1][2] == {"entity_id": LIMIT, "value": 7}
    rig.now += timedelta(seconds=1)
    rig.report(sensor, "3" if sensor == PHASE else "2")
    assert adapter.resolve_power_limit(2400) is None
    assert (
        asyncio.run(adapter.request_power(adapter.read().snapshot.context, 4320))
        is Handoff.HA_COMPLETED
    )
    assert rig.calls[-1][2]["value"] == (6 if sensor == PHASE else 9)


def test_phase_refresh_waits_for_newer_same_value_report() -> None:
    rig = Rig()
    adapter = rig.adapter()
    before = adapter.read()
    asyncio.run(adapter.request_phases(before.snapshot.context, 1))
    rig.report(PHASE, "3.0")  # Equal to the write timestamp.
    for _ in range(2):
        pending = adapter.read()
        assert pending.phase_count_unconfirmed and pending.active_phases is None
        assert pending.refresh_at == rig.now + timedelta(seconds=1)
        rig.now += timedelta(seconds=1)

    rig.report(PHASE, "3.0")
    confirmed = adapter.read()
    assert not confirmed.phase_count_unconfirmed and confirmed.active_phases == 3
    assert confirmed.refresh_at == before.refresh_at


def test_phase_refresh_preserves_earlier_expiry_and_handles_missing_sources() -> None:
    rig = Rig()
    adapter = rig.adapter(ages={"connected": 2})
    before = adapter.read()
    asyncio.run(adapter.request_phases(before.snapshot.context, 1))
    rig.now += timedelta(milliseconds=500)
    assert adapter.read().refresh_at == before.refresh_at

    rig.states.clear()
    pending = adapter.read()
    assert pending.phase_count_unconfirmed
    assert pending.refresh_at == rig.now + timedelta(seconds=1)


def test_matching_fractional_watts_with_fresh_meter() -> None:
    rig = Rig()
    meter = "sensor.power"
    adapter = rig.adapter(
        roles={"limit_control": LIMIT, "power": meter}, fixed=1, voltage=230
    )
    before = adapter.read()
    request = Request.for_entity(
        before, NOW, NOW + timedelta(seconds=10), 6250, Action.LIMIT
    )
    window = ObservationWindow(request)
    rig.now += timedelta(seconds=1)
    rig.states[meter] = State(
        "1437.5",
        {"unit_of_measurement": "W", "measured_at": rig.now.isoformat()},
        last_updated=rig.now,
    )
    window.observe(sample_from_reading(adapter.read()))
    assert window.assess(now=rig.now).power_evidence is PowerEvidence.WITHIN_LIMIT
    assert request.converted_w == adapter.resolve_power_limit(1438) == 1438
    assert adapter.resolve_power_limit(1437) is None
    assert (
        asyncio.run(adapter.request_power(before.snapshot.context, 1438))
        is Handoff.HA_COMPLETED
    )
    assert rig.calls[-1][2]["value"] == 6.25


def test_future_meter_stays_quarantined() -> None:
    rig = Rig()
    meter = "sensor.power"
    rig.states[meter] = State(
        "1200",
        {
            "unit_of_measurement": "W",
            "measured_at": (NOW + timedelta(seconds=2)).isoformat(),
        },
        last_updated=NOW,
    )
    adapter = rig.adapter(roles={"limit_control": LIMIT, "power": meter}, fixed=1)
    window = ObservationWindow(
        Request.for_entity(
            adapter.read(), NOW, NOW + timedelta(seconds=10), 6250, Action.LIMIT
        )
    )
    rig.now += timedelta(seconds=3)
    window.observe(sample_from_reading(adapter.read()))
    assert window.assess(now=rig.now).power_evidence is PowerEvidence.UNKNOWN


@pytest.mark.parametrize(
    ("action", "initial", "final", "expected"),
    [
        (Action.START, "0", "3", Verdict.CONFIRMED),
        (Action.START, "3", "3", Verdict.CONFIRMED),
        (Action.STOP, "1", "0", Verdict.CONFIRMED),
        (Action.STOP, "0", "0", Verdict.CONFIRMED),
        (Action.STOP, "0", "3", Verdict.CONTEXT_CHANGED),
        (Action.STOP, "unavailable", "3", Verdict.CONTEXT_CHANGED),
        (Action.START, "1", "unavailable", Verdict.CONTEXT_CHANGED),
        (Action.START, "1", "3", Verdict.CONTEXT_CHANGED),
        (Action.START, "1", "0", Verdict.CONTEXT_CHANGED),
    ],
)
def test_switch_active_phases(
    action: Action, initial: str, final: str, expected: Verdict
) -> None:
    rig = Rig()
    rig.report(PHASE, initial)
    rig.report(SWITCH, "on" if action is Action.START else "off")
    adapter = rig.adapter(roles={"charge_control": SWITCH, "active_phases": PHASE})
    window = ObservationWindow(
        Request.for_entity(
            adapter.read(),
            NOW,
            NOW + timedelta(seconds=10),
            action is Action.START,
            action,
        )
    )
    rig.now += timedelta(seconds=1)
    rig.report(PHASE, final)
    rig.report(SWITCH, "off" if action is Action.START else "on")
    window.observe(sample_from_reading(adapter.read(), for_action=True))
    assert window.assess(now=rig.now).verdict is expected


@pytest.mark.parametrize("action", [Action.START, Action.STOP])
@pytest.mark.parametrize("pending_at_send", [False, True])
def test_switch_rejects_pending_phase_change(
    action: Action, pending_at_send: bool
) -> None:
    rig = Rig()
    rig.states[PHASE].last_changed = (
        NOW if pending_at_send else NOW - timedelta(seconds=1)
    )
    rig.states["sensor.active"] = State("1", last_reported=NOW)
    rig.report(SWITCH, "on" if action is Action.START else "off")
    adapter = rig.adapter(
        roles={
            "charge_control": SWITCH,
            "active_phases": "sensor.active",
            "phase_control": PHASE,
        }
    )
    before = adapter.read()
    assert before.phase_count_unconfirmed is pending_at_send
    assert before.active_phases == (None if pending_at_send else 1)
    window = ObservationWindow(
        Request.for_entity(
            before, NOW, NOW + timedelta(seconds=10), action is Action.START, action
        )
    )
    rig.now += timedelta(seconds=1)
    if pending_at_send:
        rig.report("sensor.active", "3")
    else:
        rig.states[PHASE].last_changed = rig.now
    rig.report(SWITCH, "off" if action is Action.START else "on")
    after = adapter.read()
    assert after.phase_count_unconfirmed is not pending_at_send
    assert after.active_phases == (3 if pending_at_send else None)
    window.observe(sample_from_reading(after, for_action=True))
    assert window.assess(now=rig.now).verdict is Verdict.CONTEXT_CHANGED


@pytest.mark.parametrize(
    ("action", "initial", "final"),
    [(Action.START, "0", "3"), (Action.STOP, "1", "0")],
)
def test_switch_rejects_phase_setting_change_before_fresh_feedback(
    action: Action, initial: str, final: str
) -> None:
    rig = Rig()
    rig.report(PHASE, "1")
    rig.states[PHASE].last_changed = NOW - timedelta(seconds=1)
    rig.states["sensor.active"] = State(initial, last_reported=NOW)
    rig.report(SWITCH, "on" if action is Action.START else "off")
    adapter = rig.adapter(
        roles={
            "charge_control": SWITCH,
            "active_phases": "sensor.active",
            "phase_control": PHASE,
        }
    )
    before = adapter.read()
    assert before.phase_setting == 1 and not before.phase_count_unconfirmed

    def feedback() -> None:
        rig.report(PHASE, "3")
        rig.states[PHASE].last_changed = rig.now
        rig.now += timedelta(seconds=1)
        rig.report("sensor.active", final)
        rig.report(SWITCH, "off" if action is Action.START else "on")

    rig.feedback = feedback
    result = apply(adapter, command(adapter, action))
    after = adapter.read()
    assert after.phase_setting == 3 and not after.phase_count_unconfirmed
    assert result.outcome is Outcome.UNKNOWN
    window = ObservationWindow(
        Request.for_entity(
            before, NOW, NOW + timedelta(seconds=10), action is Action.START, action
        )
    )
    window.observe(sample_from_reading(after, for_action=True))
    assert window.assess(now=rig.now).verdict is Verdict.CONTEXT_CHANGED


@pytest.mark.parametrize("action", [Action.START, Action.STOP])
@pytest.mark.parametrize(
    ("mode", "expected"), [("auto", Outcome.ACCEPTED), ("eco", Outcome.UNKNOWN)]
)
def test_switch_requires_unchanged_unmapped_phase_mode(
    action: Action, mode: str, expected: Outcome
) -> None:
    rig = Rig()
    selector = "select.phases"
    rig.states[selector] = State(
        "auto", {"options": ["1", "3", "auto", "eco"]}, last_reported=NOW
    )
    rig.report(SWITCH, "on" if action is Action.START else "off")
    adapter = rig.adapter(
        roles={
            "charge_control": SWITCH,
            "phase_control": selector,
            "active_phases": selector,
        }
    )

    def feedback() -> None:
        rig.report(selector, mode)
        rig.report(SWITCH, "off" if action is Action.START else "on")

    rig.feedback = feedback
    assert apply(adapter, command(adapter, action)).outcome is expected


@pytest.mark.parametrize("action", [Action.START, Action.STOP])
def test_switch_rejects_missing_baseline(action: Action) -> None:
    rig = Rig()
    rig.report(SWITCH, "on" if action is Action.START else "off")
    adapter = rig.adapter(roles={"charge_control": SWITCH})
    ctx = adapter.read().snapshot.context
    window = ObservationWindow(
        Request(ctx, NOW, NOW + timedelta(seconds=10), action=action)
    )
    rig.now += timedelta(seconds=1)
    rig.report(SWITCH, "off" if action is Action.START else "on")
    window.observe(sample_from_reading(adapter.read(), for_action=True))
    assert window.assess(now=rig.now).verdict is Verdict.CONTEXT_CHANGED


@pytest.mark.parametrize(
    ("action", "initial", "middle", "final"),
    [
        (Action.START, "0", "1", "3"),
        (Action.START, "0", "1", "0"),
        (Action.STOP, "1", "0", "3"),
        (Action.STOP, "1", "0", "1"),
    ],
)
def test_switch_rejects_reversal(
    action: Action, initial: str, middle: str, final: str
) -> None:
    rig = Rig()
    rig.report(PHASE, initial)
    rig.report(SWITCH, "on" if action is Action.START else "off")
    adapter = rig.adapter(roles={"charge_control": SWITCH, "active_phases": PHASE})
    window = ObservationWindow(
        Request.for_entity(
            adapter.read(),
            NOW,
            NOW + timedelta(seconds=10),
            action is Action.START,
            action,
        )
    )
    rig.now += timedelta(seconds=1)
    rig.report(SWITCH, "off" if action is Action.START else "on")
    rig.report(PHASE, middle)
    window.observe(sample_from_reading(adapter.read(), for_action=True))
    assert window.assess(now=rig.now).verdict is Verdict.CONFIRMED
    rig.now += timedelta(seconds=1)
    rig.report(PHASE, final)
    window.observe(sample_from_reading(adapter.read(), for_action=True))
    assert window.assess(now=rig.now).verdict is Verdict.CONTEXT_CHANGED
