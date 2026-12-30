import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from chargeutils.home_assistant import (
    Handoff,
    LimitSensor,
    MatterAdapter,
    OcppAdapter,
)
from chargeutils.interfaces import Charger
from chargeutils.model import (
    Action,
    Command,
    CurrentLimitKind,
    LimitLifetime,
    LimitMeaning,
    LimitUnit,
    Outcome,
    Reason,
    Target,
)
from chargeutils.verify import Request, assess, sample_from_reading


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


def hand_over(ha: FakeHA) -> str:
    ha.states.setdefault("input_boolean.manual", FakeState("on"))
    return "input_boolean.manual"


def ocpp(ha: FakeHA, *, manual: bool = True) -> OcppAdapter:
    return OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        session_current="number.session",
        charge_control="switch.control",
        power="sensor.power",
        allow_manual=manual,
        manual_guard=hand_over(ha),
        profile_type="A",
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
        manual_guard=hand_over(ha),
        profile_type="A",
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


@pytest.mark.parametrize("key", ["source_timestamp", "measured_at"])
def test_power_needs_source_time_in_current_context(key: str) -> None:
    ha = FakeHA()
    adapter = ocpp(ha)
    ha.states["sensor.power"] = FakeState("6.9", {"unit_of_measurement": "kW"})
    assert adapter.read().reported_power_w == 6900
    assert adapter.read().snapshot.power_w is None
    attrs = ha.states["sensor.power"].attributes
    stamp = datetime.now(UTC)
    attrs[key] = stamp.isoformat()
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


@pytest.mark.parametrize("key", ["source_timestamp", "measured_at"])
def test_multiple_limits_preserve_target_units_and_source_time(key: str) -> None:
    ha = FakeHA()
    station = Target("garage", None)
    observed = datetime.now(UTC) - timedelta(minutes=2)
    ha.states["sensor.station_limit"] = FakeState(
        "6.9", {"unit_of_measurement": "kW", key: observed.isoformat()}
    )
    adapter = OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        session_current="number.session",
        limit_sensors=(LimitSensor("sensor.station_limit", station),),
    )
    snap = adapter.read().snapshot
    session, site = snap.limits
    assert session.target == TARGET and session.session == snap.context
    assert session.lifetime is LimitLifetime.SESSION
    assert session.value == snap.current_limit_ma == 12000
    assert session.unit is LimitUnit.MILLIAMPERE and session.observed_at is None
    assert session.meaning is LimitMeaning.ACCEPTED_SETTING
    assert site.target == station and site.session is None
    assert site.value == 6900 and site.unit is LimitUnit.WATT
    assert site.observed_at == observed and site.lifetime is LimitLifetime.UNKNOWN
    assert site.source == "sensor.station_limit"
    assert not snap.capabilities.actions
    assert asyncio.run(adapter.request_current(snap.context, 10000)) is Handoff.NOT_SENT
    ha.states["number.session"].attributes["transaction_id"] = None
    only_station = adapter.read().snapshot
    assert only_station.limits == (site,)
    assert only_station.current_limit_ma is None
    assert not ha.services.calls


def test_matter_user_limit_coexists_with_zero_reported_maximum() -> None:
    ha = FakeHA()
    ha.states["sensor.current"].state = "0"
    ha.states["sensor.max"] = FakeState("0", {"unit_of_measurement": "A"})
    adapter = MatterAdapter(
        ha,
        TARGET,
        plug="binary_sensor.plug",
        supply="binary_sensor.enabled",
        charging="binary_sensor.charging",
        current_limit="sensor.current",
        limit_sensors=(LimitSensor("sensor.max", TARGET),),
    )
    user, maximum = adapter.read().snapshot.limits
    assert user.meaning is LimitMeaning.USER_MAXIMUM
    assert user.lifetime is LimitLifetime.UNTIL_CHANGED
    assert maximum.meaning is LimitMeaning.REPORTED_MAXIMUM
    assert user.value == maximum.value == 0
    assert maximum.unit is LimitUnit.MILLIAMPERE
    assert not ha.services.calls


@pytest.mark.parametrize(
    ("value", "unit"),
    [("unknown", "W"), ("3", "Wh"), ("-1", "W"), ("0.5", "mA"), ("NaN", "A")],
)
def test_bad_secondary_limit_is_isolated(value: str, unit: str) -> None:
    ha = FakeHA()
    adapter = OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        session_current="number.session",
        limit_sensors=(LimitSensor("sensor.max", TARGET),),
    )
    expected = adapter.read().snapshot.limits
    assert len(expected) == 1
    ha.states["sensor.max"] = FakeState(value, {"unit_of_measurement": unit})
    assert adapter.read().snapshot.limits == expected
    ha.states["sensor.max"] = FakeState(
        "16", {"unit_of_measurement": "A", "restored": True}
    )
    assert adapter.read().snapshot.limits == expected


@pytest.mark.parametrize(
    "stamp", ["invalid", "2026-01-01T00:00:00", "2999-01-01T00:00:00Z"]
)
def test_limit_time_is_never_fabricated(stamp: str) -> None:
    ha = FakeHA()
    ha.states["sensor.max"] = FakeState(
        "1000", {"unit_of_measurement": "W", "source_timestamp": stamp}
    )
    adapter = OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        limit_sensors=(LimitSensor("sensor.max", TARGET),),
    )
    assert adapter.read().snapshot.limits[0].observed_at is None


def test_limit_bindings_must_be_distinct_and_local() -> None:
    ha = FakeHA()
    binding = LimitSensor("sensor.max", TARGET)
    for extra in (
        (binding, binding),
        (LimitSensor("sensor.other", Target("other", None)),),
        (LimitSensor("sensor.status", TARGET),),
        (LimitSensor("sensor.power", TARGET),),
    ):
        with pytest.raises(ValueError):
            OcppAdapter(
                ha,
                TARGET,
                status="sensor.status",
                power="sensor.power",
                limit_sensors=extra,
            )
    with pytest.raises(ValueError):
        LimitSensor("number.station", TARGET)


def test_session_limit_time_does_not_cross_connection_generations() -> None:
    ha = FakeHA()
    adapter = ocpp(ha)
    first = adapter.read().snapshot
    attrs = ha.states["number.session"].attributes
    stamp = datetime.now(UTC)
    attrs["source_timestamp"] = stamp.isoformat()
    live = adapter.read().snapshot
    assert live.limits[0].observed_at == stamp
    assert live.context == first.context
    attrs["source_timestamp"] = (stamp - timedelta(minutes=1)).isoformat()
    attrs["charger_generation"] = 4
    after = adapter.read().snapshot
    assert after.context.session_id == first.context.session_id
    assert after.context.epoch != first.context.epoch
    assert after.limits[0].observed_at is None


def test_round2_undated_snapshot() -> None:
    from chargeutils.verify import Request, Verdict, judge

    ha = FakeHA()
    adapter = ocpp(ha)
    now = datetime.now(UTC)
    adapter._clock = lambda: now
    ctx = adapter.read().snapshot.context
    req = Request(ctx, now, now + timedelta(seconds=90), milliamps=12000)
    assert asyncio.run(adapter.request_current(ctx, 12000)) is Handoff.HA_COMPLETED
    now += timedelta(seconds=4)
    snapshot = asyncio.run(adapter.snapshot(TARGET))
    assert judge(req, [snapshot], now=req.deadline) is Verdict.UNKNOWN


@pytest.mark.parametrize("key", ["source_timestamp", "measured_at"])
def test_future_current_limit_requires_a_new_timestamp(key: str) -> None:
    ha = FakeHA()
    now = datetime(2026, 1, 1, tzinfo=UTC)
    attrs = ha.states["sensor.current"].attributes
    attrs[key] = (now + timedelta(seconds=1)).isoformat()
    adapter = MatterAdapter(
        ha,
        TARGET,
        plug="binary_sensor.plug",
        supply="binary_sensor.enabled",
        charging="binary_sensor.charging",
        current_limit="sensor.current",
        clock=lambda: now,
    )
    assert adapter.read().snapshot.limits[0].observed_at is None
    now += timedelta(seconds=2)
    assert adapter.read().snapshot.limits[0].observed_at is None
    attrs[key] = now.isoformat()
    assert adapter.read().snapshot.limits[0].observed_at == now


@pytest.mark.parametrize(
    ("raw", "unit", "watts"),
    [
        ("7360.5", "W", 7361),
        ("7359.812", "W", 7360),
        ("7.3605", "kW", 7361),
        ("6900.0", "W", 6900),
        ("0.0004", "kW", 1),
        ("0.0", "kW", 0),
        ("-5.5", "W", -5),
        # Binary noise from summed phases is not an overdraw.
        (str(2.1 + 2.1 + 2.7), "kW", 6900),
        ("6.900000000000001", "kW", 6900),
        ("6.8999999999999995", "kW", 6900),
        # A real excess counts, however small.
        ("6.900300000000001", "kW", 6901),
        ("nan", "W", None),
        ("inf", "W", None),
        ("1e12", "W", None),
        ("bad", "W", None),
    ],
)
def test_fractional_meter_reading(raw: str, unit: str, watts: int | None) -> None:
    ha = FakeHA()
    adapter = ocpp(ha)
    adapter.read()
    ha.states["sensor.power"] = FakeState(
        raw,
        {
            "unit_of_measurement": unit,
            "source_timestamp": datetime.now(UTC).isoformat(),
        },
    )
    reading = adapter.read()
    assert reading.reported_power_w == watts
    assert reading.snapshot.power_w == watts


@pytest.mark.parametrize("step", ["0.5", "1.0005"])
def test_fractional_setpoint_range_is_not_rounded(step: str) -> None:
    ha = FakeHA()
    ha.states["number.limit"] = FakeState(
        "16000", {"min": 6000, "max": 16000, "step": step, "unit_of_measurement": "mA"}
    )
    assert matter(ha, current="number.limit").read().adjustable_current is None


def test_measurement_times_must_agree_on_the_instant() -> None:
    ha = FakeHA()
    now = datetime(2026, 1, 1, tzinfo=UTC)
    adapter = OcppAdapter(
        ha, TARGET, status="sensor.status", power="sensor.power", clock=lambda: now
    )
    attrs: dict[str, object] = {
        "unit_of_measurement": "kW",
        "source_timestamp": now.isoformat(),
        "measured_at": "2026-01-01T01:00:00+01:00",
    }
    ha.states["sensor.power"] = FakeState("1.2", attrs)
    assert adapter.read().snapshot.power_w == 1200
    attrs["measured_at"] = (now - timedelta(seconds=1)).isoformat()
    reading = adapter.read()
    assert reading.power_source_at is None
    assert reading.snapshot.power_w is None
    assert reading.reported_power_w == 1200


@pytest.mark.parametrize("bad", [None, True, "bad", "2026-01-01T00:00:00"])
def test_invalid_measurement_time_cannot_fall_back_to_ha(bad: object) -> None:
    ha = FakeHA()
    attrs = ha.states["sensor.status"].attributes
    attrs["measured_at"] = bad
    adapter = ocpp(ha)
    for other in (False, True):
        if other:
            attrs["source_timestamp"] = datetime.now(UTC).isoformat()
        reading = adapter.read()
        assert reading.status_source_at is None
        assert reading.status_changed_at is None
        assert reading.status_updated_at is None


@pytest.mark.parametrize(("offset", "expected"), [(-1, None), (0, None), (1, 6700)])
def test_only_power_measured_after_dispatch_is_evidence(
    offset: int, expected: int | None
) -> None:
    ha = FakeHA()
    now = datetime(2026, 1, 1, tzinfo=UTC)
    adapter = OcppAdapter(
        ha, TARGET, status="sensor.status", power="sensor.power", clock=lambda: now
    )
    context = adapter.read().snapshot.context
    sent = now + timedelta(seconds=10)
    request = Request(context, sent, sent + timedelta(seconds=90), watts=6900)
    now = sent + timedelta(seconds=2)
    ha.states["sensor.power"] = FakeState(
        "6.7",
        {
            "unit_of_measurement": "kW",
            "measured_at": (sent + timedelta(seconds=offset)).isoformat(),
        },
        now,
    )
    sample = sample_from_reading(adapter.read())
    assert sample.snapshot.power_w == 6700
    assert assess(request, [sample], now=now).measured_power_w == expected
    assert not ha.services.calls
