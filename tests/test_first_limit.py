"""The first limit of a session, with the attributes lbbrhzn/ocpp exposes."""

import asyncio

import pytest
from test_home_assistant import TARGET, FakeHA, FakeState, hand_over, matter

from chargeutils.home_assistant import Handoff, OcppAdapter

NUMBER = "number.session"


def first_limit(purpose: str | None = "TxProfile") -> tuple[FakeHA, OcppAdapter]:
    """An available Session Current Limit before the charger accepted a value.

    Release 0.15.0 leaves out profile_purpose. Later versions declare it.
    """
    ha = FakeHA()
    attrs: dict[str, object] = {
        "min": 0,
        "max": 32.0,
        "step": 1,
        "mode": "auto",
        "transaction_id": "42",
        "charger_generation": 1,
        "profile_id": 1001,
        "confirmed_current": None,
        "unit_of_measurement": "A",
        "icon": "mdi:ev-station",
        "friendly_name": "garage Session Current Limit",
    }
    if purpose is not None:
        attrs["profile_purpose"] = purpose
    ha.states[NUMBER] = FakeState("unknown", attrs)
    adapter = OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        session_current=NUMBER,
        charge_control="switch.control",
        allow_manual=True,
        manual_guard=hand_over(ha),
        profile_type="A",
    )
    return ha, adapter


def request(adapter: OcppAdapter, ma: int = 10000) -> Handoff:
    context = adapter.read().snapshot.context
    return asyncio.run(adapter.request_current(context, ma))


@pytest.mark.parametrize("purpose", [None, "TxProfile"])
def test_first_current_limit_is_sent(purpose: str | None) -> None:
    ha, adapter = first_limit(purpose)
    reading = adapter.read()
    # Nothing has been accepted yet, so no limit may be reported.
    assert reading.snapshot.current_limit_ma is None
    assert reading.snapshot.current_limit_kind is None
    assert request(adapter) is Handoff.HA_COMPLETED
    assert ha.services.calls == [
        ("number", "set_value", {"entity_id": NUMBER, "value": 10})
    ]


@pytest.mark.parametrize("state", ["unavailable", "", None])
def test_missing_number_still_refuses(state: str | None) -> None:
    ha, adapter = first_limit()
    if state is None:
        del ha.states[NUMBER]
    else:
        ha.states[NUMBER].state = state
    assert adapter.read().adjustable_current is None
    assert request(adapter) is Handoff.NOT_SENT
    assert not ha.services.calls


@pytest.mark.parametrize(
    "change",
    [
        {"restored": True},
        {"transaction_id": None},
        {"transaction_id": True},
        {"charger_generation": None},
        {"charger_generation": -1},
        {"min": None},
        {"max": None},
        {"step": 0},
        {"unit_of_measurement": None},
        {"profile_purpose": "TxDefaultProfile"},
        {"profile_purpose": "ChargePointMaxProfile"},
        {"charging_rate_unit": "W"},
    ],
)
def test_unknown_number_needs_valid_metadata(change: dict[str, object]) -> None:
    ha, adapter = first_limit()
    ha.states[NUMBER].attributes.update(change)
    assert adapter.read().adjustable_current is None
    assert request(adapter) is Handoff.NOT_SENT
    assert not ha.services.calls


def test_connector_default_profile_is_not_a_session_limit() -> None:
    """The default-profile slider has no transaction and is also unknown at first."""
    ha, adapter = first_limit("TxDefaultProfile")
    attrs = ha.states[NUMBER].attributes
    del attrs["transaction_id"], attrs["charger_generation"]
    assert request(adapter) is Handoff.NOT_SENT
    assert not ha.services.calls


@pytest.mark.parametrize(
    ("state", "purpose", "expected"),
    [
        ("unknown", "TxProfile", Handoff.HA_COMPLETED),
        ("unknown", None, Handoff.NOT_SENT),
        ("unknown", "TxDefaultProfile", Handoff.NOT_SENT),
        ("unavailable", "TxProfile", Handoff.NOT_SENT),
    ],
)
def test_first_watt_limit(state: str, purpose: str | None, expected: Handoff) -> None:
    ha, _ = first_limit()
    attrs: dict[str, object] = {
        "min": 4140,
        "max": 11040,
        "step": 1,
        "unit_of_measurement": "W",
        "transaction_id": "42",
        "charger_generation": 1,
        "confirmed_power": None,
    }
    if purpose is not None:
        attrs["charging_profile_purpose"] = purpose
    ha.states["number.watts"] = FakeState(state, attrs)
    adapter = OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        session_power="number.watts",
        allow_manual=True,
        manual_guard=hand_over(ha),
        phases=3,
        profile_type="W",
    )
    reading = adapter.read()
    assert reading.confirmed_power_limit_w is None
    assert (
        asyncio.run(adapter.request_power(reading.snapshot.context, 7000)) is expected
    )
    assert len(ha.services.calls) == (expected is Handoff.HA_COMPLETED)


def test_unknown_matter_limit_still_refuses() -> None:
    """A Matter maximum has no session, so unknown means a missing reading."""
    ha = FakeHA()
    ha.states["number.limit"] = FakeState(
        "unknown", {"min": 6, "max": 16, "step": 1, "unit_of_measurement": "A"}
    )
    assert matter(ha, current="number.limit").read().adjustable_current is None
