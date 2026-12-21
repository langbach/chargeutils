import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from chargeutils.home_assistant import (
    Handoff,
    MatterAdapter,
    OcppAdapter,
)
from chargeutils.interfaces import Charger
from chargeutils.model import Action, Command, CurrentLimitKind, Outcome, Reason, Target


@dataclass
class FakeState:
    state: str
    attributes: dict[str, object] = field(default_factory=dict)
    last_changed: datetime = field(default_factory=lambda: datetime.now(UTC))


class FakeServices:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, object]]] = []
        self.timeout = False
        self.gate = asyncio.Event()
        self.gate.set()

    async def async_call(
        self, domain: str, service: str, data: dict[str, object], *, blocking: bool
    ) -> None:
        assert blocking
        self.calls.append((domain, service, data))
        await self.gate.wait()
        if self.timeout:
            raise TimeoutError


class FakeHA:
    def __init__(self) -> None:
        self.services = FakeServices()
        self.states = {
            "sensor.status": FakeState("Charging"),
            "switch.control": FakeState("on"),
            "binary_sensor.plug": FakeState("on"),
            "binary_sensor.charging": FakeState("off"),
            "binary_sensor.enabled": FakeState("on"),
            "sensor.current": FakeState("12000", {"unit_of_measurement": "mA"}),
            "number.session": FakeState(
                "16",
                {
                    "unit_of_measurement": "A",
                    "min": 6,
                    "max": 16,
                    "step": 1,
                    "confirmed_current": 12,
                    "transaction_id": 42,
                    "charger_generation": 3,
                },
            ),
        }


TARGET = Target("garage", "1")


def ocpp(ha: FakeHA, *, manual: bool = True) -> OcppAdapter:
    return OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        session_current="number.session",
        charge_control="switch.control",
        power="sensor.power",
        allow_manual=manual,
    )


def matter(
    ha: FakeHA, *, current: str = "sensor.current", start: bool = False
) -> MatterAdapter:
    return MatterAdapter(
        ha,
        TARGET,
        plug="binary_sensor.plug",
        charging="binary_sensor.charging",
        supply="binary_sensor.enabled",
        current_limit=current,
        charge_control="switch.control",
        power="sensor.power",
        allow_manual=True,
        start_supported=start,
    )


def test_confirmed_limit_not_optimistic_slider() -> None:
    ha = FakeHA()
    adapter = ocpp(ha)
    state = adapter.read().snapshot
    assert (state.connected, state.enabled, state.charging) == (True, None, True)
    assert state.current_limit_ma == 12000
    assert state.context.session_id == "42"
    ha.states["sensor.status"] = FakeState("SuspendedEV")
    suspended = adapter.read().snapshot
    assert suspended.connected and not suspended.charging
    assert suspended.context == state.context


def test_matter_has_three_separate_facts_and_no_session() -> None:
    ha = FakeHA()
    adapter = matter(ha)
    state = adapter.read().snapshot
    assert (state.connected, state.enabled, state.charging) == (True, True, False)
    assert state.context.session_id is None
    assert state.current_limit_ma == 12000
    assert adapter.read().adjustable_current is None
    assert (
        asyncio.run(adapter.request_current(state.context, 10000)) is Handoff.NOT_SENT
    )
    assert not ha.services.calls


def test_manual_disabled_and_wrong_target() -> None:
    ha = FakeHA()
    adapter = ocpp(ha, manual=False)
    ctx = adapter.read().snapshot.context
    assert asyncio.run(adapter.request_current(ctx, 10000)) is Handoff.NOT_SENT
    assert asyncio.run(adapter.request_switch(ctx, Action.STOP)) is Handoff.NOT_SENT
    with pytest.raises(ValueError):
        asyncio.run(adapter.snapshot(Target("garage", "2")))
    with pytest.raises(ValueError):
        OcppAdapter(ha, Target("garage", None), status="sensor.status")
    with pytest.raises(ValueError):
        matter(ha, current="number.first,number.second")
    assert not ha.services.calls


@pytest.mark.parametrize("ma", [0, 5900, 10100, 17000, -1])
def test_never_round_current(ma: int) -> None:
    ha = FakeHA()
    adapter = ocpp(ha)
    ctx = adapter.read().snapshot.context
    assert asyncio.run(adapter.request_current(ctx, ma)) is Handoff.NOT_SENT
    assert not ha.services.calls


def test_matter_milliamps_and_replug() -> None:
    ha = FakeHA()
    ha.states["number.limit"] = FakeState(
        "16000", {"min": 6000, "max": 16000, "step": 100, "unit_of_measurement": "mA"}
    )
    adapter = matter(ha, current="number.limit")
    ctx = adapter.read().snapshot.context
    assert asyncio.run(adapter.request_current(ctx, 10100)) is Handoff.HA_COMPLETED
    assert ha.services.calls == [
        ("number", "set_value", {"entity_id": "number.limit", "value": 10100})
    ]
    ha.states["binary_sensor.plug"].last_changed += timedelta(seconds=1)
    assert asyncio.run(adapter.request_current(ctx, 12000)) is Handoff.NOT_SENT
    assert len(ha.services.calls) == 1


@pytest.mark.parametrize("key", ["transaction_id", "charger_generation"])
def test_changed_session_while_waiting(key: str) -> None:
    async def run() -> None:
        ha = FakeHA()
        adapter = ocpp(ha)
        ctx = adapter.read().snapshot.context
        ha.services.gate.clear()
        first = asyncio.create_task(adapter.request_current(ctx, 10000))
        await asyncio.sleep(0)
        second = asyncio.create_task(adapter.request_current(ctx, 12000))
        await asyncio.sleep(0)
        ha.states["number.session"].attributes[key] = 99
        ha.services.gate.set()
        assert await first is Handoff.HA_COMPLETED
        assert await second is Handoff.NOT_SENT
        assert ha.services.calls == [
            ("number", "set_value", {"entity_id": "number.session", "value": 10})
        ]

    asyncio.run(run())


def test_no_station_fallback_and_no_retry() -> None:
    ha = FakeHA()
    adapter = ocpp(ha)
    ctx = adapter.read().snapshot.context
    ha.services.timeout = True
    assert asyncio.run(adapter.request_current(ctx, 10000)) is Handoff.UNKNOWN
    del ha.states["number.session"].attributes["transaction_id"]
    assert adapter.read().adjustable_current is None
    assert asyncio.run(adapter.request_current(ctx, 10000)) is Handoff.NOT_SENT
    assert len(ha.services.calls) == 1


def test_guarded_send_never_downgraded() -> None:
    ha = FakeHA()
    adapters: list[Charger] = [ocpp(ha), matter(ha)]
    for adapter in adapters:
        state = asyncio.run(adapter.snapshot(TARGET))
        assert not state.capabilities.guarded_send
        stop = Command(
            state.context, 1, Action.STOP, datetime.now(UTC) + timedelta(seconds=30)
        )
        result = asyncio.run(adapter.apply(stop))
        assert result.outcome is Outcome.NOT_SENT
        assert result.reason is Reason.UNGUARDED
    assert not ha.services.calls


def test_matter_start_opt_in() -> None:
    ha = FakeHA()
    ha.states["switch.control"] = FakeState("off")
    ha.states["binary_sensor.enabled"] = FakeState("off")
    adapter = matter(ha)
    assert Action.START not in adapter.read().snapshot.capabilities.actions
    enabled = matter(ha, start=True)
    ctx = enabled.read().snapshot.context
    assert (
        asyncio.run(enabled.request_switch(ctx, Action.START)) is Handoff.HA_COMPLETED
    )
    assert ha.services.calls == [("switch", "turn_on", {"entity_id": "switch.control"})]


def test_power_needs_source_time_in_current_context() -> None:
    ha = FakeHA()
    adapter = ocpp(ha)
    ha.states["sensor.power"] = FakeState("6.9", {"unit_of_measurement": "kW"})
    assert adapter.read().reported_power_w == 6900
    assert adapter.read().snapshot.power_w is None
    attrs = ha.states["sensor.power"].attributes
    stamp = datetime.now(UTC)
    attrs["source_timestamp"] = stamp.isoformat()
    state = adapter.read().snapshot
    assert state.observed_at == stamp and state.power_w == 6900
    ha.states["number.session"].attributes["transaction_id"] = 52
    assert adapter.read().snapshot.power_w is None


@pytest.mark.parametrize("raw", ["unavailable", "unknown", "nan", "inf", "-1", "bad"])
def test_missing_or_invalid_reading(raw: str) -> None:
    ha = FakeHA()
    ha.states["sensor.current"].state = raw
    assert matter(ha).read().snapshot.current_limit_ma is None


def test_ocpp_preparing_and_unavailable() -> None:
    ha = FakeHA()
    ha.states["sensor.status"] = FakeState("Preparing")
    ha.states["number.session"] = FakeState("unavailable")
    ha.states["switch.control"] = FakeState("off")
    adapter = ocpp(ha)
    state = adapter.read().snapshot
    assert state.connected is None
    assert (
        asyncio.run(adapter.request_switch(state.context, Action.START))
        is Handoff.HA_COMPLETED
    )
    assert ha.services.calls == [("switch", "turn_on", {"entity_id": "switch.control"})]
    ha.states["sensor.status"] = FakeState("unavailable")
    assert not adapter.read().snapshot.capabilities.actions


def test_invalid_metadata_does_not_enable_writes() -> None:
    ha = FakeHA()
    adapter = ocpp(ha)
    attrs = ha.states["number.session"].attributes
    for invalid in ("nan", "1e999999999", None, 0, -1):
        attrs["step"] = invalid
        assert adapter.read().adjustable_current is None
    assert not ha.services.calls


def test_equal_limits_have_different_meanings() -> None:
    ha = FakeHA()
    session = ocpp(ha).read().snapshot
    maximum = matter(ha).read().snapshot
    assert session.current_limit_ma == maximum.current_limit_ma == 12000
    assert session.current_limit_kind is CurrentLimitKind.ACCEPTED_SESSION_LIMIT
    assert maximum.current_limit_kind is CurrentLimitKind.USER_MAXIMUM
    assert not ha.services.calls


@pytest.mark.parametrize(
    "change",
    [
        {"transaction_id": None},
        {"charger_generation": None},
        {"profile_purpose": "TxDefaultProfile"},
        {"restored": True},
        {"confirmed_current": None},
    ],
)
def test_unproven_current_is_never_labelled_session_limit(
    change: dict[str, object],
) -> None:
    ha = FakeHA()
    ha.states["number.session"].attributes.update(change)
    assert ocpp(ha).read().snapshot.current_limit_kind is None


def test_missing_matter_value_has_no_kind() -> None:
    ha = FakeHA()
    ha.states["sensor.current"].state = "unknown"
    assert matter(ha).read().snapshot.current_limit_kind is None


@pytest.mark.parametrize(
    ("source", "change"),
    [
        ("sensor.status", {"restored": True}),
        ("number.session", {"restored": True}),
        ("number.session", {"profile_purpose": "TxDefaultProfile"}),
        ("number.session", {"charging_profile_purpose": "TxDefaultProfile"}),
        (
            "number.session",
            {
                "profile_purpose": "TxProfile",
                "charging_profile_purpose": "TxDefaultProfile",
            },
        ),
        ("number.session", {"profile_purpose": None}),
    ],
)
def test_untrusted_session_cannot_set_current(
    source: str, change: dict[str, object]
) -> None:
    ha = FakeHA()
    adapter = ocpp(ha)
    ctx = adapter.read().snapshot.context
    original = ha.states[source].attributes.copy()
    ha.states[source].attributes.update(change)
    reading = adapter.read()
    assert reading.snapshot.current_limit_kind is None
    assert reading.snapshot.current_limit_ma is None
    assert reading.adjustable_current is None
    assert asyncio.run(adapter.request_current(ctx, 10000)) is Handoff.NOT_SENT
    ha.states[source].attributes = original
    fresh = adapter.read().snapshot.context
    assert fresh.session_id == ctx.session_id
    assert fresh.epoch != ctx.epoch
    assert asyncio.run(adapter.request_current(ctx, 10000)) is Handoff.NOT_SENT
    assert not ha.services.calls
    assert asyncio.run(adapter.request_current(fresh, 10000)) is Handoff.HA_COMPLETED


def test_explicit_session_profile_keeps_confirmed_current() -> None:
    ha = FakeHA()
    ha.states["number.session"].attributes["profile_purpose"] = "TxProfile"
    reading = ocpp(ha).read()
    assert (
        reading.snapshot.current_limit_kind is CurrentLimitKind.ACCEPTED_SESSION_LIMIT
    )
    assert reading.snapshot.current_limit_ma == 12000
    assert reading.adjustable_current is not None


def test_restored_matter_limit_is_not_a_live_user_maximum() -> None:
    ha = FakeHA()
    state = ha.states["number.limit"] = FakeState(
        "16000", {"min": 6000, "max": 16000, "step": 100, "unit_of_measurement": "mA"}
    )
    adapter = matter(ha, current="number.limit")
    before = adapter.read().snapshot.context
    state.attributes["restored"] = True
    reading = adapter.read()
    assert reading.snapshot.current_limit_ma is None
    assert reading.snapshot.current_limit_kind is None
    assert reading.adjustable_current is None
    state.attributes.pop("restored")
    assert adapter.read().snapshot.current_limit_kind is CurrentLimitKind.USER_MAXIMUM
    assert asyncio.run(adapter.request_current(before, 10000)) is Handoff.NOT_SENT
    assert not ha.services.calls
