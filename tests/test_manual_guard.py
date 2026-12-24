"""A manual write needs an explicit hand-over from the controller that normally owns the outlet."""

import asyncio

import pytest
from test_home_assistant import TARGET, FakeHA, FakeState

from chargeutils.home_assistant import Handoff, MatterAdapter, OcppAdapter
from chargeutils.model import Action


def guarded_ocpp(ha: FakeHA, guard: str = "input_boolean.manual") -> OcppAdapter:
    return OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        session_current="number.session",
        charge_control="switch.control",
        profile_type="A",
        allow_manual=True,
        manual_guard=guard,
    )


@pytest.mark.parametrize("state", [None, "off", "unavailable", "unknown", "ON"])
def test_only_an_explicit_on_hands_over(state: str | None) -> None:
    ha = FakeHA()
    if state is not None:
        ha.states["input_boolean.manual"] = FakeState(state)
    adapter = guarded_ocpp(ha)
    ctx = adapter.read().snapshot.context
    assert asyncio.run(adapter.request_current(ctx, 10000)) is Handoff.NOT_SENT
    assert asyncio.run(adapter.request_switch(ctx, Action.STOP)) is Handoff.NOT_SENT
    assert not ha.services.calls


def test_on_allows_the_request() -> None:
    ha = FakeHA()
    ha.states["input_boolean.manual"] = FakeState("on")
    adapter = guarded_ocpp(ha)
    ctx = adapter.read().snapshot.context
    assert asyncio.run(adapter.request_current(ctx, 10000)) is Handoff.HA_COMPLETED
    assert len(ha.services.calls) == 1


@pytest.mark.parametrize("operation", [Action.START, Action.STOP, Action.LIMIT])
def test_waiting_cannot_make_an_ineligible_request_valid(operation: Action) -> None:
    async def run() -> None:
        ha = FakeHA()
        ha.states["input_boolean.manual"] = FakeState("on")
        if operation is Action.START:
            ha.states["sensor.status"] = FakeState("Preparing")
            ha.states["number.session"] = FakeState("unavailable")
        if operation is Action.LIMIT:
            ha.states["number.session"].attributes["max"] = 8
        else:
            ha.states["switch.control"] = FakeState("unavailable")
        adapter = guarded_ocpp(ha)
        ctx = adapter.read().snapshot.context

        async def submit() -> Handoff:
            if operation is Action.LIMIT:
                return await adapter.request_current(ctx, 10000)
            return await adapter.request_switch(ctx, operation)

        async with adapter._lock:
            task = asyncio.create_task(submit())
            await asyncio.sleep(0)
            if operation is Action.LIMIT:
                ha.states["number.session"].attributes["max"] = 16
            else:
                ha.states["switch.control"] = FakeState(
                    "off" if operation is Action.START else "on"
                )
        assert await task is Handoff.NOT_SENT
        assert not ha.services.calls
        assert await submit() is Handoff.HA_COMPLETED
        assert len(ha.services.calls) == 1

    asyncio.run(run())


def test_hand_over_withdrawn_while_a_request_waits() -> None:
    async def run() -> None:
        ha = FakeHA()
        ha.states["input_boolean.manual"] = FakeState("on")
        adapter = guarded_ocpp(ha)
        ctx = adapter.read().snapshot.context
        ha.services.gate.clear()
        first = asyncio.create_task(adapter.request_current(ctx, 10000))
        await asyncio.sleep(0)
        second = asyncio.create_task(adapter.request_current(ctx, 12000))
        await asyncio.sleep(0)
        ha.states["input_boolean.manual"] = FakeState("off")
        ha.services.gate.set()
        assert await first is Handoff.HA_COMPLETED
        assert await second is Handoff.NOT_SENT
        assert len(ha.services.calls) == 1

    asyncio.run(run())


def test_guard_cannot_enable_manual_writes_on_its_own() -> None:
    ha = FakeHA()
    ha.states["input_boolean.manual"] = FakeState("on")
    adapter = OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        session_current="number.session",
        profile_type="A",
        allow_manual=False,
        manual_guard="input_boolean.manual",
    )
    ctx = adapter.read().snapshot.context
    assert asyncio.run(adapter.request_current(ctx, 10000)) is Handoff.NOT_SENT
    assert not ha.services.calls


@pytest.mark.parametrize(
    "entity", ["sensor.guard", "input_boolean.a,input_boolean.b", "x"]
)
def test_guard_must_be_one_boolean_like_entity(entity: str) -> None:
    with pytest.raises(ValueError):
        guarded_ocpp(FakeHA(), entity)


def test_matter_accepts_the_same_guard() -> None:
    ha = FakeHA()
    ha.states["input_boolean.manual"] = FakeState("off")
    adapter = MatterAdapter(
        ha,
        TARGET,
        plug="binary_sensor.plug",
        charging="binary_sensor.charging",
        supply="binary_sensor.enabled",
        current_limit="sensor.current",
        charge_control="switch.control",
        profile_type="A",
        allow_manual=True,
        manual_guard="input_boolean.manual",
    )
    ctx = adapter.read().snapshot.context
    assert asyncio.run(adapter.request_switch(ctx, Action.STOP)) is Handoff.NOT_SENT
    assert not ha.services.calls


@pytest.mark.parametrize("kind", ["ocpp", "matter"])
def test_manual_writes_without_a_guard_send_nothing(kind: str) -> None:
    """Enabling manual writes is not a hand-over: a missing guard fails closed."""
    ha = FakeHA()
    adapter: OcppAdapter | MatterAdapter
    if kind == "ocpp":
        adapter = OcppAdapter(
            ha,
            TARGET,
            status="sensor.status",
            session_current="number.session",
            charge_control="switch.control",
            profile_type="A",
            allow_manual=True,
        )
    else:
        adapter = MatterAdapter(
            ha,
            TARGET,
            plug="binary_sensor.plug",
            charging="binary_sensor.charging",
            supply="binary_sensor.enabled",
            current_limit="sensor.current",
            charge_control="switch.control",
            profile_type="A",
            allow_manual=True,
        )
    ctx = adapter.read().snapshot.context
    assert asyncio.run(adapter.request_current(ctx, 10000)) is Handoff.NOT_SENT
    assert asyncio.run(adapter.request_switch(ctx, Action.STOP)) is Handoff.NOT_SENT
    assert not ha.services.calls


def test_adapter_rejects_restored_guard_before_waiting_for_lock() -> None:
    async def run() -> None:
        ha = FakeHA()
        guard = "input_boolean.manual"
        ha.states[guard] = FakeState("on")
        adapter = guarded_ocpp(ha)
        ctx = adapter.read().snapshot.context
        ha.services.gate.clear()
        first = asyncio.create_task(adapter.request_current(ctx, 10000))
        await asyncio.sleep(0)
        queued = asyncio.create_task(adapter.request_current(ctx, 9000))
        await asyncio.sleep(0)
        ha.states[guard].attributes["restored"] = True
        second = asyncio.create_task(adapter.request_switch(ctx, Action.STOP))
        await asyncio.sleep(0)
        assert second.done()
        del ha.states[guard].attributes["restored"]
        ha.services.gate.set()
        assert await first is Handoff.HA_COMPLETED
        assert await queued is Handoff.NOT_SENT
        assert await second is Handoff.NOT_SENT
        assert len(ha.services.calls) == 1

    asyncio.run(run())


def test_control_switch_cannot_grant_itself_permission() -> None:
    with pytest.raises(ValueError, match="independent"):
        guarded_ocpp(FakeHA(), "switch.control")


@pytest.mark.parametrize("role", ["plug", "charging", "enabled"])
def test_matter_telemetry_cannot_grant_permission(role: str) -> None:
    with pytest.raises(ValueError, match="independent"):
        MatterAdapter(
            FakeHA(),
            TARGET,
            plug="binary_sensor.plug",
            charging="binary_sensor.charging",
            supply="binary_sensor.enabled",
            manual_guard="binary_sensor." + role,
        )


@pytest.mark.parametrize("observed", [True, False])
def test_guard_recovery_requires_new_manual_permission(observed: bool) -> None:
    ha = FakeHA()
    guard = "input_boolean.manual"
    ha.states[guard] = FakeState("on")
    adapter = guarded_ocpp(ha)
    ctx = adapter.read().snapshot.context
    assert asyncio.run(adapter.request_current(ctx, 10000)) is Handoff.HA_COMPLETED
    ha.states[guard] = FakeState("off")
    if observed:
        assert asyncio.run(adapter.request_current(ctx, 9000)) is Handoff.NOT_SENT
        adapter.set_manual(True)
    ha.states[guard] = FakeState("on")
    assert asyncio.run(adapter.request_current(ctx, 9000)) is Handoff.NOT_SENT
    assert not adapter.allow_manual
    assert len(ha.services.calls) == 1
    adapter.set_manual(True)
    assert asyncio.run(adapter.request_current(ctx, 9000)) is Handoff.HA_COMPLETED
    assert len(ha.services.calls) == 2


def waiting_car() -> tuple[FakeHA, OcppAdapter]:
    ha = FakeHA()
    ha.states["input_boolean.manual"] = FakeState("on")
    ha.states["sensor.status"] = FakeState("Preparing")
    ha.states["number.session"] = FakeState("unavailable")
    ha.states["switch.control"] = FakeState(
        "off",
        {
            "charger_generation": 3,
            "transaction_id": None,
            "devid": "garage",
            "conn_id": 2,
        },
    )
    return ha, guarded_ocpp(ha)


def test_tagged_dispatch_guard() -> None:
    """Only the live switch can supply an address. Never fall back to turn_on."""
    ha, adapter = waiting_car()

    def send(action: Action = Action.START) -> Handoff:
        return asyncio.run(
            adapter.dispatch(
                adapter.read().snapshot.context,
                action=action,
                id_tag="000AB",
            )
        )

    assert adapter.read().charger_generation == 3
    assert send(Action.STOP) is Handoff.NOT_SENT
    switch = ha.states["switch.control"]
    for change in (
        {"charger_generation": True},
        {"charger_generation": -1},
        {"transaction_id": "51"},
        {"conn_id": False},
        {"conn_id": 0},
        {"devid": " "},
        {"devid": ""},
        {"devid": 1},
    ):
        ha.states["switch.control"] = FakeState("off", {**switch.attributes, **change})
        assert send() is Handoff.NOT_SENT
    for state in ("on", "unavailable"):
        ha.states["switch.control"] = FakeState(state, switch.attributes)
        assert send() is Handoff.NOT_SENT
    ha.states["switch.control"] = switch
    ha.states["number.session"] = FakeState("16", {"charger_generation": 4})
    assert send() is Handoff.NOT_SENT
    ha.states["number.session"] = FakeState("16", {"charger_generation": 3})
    assert send() is Handoff.HA_COMPLETED
    assert ha.services.calls == [
        (
            "ocpp",
            "start_transaction",
            {"devid": "garage", "conn_id": 2, "id_tag": "000AB"},
        )
    ]


def test_tagged_target_changed_before_send() -> None:
    ha, adapter = waiting_car()

    def change(*args: object) -> None:
        ha.states["switch.control"].attributes.pop("transaction_id")

    ctx = adapter.read().snapshot.context
    result = asyncio.run(
        adapter.dispatch(ctx, action=Action.START, id_tag="001", on_send=change)
    )
    assert result is Handoff.NOT_SENT
    assert not ha.services.calls


def test_switch_generation_through_start() -> None:
    ha, adapter = waiting_car()
    before = adapter.read()
    ha.states["sensor.status"] = FakeState("Charging")
    assert adapter.read().connection_epoch == before.connection_epoch
    ha.states["switch.control"].attributes["transaction_id"] = "93"
    assert adapter.read().snapshot.context.session_id == "93"
    ha.states["number.session"] = FakeState(
        "16", {"charger_generation": 3, "transaction_id": "93"}
    )
    assert adapter.read().connection_epoch == before.connection_epoch
    ha.states["number.session"].attributes["transaction_id"] = "94"
    assert adapter.read().transaction_conflict
    ha.states["sensor.status"] = FakeState("Available")
    adapter.read()
    ha.states["sensor.status"] = FakeState("Charging")
    ha.states["number.session"].attributes["transaction_id"] = "93"
    assert adapter.read().transaction_conflict


@pytest.mark.parametrize("tag", ["", "X" * 21, " A", "A\n", 42])
def test_bad_tag_refused(tag: str) -> None:
    ha, adapter = waiting_car()
    assert (
        asyncio.run(
            adapter.dispatch(
                adapter.read().snapshot.context, action=Action.START, id_tag=tag
            )
        )
        is Handoff.NOT_SENT
    )
    assert not ha.services.calls


@pytest.mark.parametrize("partial", [{"charger_generation": 3}, {"transaction_id": 42}])
def test_partial_switch_report(partial: dict[str, object]) -> None:
    ha = FakeHA()
    ha.states["input_boolean.manual"] = FakeState("on")
    adapter = guarded_ocpp(ha)
    initial = adapter.read()
    ha.states["switch.control"] = FakeState("on", partial)
    live = adapter.read()
    assert not live.transaction_conflict
    assert live.adjustable_current == initial.adjustable_current is not None
    assert live.connection_epoch == initial.connection_epoch


def test_bad_address_cannot_hide_guard_loss() -> None:
    ha, adapter = waiting_car()
    ctx = adapter.read().snapshot.context
    ha.states["input_boolean.manual"].attributes["restored"] = True
    ha.states["switch.control"].attributes.pop("transaction_id")
    assert (
        asyncio.run(adapter.dispatch(ctx, action=Action.START, id_tag="001"))
        is Handoff.NOT_SENT
    )
    ha.states["input_boolean.manual"].attributes.clear()
    ha.states["switch.control"].attributes["transaction_id"] = None
    assert (
        asyncio.run(adapter.dispatch(ctx, action=Action.START, id_tag="001"))
        is Handoff.NOT_SENT
    )
    assert not ha.services.calls


def test_tagged_dispatch_rechecks_queued_address() -> None:
    async def run() -> None:
        ha, adapter = waiting_car()
        ctx = adapter.read().snapshot.context
        async with adapter._lock:
            request = asyncio.create_task(
                adapter.dispatch(ctx, action=Action.START, id_tag="001")
            )
            await asyncio.sleep(0)
            ha.states["switch.control"].attributes["conn_id"] = 1
        assert await request is Handoff.NOT_SENT
        assert not ha.services.calls

    asyncio.run(run())


def test_valid_tagged_callback_and_wrong_action() -> None:
    ha, adapter = waiting_car()
    ctx = adapter.read().snapshot.context
    assert (
        asyncio.run(
            adapter.dispatch(
                ctx, action=Action.START, id_tag="001", on_send=lambda *_: None
            )
        )
        is Handoff.HA_COMPLETED
    )
    assert len(ha.services.calls) == 1
    ha.states["sensor.status"] = FakeState("Charging")
    ha.states["switch.control"].state = "on"
    assert adapter._start_address() is None
    ctx = adapter.read().snapshot.context
    assert (
        asyncio.run(adapter.dispatch(ctx, action=Action.STOP, id_tag="001"))
        is Handoff.NOT_SENT
    )
    assert len(ha.services.calls) == 1


def test_conflicting_switch_cannot_revive_old_current_limit() -> None:
    ha = FakeHA()
    ha.states["input_boolean.manual"] = FakeState("on")
    ha.states["switch.control"] = FakeState(
        "on", {"charger_generation": 3, "transaction_id": 41}
    )
    previous = ha.states["number.session"]
    adapter = guarded_ocpp(ha)
    assert adapter.read().transaction_conflict
    ha.states["number.session"] = FakeState("unavailable")
    ha.states["switch.control"] = FakeState("off")
    ha.states["sensor.status"] = FakeState("Available")
    adapter.read()
    ha.states["sensor.status"] = FakeState("Charging")
    ha.states["number.session"] = previous
    assert adapter.read().adjustable_current is None
    assert adapter.read().transaction_conflict


def test_switch_fills_only_missing_session_evidence() -> None:
    ha, adapter = waiting_car()
    ha.states["number.session"] = FakeState("16", {"charger_generation": 3})
    epoch = adapter.read().connection_epoch
    ha.states["sensor.status"] = FakeState("Charging")
    ha.states["switch.control"] = FakeState(
        "on", {"charger_generation": 3, "transaction_id": "93"}
    )
    live = adapter.read()
    assert live.snapshot.context.session_id == "93"
    assert live.connection_epoch == epoch
    assert live.adjustable_current is None
    ha.states["number.session"] = FakeState("unavailable")
    ha.states["switch.control"] = FakeState("on", {"transaction_id": "17"})
    assert adapter.read().snapshot.context.session_id is None
    ha.states["switch.control"] = FakeState(
        "on", {"charger_generation": 3, "transaction_id": "S" * 129}
    )
    assert adapter.read().transaction_conflict


def test_missing_transaction_key_is_not_idle() -> None:
    """Preserve connection identity for observation without allowing another start."""
    ha, adapter = waiting_car()
    first = adapter.read()
    del ha.states["switch.control"].attributes["transaction_id"]
    second = adapter.read()
    assert second.charger_generation == 3
    assert second.connection_epoch == first.connection_epoch
    assert (
        asyncio.run(
            adapter.dispatch(second.snapshot.context, action=Action.START, id_tag="001")
        )
        is Handoff.NOT_SENT
    )
    assert not ha.services.calls


@pytest.mark.parametrize("partial", [False, True])
def test_preparing_transaction_is_not_idle_or_reusable(partial: bool) -> None:
    ha, adapter = waiting_car()
    attrs = ha.states["switch.control"].attributes
    attrs["transaction_id"] = "94"
    if partial:
        del attrs["charger_generation"]
    observed = adapter.read()
    assert Action.START not in observed.snapshot.capabilities.actions
    attrs.clear()
    ha.states["sensor.status"] = FakeState("Available")
    adapter.read()
    ha.states["sensor.status"] = FakeState("Charging")
    ha.states["number.session"] = FakeState(
        "16", {"charger_generation": 3, "transaction_id": "94"}
    )
    stale = adapter.read()
    assert stale.transaction_conflict
    assert stale.adjustable_current is None


@pytest.mark.parametrize("idle", ["Available", "Finishing"])
def test_disconnect_retires_switch_and_number_even_on_conflict(idle: str) -> None:
    ha, adapter = waiting_car()
    ha.states["sensor.status"] = FakeState(idle)
    ha.states["switch.control"].attributes["transaction_id"] = 41
    ha.states["number.session"] = FakeState(
        "12",
        {
            "transaction_id": 42,
            "charger_generation": 3,
            "unit_of_measurement": "A",
            "min": 6,
            "max": 16,
            "step": 1,
            "confirmed_current": 12,
        },
    )
    adapter.read()
    ha.states["sensor.status"] = FakeState("Charging")
    for tx in (41, 42):
        ha.states["switch.control"].attributes["transaction_id"] = tx
        ha.states["number.session"].attributes["transaction_id"] = tx
        reading = adapter.read()
        assert (
            asyncio.run(adapter.request_current(reading.snapshot.context, 10000))
            is Handoff.NOT_SENT
        )
    assert not ha.services.calls


def test_two_queued_tags_only_send_one_start() -> None:
    from datetime import UTC, datetime, timedelta

    async def run() -> None:
        ha, adapter = waiting_car()
        now = datetime.now(UTC)
        adapter._clock = lambda: now
        ctx = adapter.read().snapshot.context
        ha.services.gate.clear()
        async with adapter._lock:
            tasks = [
                asyncio.create_task(
                    adapter.dispatch(ctx, action=Action.START, id_tag=tag)
                )
                for tag in ("001", "002")
            ]
            await asyncio.sleep(0)
            assert all(not task.done() for task in tasks)
            assert not ha.services.calls
        await asyncio.sleep(0)
        assert len(ha.services.calls) == 1
        now += timedelta(seconds=91)
        ha.services.gate.set()
        first, second = await asyncio.gather(*tasks)
        assert (first, second) == (Handoff.HA_COMPLETED, Handoff.NOT_SENT)
        assert [data["id_tag"] for _, _, data in ha.services.calls] == ["001"]

    asyncio.run(run())


def test_slow_start_rejects_duplicate_even_after_deadline() -> None:
    from datetime import UTC, datetime, timedelta

    async def run() -> None:
        ha, adapter = waiting_car()
        now = datetime.now(UTC)
        adapter._clock = lambda: now
        ctx = adapter.read().snapshot.context
        ha.services.gate.clear()
        first = asyncio.create_task(
            adapter.dispatch(ctx, action=Action.START, id_tag="001")
        )
        await asyncio.sleep(0)
        second = asyncio.create_task(
            adapter.dispatch(ctx, action=Action.START, id_tag="002")
        )
        await asyncio.sleep(0)
        now += timedelta(seconds=91)
        third = asyncio.create_task(
            adapter.dispatch(ctx, action=Action.START, id_tag="003")
        )
        await asyncio.sleep(0)
        ha.services.gate.set()
        assert await first is Handoff.HA_COMPLETED
        assert await second is Handoff.NOT_SENT
        assert await third is Handoff.NOT_SENT
        assert len(ha.services.calls) == 1

    asyncio.run(run())


def test_failed_tagged_start_never_logs_the_tag(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def run() -> None:
        ha, adapter = waiting_car()

        async def reject(*args: object, **kwargs: object) -> None:
            ha.services.calls.append(("ocpp", "start_transaction", {}))
            raise RuntimeError(f"rejected {args}")

        ha.services.async_call = reject  # type: ignore[method-assign,assignment]
        reply = await adapter.dispatch(
            adapter.read().snapshot.context, action=Action.START, id_tag="001ABC"
        )
        assert reply is Handoff.UNKNOWN
        assert len(ha.services.calls) == 1

    asyncio.run(run())
    assert "ocpp.start_transaction failed" in caplog.text
    assert "RuntimeError" in caplog.text
    assert "001ABC" not in caplog.text
