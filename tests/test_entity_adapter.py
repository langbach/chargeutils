"""Read-only mapping of independent Home Assistant states."""

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

import pytest

from chargeutils.home_assistant import EntityAdapter
from chargeutils.interfaces import Charger
from chargeutils.model import Action, Command, LimitUnit, Outcome, Reason, Target


@dataclass
class State:
    state: str
    attributes: dict[str, object] = field(default_factory=dict)
    last_changed: datetime = field(default_factory=lambda: datetime.now(UTC))
    last_updated: datetime = field(default_factory=lambda: datetime.now(UTC))
    last_reported: datetime | None = None


OUTLET = Target("garage", "1")
SOURCES = {
    "connected": "binary_sensor.connected",
    "charging": "binary_sensor.charging",
    "enabled": "switch.paused",
    "limit": "number.limit",
    "power": "sensor.power",
    "energy": "sensor.energy",
}


def test_binary_flags_and_independent_meters() -> None:
    states = {
        "binary_sensor.connected": State("on"),
        "binary_sensor.charging": State("off"),
        "switch.paused": State("on"),
        "number.limit": State("6.25", {"unit_of_measurement": "A"}),
        "sensor.power": State("0", {"unit_of_measurement": "kW"}),
        "sensor.energy": State("3750", {"unit_of_measurement": "Wh"}),
    }
    adapter = EntityAdapter(
        states,
        OUTLET,
        SOURCES,
        inverted=True,
        limit_scope="outlet",
    )
    reading = adapter.read()
    snapshot = reading.snapshot
    assert (snapshot.connected, snapshot.charging, snapshot.enabled) == (
        True,
        False,
        False,
    )
    assert snapshot.current_limit_ma == reading.reported_limit_ma == 6250
    assert reading.reported_limit_w is None
    assert reading.reported_power_w == 0
    assert reading.reported_energy_kwh == 3.75
    assert snapshot.power_w is None
    states["switch.paused"].state = "off"
    states["sensor.energy"] = State("37.6419999999998", {"unit_of_measurement": "kWh"})
    states["sensor.power"] = State("1.234", {"unit_of_measurement": "kW"})
    assert adapter.read().snapshot.enabled is True
    assert adapter.read().reported_energy_kwh == pytest.approx(37.642)
    assert adapter.read().reported_power_w == 1234
    states["binary_sensor.connected"].state = "off"
    assert adapter.read().snapshot.context != snapshot.context


def test_status_sets_and_optional_signals() -> None:
    states = {"sensor.status": State("Waiting for car")}
    adapter = EntityAdapter(
        states,
        OUTLET,
        {"connected": "sensor.status", "charging": "sensor.status"},
        connected_states=frozenset({"Waiting for car", "Charging"}),
        charging_states=frozenset({"Charging"}),
    )
    snapshot = adapter.read().snapshot
    assert snapshot.connected is True
    assert snapshot.charging is False
    assert snapshot.enabled is None
    states["sensor.status"].state = "Charging"
    assert adapter.read().snapshot.charging is True
    states["sensor.status"].state = "charging"
    assert adapter.read().snapshot.charging is False
    for state in (
        State("unknown"),
        State("unavailable"),
        State(""),
        State("Charging", {"restored": True}),
        None,
    ):
        if state is None:
            del states["sensor.status"]
        else:
            states["sensor.status"] = state
        snapshot = adapter.read().snapshot
        assert snapshot.connected is None
        assert snapshot.charging is None


@pytest.mark.parametrize("value", [None, "unknown", "unavailable", "restored"])
def test_missing_never_becomes_false_or_zero(value: str | None) -> None:
    states: dict[str, State] = {}
    if value is not None:
        for role, entity in SOURCES.items():
            unit = {"limit": "A", "power": "W", "energy": "kWh"}.get(role)
            attrs: dict[str, object] = {"unit_of_measurement": unit}
            if value == "restored":
                attrs["restored"] = True
                states[entity] = State("1" if unit else "on", attrs)
            else:
                states[entity] = State(value, attrs)
    adapter = EntityAdapter(
        states,
        OUTLET,
        SOURCES,
        inverted=True,
        limit_scope="outlet",
    )
    reading = adapter.read()
    assert reading.snapshot.connected is None
    assert reading.snapshot.charging is None
    assert reading.snapshot.enabled is None
    assert reading.snapshot.current_limit_ma is None
    assert reading.snapshot.limits == ()
    assert reading.reported_power_w is None
    assert reading.reported_energy_kwh is None
    assert reading.reported_limit_w is None
    assert reading.refresh_at is None


@pytest.mark.parametrize(
    ("ahead", "age", "delay"), [(2, 90, 2), (120, 90, 60), (120, 5, 5)]
)
def test_future_report_rechecked_without_state_change(
    ahead: int, age: int, delay: int
) -> None:
    now = datetime.now(UTC)
    stamp = now + timedelta(seconds=ahead)
    entity = SOURCES["charging"]
    adapter = EntityAdapter(
        {entity: State("on", last_reported=stamp)},
        OUTLET,
        {"charging": entity},
        max_age={"charging": age},
        clock=lambda: now,
    )
    reading = adapter.read()
    assert reading.snapshot.charging is None
    assert reading.refresh_at == now + timedelta(seconds=delay)
    now = stamp
    assert adapter.read().snapshot.charging is True


@pytest.mark.parametrize(
    ("phases", "voltage", "expected"),
    [(1, None, None), (None, 240, None), (3, 240, 4500), (1, 220, 1375)],
)
def test_site_limit_never_fills_outlet_fields(
    phases: int | None, voltage: int | None, expected: int | None
) -> None:
    states = {"number.limit": State("6.25")}
    adapter = EntityAdapter(
        states,
        OUTLET,
        SOURCES,
        limit_unit="A",
        limit_scope="site",
        phases=phases,
        voltage=voltage,
    )
    reading = adapter.read()
    assert reading.snapshot.current_limit_ma is None
    assert reading.confirmed_power_limit_w is None
    assert reading.reported_limit_ma == 6250
    assert reading.reported_limit_w == expected
    (limit,) = reading.snapshot.limits
    assert limit.target == Target("garage", None)
    assert limit.value == 6250 and limit.unit is LimitUnit.MILLIAMPERE
    assert limit.observed_at is None
    assert limit.source == "number.limit"


def test_unit_changes_and_invalid_readings() -> None:
    states = {
        "sensor.limit": State("0", {"unit_of_measurement": "W"}),
        "sensor.power": State("7", {"unit_of_measurement": "A"}),
        "sensor.energy": State("8", {"unit_of_measurement": "W"}),
    }
    adapter = EntityAdapter(
        states,
        OUTLET,
        {**SOURCES, "limit": "sensor.limit"},
        limit_unit="A",
        limit_scope="outlet",
    )
    reading = adapter.read()
    assert reading.reported_limit_w == 0
    assert reading.reported_limit_ma is None
    assert reading.snapshot.limits[0].unit is LimitUnit.WATT
    assert reading.snapshot.limits[0].target == OUTLET
    assert reading.reported_power_w is None
    assert reading.reported_energy_kwh is None
    for value, unit in [("-1", "A"), ("1.1", "W"), ("1", "kW"), ("NaN", "A")]:
        states["sensor.limit"] = State(value, {"unit_of_measurement": unit})
        assert not adapter.read().snapshot.limits
    states["sensor.limit"] = State("6")
    assert adapter.read().reported_limit_ma == 6000
    for invalid in ("bad", "Infinity"):
        states["sensor.energy"] = State(invalid, {"unit_of_measurement": "kWh"})
        assert adapter.read().reported_energy_kwh is None
    states["number.limit"] = State("7")
    no_unit = EntityAdapter(states, OUTLET, SOURCES, limit_scope="outlet")
    assert not no_unit.read().snapshot.limits


def test_read_only_charger_contract() -> None:
    states = {"binary_sensor.connected": State("on")}
    with pytest.raises(ValueError, match="scope"):
        EntityAdapter(states, OUTLET, SOURCES)
    with pytest.raises(ValueError, match="outlet"):
        EntityAdapter(states, Target("garage", None), SOURCES)
    sources = {"connected": "binary_sensor.connected"}
    adapter: Charger = EntityAdapter(states, OUTLET, sources)
    with pytest.raises(ValueError, match="Unknown outlet"):
        asyncio.run(adapter.snapshot(Target("garage", "2")))
    snapshot = asyncio.run(adapter.snapshot(OUTLET))
    assert snapshot.connected and snapshot.charging is None
    assert not snapshot.capabilities.actions
    expiry = snapshot.observed_at + timedelta(minutes=1)
    for action in Action:
        command = Command(
            snapshot.context, 1, action, expiry, 500 if action is Action.LIMIT else None
        )
        result = asyncio.run(adapter.apply(command))
        assert result.outcome is Outcome.NOT_SENT
        assert result.reason is Reason.UNSUPPORTED


def test_reject_ambiguous_mappings() -> None:
    with pytest.raises(ValueError, match="invalid_states"):
        EntityAdapter({}, OUTLET, {"connected": "sensor.status"})
    with pytest.raises(ValueError, match="invalid_states"):
        EntityAdapter(
            {},
            OUTLET,
            {"connected": "sensor.status"},
            connected_states=frozenset({"unknown"}),
        )
    with pytest.raises(ValueError, match="duplicate"):
        EntityAdapter(
            {},
            OUTLET,
            {**SOURCES, "limit": "sensor.power"},
            limit_scope="outlet",
        )
    with pytest.raises(ValueError, match="duplicate"):
        EntityAdapter(
            {},
            OUTLET,
            {"connected": "binary_sensor.plug", "charging": "binary_sensor.plug"},
        )
