"""Public request boundaries share the same trace as the actual decision."""

import asyncio
import json
import logging
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from test_entity_adapter import OUTLET
from test_entity_control import GUARD, LIMIT, PLUG, Rig, apply, command
from test_home_assistant import FakeHA, matter, ocpp
from test_manual_guard import waiting_car
from test_watt_path import watt_ocpp

from chargeutils import home_assistant
from chargeutils.home_assistant import Adapter, EntityAdapter, Handoff
from chargeutils.model import Action, Command, Outcome, Reason
from chargeutils.simulator import Simulator
from chargeutils.trace import Trace, TraceLog
from chargeutils.verify import Assessment, PowerEvidence, ProtocolStatus, Verdict


def steps(
    adapter: Adapter, outcome: Outcome, caplog: pytest.LogCaptureFixture
) -> list[dict[str, Any]]:
    assert len(adapter.traces.records) == 1
    record = json.loads(json.dumps(adapter.traces.records[0], allow_nan=False))
    assert record["outcome"] == outcome
    assert record["trace_id"]
    result: list[dict[str, Any]] = record["steps"]
    assert result[0]["step"] == "request"
    assert result[0]["caller"] == "api"
    assert result[0]["target"]["station"] == adapter.target.station
    assert record["last_step"] == result[-1]["step"]
    for entry in result:
        assert datetime.fromisoformat(entry["at"]).utcoffset() is not None
    logs = [
        item.levelno
        for item in caplog.records
        if item.name == "chargeutils" and record["trace_id"] in item.getMessage()
    ]
    assert logs == [logging.DEBUG] * len(result) + [logging.INFO]
    return result


@pytest.mark.parametrize("backend", ["ocpp", "matter", "entities"])
@pytest.mark.parametrize("outcome", list(Outcome))
def test_backend_trace(
    backend: str,
    outcome: Outcome,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caplog.set_level(logging.DEBUG, logger="chargeutils")
    refused = outcome is Outcome.NOT_SENT
    adapter: Adapter
    if backend == "entities":
        rig = Rig()
        mapped = rig.adapter()
        adapter = mapped
        if outcome is Outcome.ACCEPTED:
            rig.feedback = lambda: rig.report(LIMIT, "6.750")
        if outcome is Outcome.REJECTED:

            def reject() -> None:
                raise RuntimeError("access denied")

            rig.feedback = reject
        result = apply(mapped, command(mapped, Action.LIMIT, 1 if refused else 5219))
        assert result.outcome is outcome
        calls = rig.calls
    else:
        ha = FakeHA()
        adapter = ocpp(ha) if backend == "ocpp" else matter(ha)
        service = AsyncMock(
            return_value={
                "status": "Accepted" if outcome is Outcome.ACCEPTED else "Rejected",
                "token": "never-log-me",
                "payload": {"idTag": "never-log-me"},
            },
            side_effect=TimeoutError() if outcome is Outcome.UNKNOWN else None,
        )
        monkeypatch.setattr(ha.services, "async_call", service)
        ctx = adapter.read().snapshot.context
        if refused:
            adapter.set_manual(False)
        reply = asyncio.run(adapter.request_switch(ctx, Action.STOP))
        # Raw status strings carry no protocol evidence for a manual HA call.
        assert (
            reply
            is {
                Outcome.NOT_SENT: Handoff.NOT_SENT,
                Outcome.ACCEPTED: Handoff.HA_COMPLETED,
                Outcome.REJECTED: Handoff.HA_COMPLETED,
                Outcome.UNKNOWN: Handoff.UNKNOWN,
            }[outcome]
        )
        calls = [call.args for call in service.await_args_list]
    expected = outcome if backend == "entities" or refused else Outcome.UNKNOWN
    entries = steps(adapter, expected, caplog)
    assert "never-log-me" not in json.dumps(entries) + caplog.text
    assert entries[0]["backend"] == backend
    if refused:
        assert not calls
        assert not any(e["step"] == "call" for e in entries)
        assert entries[-1]["reason"] == (
            Reason.OUT_OF_RANGE if backend == "entities" else Reason.UNGUARDED
        )
        return
    context = next(e for e in entries if e["step"] == "context")
    assert context["connected"] and context["epoch"] == entries[0]["epoch"]
    assert any(e.get("guard_on") and e["armed"] for e in entries)
    call = next(e for e in entries if e["step"] == "call")
    assert calls == [(call["domain"], call["service"], call["data"])]
    answer = next(e for e in entries if e["step"] == "answer")
    if backend == "entities":
        assert any(e.get("floor_ma") == 7248 for e in entries)
        assert any(e.get("watts_per_amp") == 720 for e in entries)
        assert call["expected"] == 6750
        if outcome is Outcome.ACCEPTED:
            assert entries[-1]["verdict"] == "confirmed"
            assert entries[-1]["reading"] == "current_limit_ma"
            assert entries[-1]["source_at"] == rig.now.isoformat()
            assert entries[-1]["value"] == call["expected"]
        elif outcome is Outcome.REJECTED:
            assert answer["error"] == "RuntimeError: access denied"
        else:
            assert entries[-1]["verdict"] == "pending"
    else:
        if backend == "ocpp":
            assert call["ocpp_intent"] == "RemoteStopTransaction"
        else:
            assert call["matter_command"] == "Disable"
        if outcome is Outcome.UNKNOWN:
            assert answer["result"] == "timeout"
        else:
            assert answer["result"] == "completed"
            assert "status" not in answer
            assert adapter.traces.records[-1]["protocol_status"] == "not_observed"


def test_wrong_decision_is_visible(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = Rig()
    adapter = rig.adapter()
    # Corrupt the actual rounding decision. The correct result would be 6750.
    monkeypatch.setattr(home_assistant, "_floor_step", lambda *_: 6250)
    rig.feedback = lambda: rig.report(LIMIT, "6.250")
    assert apply(adapter, command(adapter, Action.LIMIT, 5219)).outcome == "accepted"
    record = json.loads(json.dumps(adapter.traces.records[0]))
    assert rig.calls[0][2]["value"] == 6.25
    assert record["steps"][-1]["value"] == 6250
    for step in record["steps"]:
        if step["step"] == "rounding":
            assert step["value"] == 6250
        if step["step"] == "call":
            assert step["data"] == rig.calls[0][2]


def test_one_trace_per_request_including_early_refusals() -> None:
    ha = FakeHA()
    adapter = watt_ocpp(ha)
    ctx = adapter.read().snapshot.context
    for amps in (10, 11):
        asyncio.run(adapter.request_power_for_amps(ctx, amps, ceiling_w=7000))
    asyncio.run(adapter.request_power(replace(ctx, epoch="old"), 7000))
    first, second, third = json.loads(json.dumps(list(adapter.traces.records)))
    assert first["steps"][0]["unit"] == "A"
    assert first["steps"][1]["voltage"] == 230
    assert first["steps"][1]["watts"] == 6900
    assert first["steps"][-2]["data"] == ha.services.calls[0][2]
    assert first["steps"][-2]["profile_purpose"] == "TxProfile"
    assert second["reason"] == "out_of_range"
    assert third["reason"] == "stale_context"
    assert third["steps"][0]["epoch"] == "old"
    assert third["steps"][-2]["epoch"] == ctx.epoch


def test_tag_masked_even_in_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ha, adapter = waiting_car()
    caplog.set_level(logging.DEBUG, logger="chargeutils")
    service = AsyncMock(side_effect=RuntimeError("RFIDABC"))
    monkeypatch.setattr(ha.services, "async_call", service)
    ctx = adapter.read().snapshot.context
    asyncio.run(adapter.dispatch(ctx, action=Action.START, id_tag="RFIDABC"))
    entries = steps(adapter, Outcome.UNKNOWN, caplog)
    assert entries[-2]["data"]["id_tag"] == "***"
    assert service.await_args is not None
    assert service.await_args.args[2]["id_tag"] == "RFIDABC"
    assert "RFIDABC" not in caplog.text + json.dumps(entries)


def test_trace_failures_do_not_interfere(monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*args: object) -> None:
        raise RuntimeError("trace sink failed")

    ha = FakeHA()
    adapter = ocpp(ha)
    adapter.traces = TraceLog(broken)
    logger = logging.getLogger("chargeutils")
    monkeypatch.setattr(logger, "debug", broken)
    monkeypatch.setattr(logger, "info", broken)
    ctx = adapter.read().snapshot.context
    assert asyncio.run(adapter.request_current(ctx, 10000)) is Handoff.HA_COMPLETED
    assert ha.services.calls[0][2]["value"] == 10
    assert len(adapter.traces.records) == 1
    monkeypatch.setattr("chargeutils.trace.uuid4", broken)
    assert asyncio.run(adapter.request_current(ctx, 11000)) is Handoff.HA_COMPLETED
    assert ha.services.calls[1][2]["value"] == 11


def test_ring_and_response_isolation() -> None:
    rig = Rig()
    adapter = rig.adapter(armed=False)
    ctx = adapter.read().snapshot.context
    ids = []
    for _ in range(52):
        asyncio.run(adapter.request_phases(ctx, 1))
        ids.append(adapter.traces.records[-1]["trace_id"])
    assert len(set(ids)) == 52
    assert [r["trace_id"] for r in adapter.traces.records] == ids[-50:]


def test_ha_range_refusal_and_unsupported_phase() -> None:
    adapter = ocpp(FakeHA())
    ctx = adapter.read().snapshot.context
    asyncio.run(adapter.request_current(ctx, 20000))
    asyncio.run(adapter.dispatch(ctx, phases=3))
    out_of_range, unsupported = adapter.traces.records
    assert out_of_range["last_step"] == "range"
    assert out_of_range["reason"] == "out_of_range"
    assert unsupported["reason"] == "unsupported"


@pytest.mark.parametrize("kind", ["dispatch", "apply", "simulator"])
def test_cancellation_keeps_the_decision(kind: str) -> None:
    async def run() -> None:
        rig = Rig()
        adapter = rig.adapter()
        sim = Simulator()
        sim.pause()
        async with adapter._lock:
            task: asyncio.Task[Any]
            if kind == "simulator":
                deadline = datetime.now(UTC) + timedelta(seconds=10)
                task = asyncio.create_task(
                    sim.apply(Command(sim.context, 1, Action.LIMIT, deadline, 6900))
                )
            elif kind == "apply":
                task = asyncio.create_task(
                    adapter.apply(command(adapter, Action.LIMIT, 5219))
                )
            else:
                ctx = adapter.read().snapshot.context
                task = asyncio.create_task(adapter.request_power(ctx, 5219))
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert not rig.calls and not sim.sent
        log = sim.traces if kind == "simulator" else adapter.traces
        (record,) = log.records
        assert record["last_step"] == "cancelled"
        assert record["outcome"] == "not_sent"

    asyncio.run(run())


@pytest.mark.parametrize("manual", [True, False])
def test_unexpected_error_is_reraised(
    monkeypatch: pytest.MonkeyPatch, manual: bool
) -> None:
    rig = Rig()
    adapter = rig.adapter()
    cmd = command(adapter, Action.LIMIT, 5219)

    def fail() -> None:
        raise ValueError("password=one")

    monkeypatch.setattr(adapter, "read", fail)
    with pytest.raises(ValueError, match="password"):
        if manual:
            asyncio.run(adapter.request_power(cmd.context, 5219))
        else:
            asyncio.run(adapter.apply(cmd))
    (trace,) = adapter.traces.records
    assert trace["outcome"] == "not_sent"
    assert trace["last_step"] == "error"
    assert "password" not in json.dumps(trace)
    assert not rig.calls


def test_cancel_after_call_has_unknown_outcome() -> None:
    async def run() -> None:
        ha = FakeHA()
        ha.services.gate.clear()
        adapter = ocpp(ha)
        ctx = adapter.read().snapshot.context
        task = asyncio.create_task(adapter.request_current(ctx, 10000))
        await asyncio.sleep(0)
        assert ha.services.calls
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        (trace,) = adapter.traces.records
        assert trace["outcome"] == "unknown"
        assert trace["last_step"] == "cancelled"

    asyncio.run(run())


def test_error_payload_is_excluded(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ha = FakeHA()
    adapter = ocpp(ha)
    ctx = adapter.read().snapshot.context
    error = RuntimeError("password=myprivatevalue token=otherprivatevalue")
    monkeypatch.setattr(ha.services, "async_call", AsyncMock(side_effect=error))
    caplog.set_level(logging.DEBUG, logger="chargeutils")
    assert asyncio.run(adapter.request_current(ctx, 10000)) is Handoff.UNKNOWN
    entries = steps(adapter, Outcome.UNKNOWN, caplog)
    assert entries[-1]["error"] == "RuntimeError"
    assert "privatevalue" not in caplog.text + json.dumps(entries)


def test_observer_owns_completion_and_only_publishes_once() -> None:
    ha = FakeHA()
    adapter = matter(ha)
    ctx = adapter.read().snapshot.context
    published: list[dict[str, object]] = []
    trace = Trace(TraceLog(published.append), adapter.backend)
    trace.receive(ctx.target, context=ctx, action=Action.STOP)
    reply = asyncio.run(
        adapter.dispatch(ctx, action=Action.STOP, _trace=trace, _observe=True)
    )
    assert reply is Handoff.HA_COMPLETED and not published
    trace.finish(verdict="context_changed")
    trace.interrupted()
    trace.finish()
    trace.step("late")
    (record,) = published
    assert record["trace_id"] == trace.trace_id
    assert record["last_step"] == "confirmation"
    assert record["outcome"] == "unknown"
    assert record["verdict"] == "context_changed"


@pytest.mark.parametrize("method", ["operation", "switch", "dispatch", "amps"])
def test_invalid_context_preserves_validation(method: str) -> None:
    adapter: Any = ocpp(FakeHA())
    if method == "switch":
        with pytest.raises(ValueError, match="Expected start or stop"):
            asyncio.run(adapter.request_switch(None, Action.LIMIT))
    elif method == "operation":
        assert asyncio.run(adapter.request_operation(None, "bad")) is Handoff.NOT_SENT
    elif method == "amps":
        assert asyncio.run(adapter.request_power_for_amps(None, 6)) is Handoff.NOT_SENT
    else:
        reply = asyncio.run(adapter.dispatch(None, action=Action.STOP))
        assert reply is Handoff.NOT_SENT
    (record,) = adapter.traces.records
    assert record["outcome"] == "not_sent"


def test_wrong_argument_type_keeps_request_step() -> None:
    adapter: Any = ocpp(FakeHA())
    assert asyncio.run(adapter.dispatch("bad", action=Action.STOP)) is Handoff.NOT_SENT
    with pytest.raises(AttributeError, match="context"):
        asyncio.run(adapter.apply("bad"))
    dispatch, apply = adapter.traces.records
    assert dispatch["reason"] == "stale_context"
    assert apply["last_step"] == "error"
    for record in (dispatch, apply):
        request = record["steps"][0]
        assert request["step"] == "request"
        assert request["target"] is request["epoch"] is None


@pytest.mark.parametrize("error", [ValueError(), asyncio.CancelledError()])
def test_amp_read_failure_ends_trace(
    error: BaseException, monkeypatch: pytest.MonkeyPatch
) -> None:
    adapter = Rig().adapter()
    context = adapter.read().snapshot.context

    def fail() -> None:
        raise error

    monkeypatch.setattr(adapter, "read", fail)
    with pytest.raises(type(error)) as caught:
        asyncio.run(adapter.request_power_for_amps(context, 7))
    assert caught.value is error
    (record,) = adapter.traces.records
    assert record["outcome"] == "not_sent"
    assert record["last_step"] == (
        "cancelled" if isinstance(error, asyncio.CancelledError) else "error"
    )


def test_protocol_status_comes_from_assessment() -> None:
    trace = Trace(TraceLog(), "ocpp")
    trace.receive(action=Action.STOP)
    trace.handoff = Handoff.HA_COMPLETED
    trace.assessment = Assessment(
        verdict=Verdict.NOT_CONFIRMED,
        ha_reply=trace.handoff,
        protocol_acceptance=ProtocolStatus.REJECTED,
        offered_limit_ma=None,
        offered_limit_w=None,
        measured_power_w=None,
        power_evidence=PowerEvidence.UNKNOWN,
    )
    trace.finish(Outcome.UNKNOWN)
    (record,) = trace.log.records
    assert record["protocol_status"] == trace.assessment.protocol_acceptance
    assert record["outcome"] == "unknown"


def test_rounding_reports_the_final_supported_step() -> None:
    ha = FakeHA()
    adapter = watt_ocpp(ha, phases=1)
    ha.states["number.session_power"].attributes.update(min=1000, max=5000, step=150)
    ctx = adapter.read().snapshot.context
    assert asyncio.run(adapter.request_power(ctx, 3500)) is Handoff.HA_COMPLETED
    sent = ha.services.calls[0][2]["value"]
    assert sent == 1150
    record = json.loads(json.dumps(adapter.traces.records[0]))
    aligned = [s["aligned_watts"] for s in record["steps"] if "aligned_watts" in s]
    assert aligned == [sent, sent]


def test_gate_reports_missing_services() -> None:
    rig = Rig()
    adapter = EntityAdapter(
        rig.states,
        OUTLET,
        {"connected": PLUG, "limit_control": LIMIT},
        control_scope="outlet",
        manual_guard=GUARD,
        allow_manual=True,
        clock=lambda: rig.now,
    )
    ctx = adapter.read().snapshot.context
    assert asyncio.run(adapter.request_current(ctx, 6750)) is Handoff.NOT_SENT
    record = json.loads(json.dumps(adapter.traces.records[0]))
    assert record["reason"] == "unguarded"
    gate = next(step for step in record["steps"] if step["step"] == "gate")
    assert gate["guard_on"] and gate["armed"]
    assert gate["services_available"] is False


@pytest.mark.parametrize("fail_at", [1, 2])
def test_simulator_read_exception_closes_trace(fail_at: int) -> None:
    count = 0

    def clock() -> datetime:
        nonlocal count
        count += 1
        if count == fail_at:
            raise RuntimeError("clock failure")
        return datetime.now(UTC)

    sim = Simulator(clock=clock)
    deadline = datetime.now(UTC) + timedelta(seconds=30)
    cmd = Command(sim.context, 1, Action.LIMIT, deadline, 6900)
    with pytest.raises(RuntimeError, match="clock failure"):
        asyncio.run(sim.apply(cmd))
    (trace,) = sim.traces.records
    assert trace["last_step"] == "error"
    assert trace["outcome"] == "not_sent"
    assert not sim.sent


def test_generic_ha_call_has_no_protocol_labels() -> None:
    reading = Rig().adapter().read()
    trace = Trace(TraceLog(), "ha")
    trace.receive(context=reading.snapshot.context, action=Action.STOP)
    home_assistant._trace_call(
        trace,
        "switch",
        "turn_off",
        {"entity_id": "switch.example"},
        Action.STOP,
        reading,
        None,
    )
    trace.finish(Outcome.UNKNOWN)
    call = trace.steps[-1]
    assert call["step"] == "call"
    assert "matter_command" not in call and "attribute" not in call
    assert "ocpp_intent" not in call
