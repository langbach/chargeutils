"""One outlet observation across HA bindings. Keep the import flag independent."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from test_entity_adapter import State
from test_home_assistant import TARGET, FakeHA, FakeState

from chargeutils import directional
from chargeutils.home_assistant import EntityAdapter, MatterAdapter, OcppAdapter
from chargeutils.model import Capabilities, ChargingActivity, Context, Snapshot, Target
from chargeutils.sources import mapping_errors

NOW = datetime(2026, 12, 31, 12, tzinfo=UTC)
EARLY = NOW - timedelta(seconds=120)
TICK = timedelta(microseconds=1)
IDLE = ChargingActivity.IDLE
IN = ChargingActivity.CHARGING
OUT = ChargingActivity.DISCHARGING


def test_read_contract() -> None:
    assert directional.ChargingActivity is ChargingActivity
    plain = Snapshot(Context(TARGET, "1"), Capabilities(), NOW)
    assert plain.charging_activity is None
    assert plain.capabilities.reportable_activity == frozenset()
    with pytest.raises(ValueError):
        replace(plain, charging_activity="idle")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        replace(plain, charging_activity=IDLE, context=Context(Target("s", None), "1"))
    with pytest.raises(ValueError):
        Capabilities(reportable_activity=frozenset({"idle"}))  # type: ignore[arg-type]


def measurement(at: datetime = NOW, unit: str = "W") -> dict[str, object]:
    return {"unit_of_measurement": unit, "measured_at": at.isoformat()}


def connector(ha: FakeHA, status: str = "Occupied") -> OcppAdapter:
    ha.states["sensor.status"] = FakeState(status, {}, EARLY)
    return OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        power="sensor.power",
        export_power="sensor.export",
        clock=lambda: NOW,
    )


@pytest.mark.parametrize(
    "status,import_w,export_w,result",
    [
        ("Charging", "1", None, IN),
        ("Charging", "0", "0", None),
        ("Charging", None, "1", None),
        ("SuspendedEV", "100", None, None),
        ("SuspendedEVSE", "0", "2", OUT),
        ("SuspendedEVSE", "0", "0", IDLE),
        ("Occupied", "0", "0", IDLE),
        ("Occupied", "0", None, None),
        ("Occupied", None, "0", None),
        ("Occupied", "1", "1", None),
        ("Occupied", "0.0000001", None, IN),
        ("Occupied", None, "0.0000001", OUT),
        ("Occupied", "-2", "0", None),
        ("Available", "1", None, None),
        ("Available", None, "1", None),
        ("Available", None, None, IDLE),
        ("Preparing", "0", "0", None),
        ("Preparing", None, "1", None),
        ("Finishing", None, "2", None),
        ("Faulted", "0", "0", None),
        ("unavailable", "1", None, None),
    ],
)
def test_connector_evidence(
    status: str,
    import_w: str | None,
    export_w: str | None,
    result: ChargingActivity | None,
) -> None:
    ha = FakeHA()
    adapter = connector(ha, status)
    for name, value in (("power", import_w), ("export", export_w)):
        if value is not None:
            ha.states[f"sensor.{name}"] = FakeState(value, measurement(), NOW)
    reading = adapter.read()
    assert reading.snapshot.charging_activity is result
    assert reading.snapshot.capabilities.reportable_activity == frozenset(
        ChargingActivity
    )
    assert not reading.snapshot.capabilities.actions
    if import_w == "-2":
        assert "power" not in {s.role for s in reading.activity_sources}
    if import_w == "0.0000001":
        assert reading.reported_power_w == 0


@pytest.mark.parametrize(
    "value,attributes",
    [
        ("2", {}),
        ("2", {"unit_of_measurement": "W"}),
        ("2", measurement(unit="kWh")),
        ("2", measurement(unit="A")),
        ("nan", measurement()),
        ("inf", measurement()),
        ("bad", measurement()),
        ("unavailable", measurement()),
        ("unknown", measurement()),
        ("-1", measurement()),
        ("1", dict(measurement(), restored=True)),
        ("1", dict(measurement(), source_timestamp="broken")),
        ("1", dict(measurement(), source_timestamp=(NOW - TICK).isoformat())),
        ("1", measurement(NOW.replace(tzinfo=None))),
        ("1", measurement(NOW + TICK)),
        ("1", measurement(NOW - timedelta(seconds=60))),
    ],
)
def test_invalid_samples(value: str, attributes: dict[str, object]) -> None:
    ha = FakeHA()
    adapter = connector(ha)
    ha.states["sensor.export"] = FakeState(value, attributes, NOW)
    assert adapter.read().snapshot.charging_activity is None


def test_split_meter_expiry_and_provenance() -> None:
    ha = FakeHA()
    adapter = connector(ha)
    first = NOW - timedelta(seconds=60) + TICK
    ha.states["sensor.power"] = FakeState("0", measurement(first), NOW)
    ha.states["sensor.export"] = FakeState("0", measurement(), NOW)
    reading = adapter.read()
    assert reading.refresh_at == NOW + TICK
    assert reading.snapshot.charging_activity is None
    assert {s.entity_id: s.observed_at for s in reading.activity_sources} == {
        "sensor.status": None,
        "sensor.power": first,
        "sensor.export": NOW,
    }
    ha.states["sensor.power"].attributes.update(
        measurement(), source_timestamp=NOW.isoformat()
    )
    assert adapter.read().snapshot.charging_activity is IDLE
    ha.states["sensor.status"].attributes.update(measurement(first))
    assert adapter.read().refresh_at == NOW + TICK
    ha.states["sensor.status"].attributes.update(measurement(first - TICK))
    assert adapter.read().snapshot.charging_activity is None


def test_replug_and_delayed_meter_cannot_cross_the_status_transition() -> None:
    ha = FakeHA()
    adapter = connector(ha)
    ha.states["sensor.export"] = FakeState("3", measurement(NOW - TICK), NOW)
    assert adapter.read().snapshot.charging_activity is OUT
    ha.states["sensor.status"] = FakeState("Available", {}, NOW)
    assert adapter.read().snapshot.charging_activity is IDLE
    ha.states["sensor.status"] = FakeState("Occupied", {}, NOW)
    assert adapter.read().snapshot.charging_activity is None
    ha.states["sensor.export"].attributes.update(measurement())
    assert adapter.read().snapshot.charging_activity is OUT


def test_transaction_identity_and_generation() -> None:
    ha = FakeHA()
    now = NOW
    ha.states["sensor.status"] = FakeState("Occupied", {}, EARLY)
    ha.states["sensor.power"] = FakeState("2", measurement(), NOW)
    adapter = OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        session_current="number.session",
        charge_control="switch.control",
        power="sensor.power",
        clock=lambda: now,
    )
    assert adapter.read().snapshot.charging_activity is IN
    ha.states["sensor.power"].attributes["transaction_id"] = "old"
    assert adapter.read().snapshot.charging_activity is None
    ha.states["sensor.power"].attributes = measurement()
    ha.states["sensor.status"].attributes["charger_generation"] = 2
    assert adapter.read().snapshot.charging_activity is None
    ha.states["sensor.status"].attributes.clear()
    ha.states["switch.control"].attributes.update(
        transaction_id=7, charger_generation=3
    )
    conflict = adapter.read()
    assert conflict.transaction_conflict
    assert conflict.snapshot.charging_activity is None
    now += timedelta(seconds=1)
    ha.states["switch.control"].attributes.clear()
    ha.states["number.session"].attributes["charger_generation"] = 4
    assert adapter.read().snapshot.charging_activity is None
    ha.states["sensor.status"].last_changed = now
    ha.states["sensor.power"].attributes = measurement(now)
    assert adapter.read().snapshot.charging_activity is IN
    ha.states["number.session"].attributes["charger_generation"] = 3
    assert adapter.read().snapshot.charging_activity is None


def session_connector(ha: FakeHA, status: str = "Occupied") -> OcppAdapter:
    ha.states["number.session"].last_changed = EARLY
    ha.states["sensor.status"] = FakeState(status, {}, EARLY)
    return OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        session_current="number.session",
        power="sensor.power",
        clock=lambda: NOW,
    )


@pytest.mark.parametrize("cleared", [False, True])
def test_dated_unplug_survives_delivery_delay(cleared: bool) -> None:
    ha = FakeHA()
    adapter = session_connector(ha, "Charging")
    assert adapter.read().snapshot.context.session_id == "42"
    ha.states["number.session"] = (
        FakeState("unknown", {"transaction_id": None}, NOW)
        if cleared
        else FakeState("unavailable", {}, NOW)
    )
    unplugged = NOW - timedelta(milliseconds=1)
    ha.states["sensor.status"] = FakeState(
        "Available", {"source_timestamp": unplugged.isoformat()}, NOW
    )
    reading = adapter.read()
    assert reading.snapshot.charging_activity is IDLE
    assert reading.activity_sources[0].observed_at == unplugged


@pytest.mark.parametrize("session", [43, None])
def test_dated_status_must_follow_the_identity_source_time(session: int | None) -> None:
    ha = FakeHA()
    adapter = session_connector(ha)
    changed = NOW - timedelta(seconds=1)
    ha.states["sensor.power"] = FakeState("2", measurement(), NOW)
    assert adapter.read().snapshot.charging_activity is IN
    ha.states["number.session"].attributes.update(
        transaction_id=session,
        charger_generation=4,
        source_timestamp=changed.isoformat(),
    )
    status = ha.states["sensor.status"]
    status.attributes["measured_at"] = (changed - TICK).isoformat()
    assert adapter.read().snapshot.charging_activity is None
    status.attributes["measured_at"] = changed.isoformat()
    reading = adapter.read()
    assert reading.snapshot.charging_activity is IN
    assert reading.transaction_at == (changed if session is not None else None)
    status.attributes["measured_at"] = (changed - TICK).isoformat()
    assert adapter.read().snapshot.charging_activity is None


def test_unchanged_identity_timestamp_cannot_carry_status_between_sessions() -> None:
    ha = FakeHA()
    adapter = session_connector(ha)
    status = ha.states["sensor.status"]
    status.attributes["measured_at"] = (NOW - TICK).isoformat()
    ha.states["sensor.power"] = FakeState("2", measurement(), NOW)
    assert adapter.read().snapshot.charging_activity is IN
    ha.states["number.session"].attributes["transaction_id"] = 43
    assert adapter.read().snapshot.charging_activity is None
    status.attributes["measured_at"] = NOW.isoformat()
    assert adapter.read().snapshot.charging_activity is IN


def matter(ha: FakeHA) -> MatterAdapter:
    return MatterAdapter(
        ha,
        TARGET,
        plug="binary_sensor.plug",
        charging="binary_sensor.charging",
        discharging="binary_sensor.discharging",
        supply="binary_sensor.enabled",
        power="sensor.power",
        clock=lambda: NOW,
    )


@pytest.mark.parametrize(
    "plug,charge,discharge,expected",
    [
        ("off", "off", "off", None),  # Fault and SessionEnding alias this.
        ("off", "on", "off", None),
        ("unknown", "off", "on", None),
        ("on", "off", "off", None),
        ("on", "off", "unknown", None),
        ("on", "on", "off", IN),
        ("on", "on", "unavailable", IN),
        ("on", "on", "on", None),
        ("on", "off", "on", OUT),
        ("on", "unknown", "on", OUT),
    ],
)
def test_matter_projection(
    plug: str, charge: str, discharge: str, expected: ChargingActivity | None
) -> None:
    ha = FakeHA()
    ha.states["binary_sensor.plug"] = FakeState(plug, {}, EARLY)
    ha.states["binary_sensor.charging"] = FakeState(charge, {}, NOW)
    ha.states["binary_sensor.discharging"] = FakeState(discharge, {}, NOW)
    ha.states["sensor.power"] = FakeState("5", measurement(), NOW)
    adapter = matter(ha)
    for supply in ("off", "on"):
        ha.states["binary_sensor.enabled"].state = supply
        reading = adapter.read()
        assert reading.snapshot.charging_activity is expected
        assert reading.snapshot.capabilities.reportable_activity == {IN, OUT}
        assert reading.reported_power_w == 5
        assert not reading.snapshot.capabilities.actions


def test_matter_flag_expiry_and_replug() -> None:
    ha = FakeHA()
    adapter = matter(ha)
    ha.states["binary_sensor.plug"] = FakeState("on", {}, EARLY)
    ha.states["binary_sensor.charging"] = FakeState("on", {}, NOW - TICK)
    discharge = FakeState("on", measurement(NOW - timedelta(seconds=59)), NOW)
    ha.states["binary_sensor.discharging"] = discharge
    reading = adapter.read()
    assert reading.snapshot.charging_activity is None
    assert reading.refresh_at == NOW + timedelta(seconds=1)
    discharge.attributes = measurement(NOW - timedelta(seconds=60))
    assert adapter.read().snapshot.charging_activity is IN
    ha.states["binary_sensor.plug"] = FakeState("on", {}, NOW)
    assert adapter.read().snapshot.charging_activity is None


@pytest.mark.parametrize(
    "raw,result",
    [
        ("Import", IN),
        ("Export", OUT),
        ("Paused", IDLE),
        ("Gone", IDLE),
        ("Waiting", None),
        ("export", None),
        ("New", None),
        ("unavailable", None),
    ],
)
def test_exact_mapping(raw: str, result: ChargingActivity | None) -> None:
    states = {"sensor.mode": State(raw, {}, EARLY, NOW)}
    adapter = EntityAdapter(
        states,
        TARGET,
        {"connected": "sensor.mode", "charging": "sensor.mode"},
        connected_states=frozenset({"Import", "Export", "Paused", "Waiting"}),
        disconnected_states=frozenset({"Gone"}),
        charging_states=frozenset({"Import"}),
        idle_states=frozenset({"Paused"}),
        discharging_states=frozenset({"Export"}),
        clock=lambda: NOW,
    )
    snapshot = adapter.read().snapshot
    assert snapshot.charging_activity is result
    assert snapshot.capabilities.reportable_activity == frozenset(ChargingActivity)
    assert snapshot.charging is (None if raw == "unavailable" else raw == "Import")


@pytest.mark.parametrize(
    "kind,watts,flag,result",
    [
        (None, "2", None, None),
        ("import", "0", "off", None),
        ("import", "1", "off", None),
        ("import", "0", "on", None),
        ("import", "-2", None, None),
        ("import", "2", None, IN),
        ("signed", "-0.0000001", "off", OUT),
        ("signed", "-1", "on", None),
        ("signed", "0", "off", IDLE),
        ("signed", "0", "on", None),
        ("signed", "1", "on", IN),
    ],
)
def test_mapped_meter(
    kind: str | None, watts: str, flag: str | None, result: ChargingActivity | None
) -> None:
    states = {
        "binary_sensor.plug": State("on", {}, EARLY, NOW),
        "sensor.power": State(watts, measurement(unit="kW"), NOW, NOW),
    }
    if flag:
        states["binary_sensor.charge"] = State(flag, {}, NOW, NOW)
    adapter = EntityAdapter(
        states,
        TARGET,
        {
            "connected": "binary_sensor.plug",
            "charging": "binary_sensor.charge",
            "power": "sensor.power",
        },
        power_kind=kind,
        clock=lambda: NOW,
    )
    reading = adapter.read()
    assert reading.snapshot.charging_activity is result
    assert reading.snapshot.power_w is None
    assert reading.reported_power_w is not None
    if flag is None:
        assert reading.snapshot.charging is None


def test_role_and_physical_sample_must_both_be_fresh() -> None:
    now = NOW
    plug = State("on", {}, EARLY, EARLY, NOW)
    first = NOW - timedelta(seconds=10)
    export = State("1", measurement(first), EARLY, NOW)
    states = {"binary_sensor.plug": plug, "sensor.out": export}
    adapter = EntityAdapter(
        states,
        TARGET,
        {"connected": "binary_sensor.plug", "export_power": "sensor.out"},
        max_age={"export_power": 10},
        clock=lambda: now,
    )
    reading = adapter.read()
    assert reading.snapshot.charging_activity is OUT
    assert reading.refresh_at == NOW + TICK
    now += TICK
    assert adapter.read().snapshot.charging_activity is None
    export.attributes = measurement(now)
    export.last_reported = first
    assert adapter.read().snapshot.charging_activity is None
    export.last_reported = now
    assert adapter.read().snapshot.charging_activity is OUT
    export.attributes.clear()
    assert adapter.read().snapshot.charging_activity is None
    export.attributes = measurement(now)
    plug.last_changed = now + TICK
    now += TICK
    plug.last_reported = now
    assert adapter.read().snapshot.charging_activity is None


def test_mapped_recheck_and_partial_expiry() -> None:
    now = NOW
    plug = State("on", {}, EARLY, EARLY, NOW)
    charge = State("off", {}, EARLY, NOW)
    power = State("2", measurement(), NOW, NOW)
    adapter = EntityAdapter(
        {"binary_sensor.p": plug, "binary_sensor.c": charge, "sensor.w": power},
        TARGET,
        {
            "connected": "binary_sensor.p",
            "charging": "binary_sensor.c",
            "power": "sensor.w",
        },
        max_age={"charging": 10, "power": 90},
        power_kind="import",
        clock=lambda: now,
    )
    reading = adapter.read()
    assert reading.snapshot.charging_activity is None
    now += timedelta(seconds=10)
    assert reading.refresh_at == now + TICK
    charge.last_reported = now
    now += TICK
    assert adapter.read().snapshot.charging_activity is None
    now += timedelta(seconds=11)
    assert adapter.read().snapshot.charging_activity is IN
    charge.last_reported = now
    assert adapter.read().snapshot.charging_activity is None
    now = NOW + timedelta(seconds=900)
    assert adapter.read().snapshot.connected
    now += TICK
    assert adapter.read().snapshot.connected is None


def test_stale_generation_cannot_reuse_a_sample() -> None:
    ha = FakeHA()
    now = NOW
    ha.states["number.session"].last_changed = EARLY
    ha.states["sensor.status"] = FakeState("Occupied", {}, EARLY)
    ha.states["sensor.power"] = FakeState("2", measurement(), NOW)
    adapter = OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        session_current="number.session",
        power="sensor.power",
        clock=lambda: now,
    )
    assert adapter.read().snapshot.charging_activity is IN
    now += timedelta(seconds=1)
    ha.states["number.session"].attributes["charger_generation"] = 4
    assert adapter.read().snapshot.charging_activity is None
    ha.states["sensor.power"].attributes = measurement(now)
    assert adapter.read().snapshot.charging_activity is IN
    del ha.states["number.session"].attributes["charger_generation"]
    assert adapter.read().snapshot.charging_activity is None


def test_meter_conflict_expires_without_a_new_status() -> None:
    ha = FakeHA()
    now = NOW
    ha.states["sensor.status"] = FakeState("Available", {}, EARLY)
    ha.states["sensor.power"] = FakeState(
        "0", dict(measurement(), transaction_id="old"), NOW
    )
    adapter = OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        power="sensor.power",
        clock=lambda: now,
    )
    reading = adapter.read()
    assert reading.snapshot.charging_activity is None
    now += timedelta(seconds=60)
    assert reading.refresh_at == now
    assert adapter.read().snapshot.charging_activity is IDLE


def test_mapped_idle_and_independent_meter() -> None:
    mode = State("Rest", {}, EARLY, NOW)
    states = {"sensor.mode": mode}
    adapter = EntityAdapter(
        states,
        TARGET,
        {
            "connected": "sensor.mode",
            "charging": "sensor.mode",
            "export_power": "sensor.out",
        },
        connected_states=frozenset({"Rest", "Waiting"}),
        idle_states=frozenset({"Rest"}),
        clock=lambda: NOW,
    )
    snapshot = adapter.read().snapshot
    assert snapshot.charging_activity is IDLE
    assert snapshot.charging is None
    assert snapshot.capabilities.reportable_activity == {IDLE, OUT}
    states["sensor.out"] = State("2", measurement(), NOW, NOW)
    assert adapter.read().snapshot.charging_activity is None
    mode.state = "Waiting"
    assert adapter.read().snapshot.charging_activity is OUT
    mode.state = "New"
    assert adapter.read().snapshot.charging_activity is None


def test_activity_mapping_errors_name_the_supplied_fields() -> None:
    sources = {"charging": "binary_sensor.charging"}
    assert mapping_errors(sources, (), (), None, idle_states={"Idle"}) == {
        "idle_states": "invalid_states"
    }
    assert mapping_errors(sources, (), (), None, discharging_states={"Out"}) == {
        "discharging_states": "invalid_states"
    }
    with pytest.raises(ValueError, match="disconnected_states"):
        EntityAdapter({}, TARGET, {}, disconnected_states=frozenset({"Gone"}))


def test_meter_bindings_must_be_distinct() -> None:
    with pytest.raises(ValueError):
        OcppAdapter(
            FakeHA(),
            TARGET,
            status="sensor.mode",
            power="sensor.power",
            export_power="sensor.power",
        )
    with pytest.raises(ValueError):
        MatterAdapter(
            FakeHA(),
            TARGET,
            plug="binary_sensor.plug",
            supply="binary_sensor.enabled",
            charging="binary_sensor.charge",
            discharging="binary_sensor.charge",
        )
    with pytest.raises(ValueError):
        EntityAdapter({}, TARGET, {}, power_kind="net")
