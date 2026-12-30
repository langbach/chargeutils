"""Recheck the same outlet after its writable range or actions change."""

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from test_home_assistant import FakeHA, FakeState
from test_manual_guard import guarded_ocpp
from test_watt_path import watt_ocpp

from chargeutils.home_assistant import Handoff, PowerRange
from chargeutils.model import Action, Command, Operation, Reason


@pytest.mark.parametrize("kind", ["power", "current", "switch"])
def test_dispatch_rechecks_queued_permissions(kind: str) -> None:
    async def run() -> None:
        ha = FakeHA()
        adapter = watt_ocpp(ha) if kind == "power" else guarded_ocpp(ha)
        if kind != "power":
            ha.states["input_boolean.manual"] = FakeState("on")
            adapter.set_manual(True)
        context = adapter.read().snapshot.context
        assert adapter.yielding()
        async with adapter._lock:
            if kind == "power":
                request = adapter.request_power(context, 6900)
            elif kind == "current":
                request = adapter.request_current(context, 10000)
            else:
                request = adapter.request_switch(context, Action.STOP)
            task = asyncio.create_task(request)
            await asyncio.sleep(0)
            assert not task.done()
            if kind == "power":
                ha.states["number.session_power"].attributes["min"] = 7590
            elif kind == "current":
                ha.states["number.session"].attributes["max"] = 8
            else:
                ha.states["switch.control"].state = "unavailable"
            assert adapter.read().snapshot.context == context
        assert await task is Handoff.NOT_SENT
        assert not ha.services.calls

    asyncio.run(run())


def test_unguarded_adapter_refuses_ineligible_commands() -> None:
    ha = FakeHA()
    adapter = watt_ocpp(ha)
    ctx = adapter.read().snapshot.context
    now = datetime.now(UTC)
    command = Command(ctx, 1, Action.CLEAR, now + timedelta(minutes=1))
    for request, reason in (
        (replace(command, context=replace(ctx, epoch="old")), Reason.STALE_CONTEXT),
        (replace(command, expires_at=now), Reason.EXPIRED),
        (command, Reason.UNSUPPORTED),
    ):
        assert asyncio.run(adapter.apply(request)).reason is reason
    with pytest.raises(ValueError):
        asyncio.run(adapter.request_switch(ctx, Action.LIMIT))
    raw = Operation.START_TRANSACTION.value
    assert asyncio.run(adapter.request_operation(ctx, raw)) is Handoff.NOT_SENT  # type: ignore[arg-type]
    assert (
        asyncio.run(adapter.request_operation(ctx, Operation.ENABLE_CHARGING))
        is Handoff.NOT_SENT
    )
    assert not ha.services.calls


def test_power_range_enforces_exact_positive_steps() -> None:
    limits = PowerRange(400, 2000, 200)
    assert limits.permits(400) and limits.permits(2000)
    for value in (0, 200, 500, 2200, True):
        assert not limits.permits(value)
