"""An OCPP 2.x charger reports Preparing when the car pauses in a transaction."""

import asyncio

import pytest
from test_home_assistant import FakeHA, FakeState, ocpp

from chargeutils.home_assistant import Handoff, OcppAdapter

NUMBER = "number.session"
SWITCH = "switch.control"


def step(ha: FakeHA, status: str, tx: str | None = "42", generation: int = 1) -> None:
    """Publish one status with the attributes lbbrhzn/ocpp exposes for it."""
    active = status in ("Charging", "SuspendedEV", "SuspendedEVSE")
    ha.states["sensor.status"] = FakeState(status)
    ha.states[SWITCH] = FakeState(
        "on" if active else "off",
        {
            "devid": "garage",
            "conn_id": 1,
            "charger_generation": generation,
            "transaction_id": tx,
        },
    )
    ha.states[NUMBER] = (
        FakeState(
            "unknown",
            {
                "min": 0,
                "max": 32.0,
                "step": 1,
                "unit_of_measurement": "A",
                "profile_purpose": "TxProfile",
                "transaction_id": tx,
                "charger_generation": generation,
                "profile_id": 1001,
                "confirmed_current": None,
            },
        )
        if active and tx
        else FakeState("unavailable")
    )


def send(adapter: OcppAdapter) -> Handoff:
    context = adapter.read().snapshot.context
    return asyncio.run(adapter.request_current(context, 10000))


@pytest.mark.parametrize("queued", [False, True])
def test_pause_keeps_the_open_transaction(queued: bool) -> None:
    ha = FakeHA()
    adapter = ocpp(ha)
    step(ha, "Charging")
    before = adapter.read()
    step(ha, "Preparing")
    if queued:
        adapter.observe_status("Preparing", "Charging")
    paused = adapter.read()
    assert not paused.transaction_conflict
    assert paused.adjustable_current is None
    assert send(adapter) is Handoff.NOT_SENT
    # Work and evidence from before the pause must not carry over.
    assert paused.connection_epoch != before.connection_epoch
    assert paused.snapshot.context != before.snapshot.context
    step(ha, "Charging")
    assert not adapter.read().transaction_conflict
    assert send(adapter) is Handoff.HA_COMPLETED


@pytest.mark.parametrize(
    "path",
    [
        # The transaction ends, moves on or restarts while the car waits.
        [("Preparing", None, 1), ("Charging", "42", 1)],
        [("Preparing", "42", 1), ("Preparing", None, 1), ("Charging", "42", 1)],
        [("Preparing", "43", 1), ("Charging", "42", 1)],
        [("Preparing", "42", 1), ("Preparing", "43", 1), ("Charging", "42", 1)],
        [("Preparing", "42", 1), ("Preparing", "42", 2), ("Charging", "42", 2)],
        # A fault can hide that the car was replaced.
        [("Faulted", "42", 1), ("Preparing", "42", 1), ("Charging", "42", 1)],
        [("Preparing", "42", 1), ("unavailable", "42", 1), ("Charging", "42", 1)],
        # A reported disconnect always ends it.
        [("Available", "42", 1), ("Charging", "42", 1)],
        [("Finishing", "42", 1), ("Preparing", "42", 1), ("Charging", "42", 1)],
        [("Preparing", "42", 1), ("Available", "42", 1), ("Charging", "42", 1)],
    ],
)
def test_ended_transaction_stays_retired(
    path: list[tuple[str, str | None, int]],
) -> None:
    ha = FakeHA()
    adapter = ocpp(ha)
    step(ha, "Charging")
    adapter.read()
    for status, tx, generation in path:
        step(ha, status, tx, generation)
        adapter.read()
    assert adapter.read().transaction_conflict
    assert send(adapter) is Handoff.NOT_SENT
    assert not ha.services.calls


@pytest.mark.parametrize("switch", ["unavailable", "restored", "no attributes"])
def test_pause_without_live_switch_evidence_retires(switch: str) -> None:
    """A number alone cannot prove it, nor can the switch of release 0.15.0."""
    ha = FakeHA()
    adapter = ocpp(ha)
    step(ha, "Charging")
    adapter.read()
    number = ha.states[NUMBER]
    step(ha, "Preparing")
    ha.states[NUMBER] = number
    control = ha.states[SWITCH]
    if switch == "unavailable":
        control.state = "unavailable"
    elif switch == "restored":
        control.attributes["restored"] = True
    else:
        control.attributes.clear()
    adapter.read()
    step(ha, "Charging")
    assert adapter.read().transaction_conflict
    assert send(adapter) is Handoff.NOT_SENT


def test_fault_seen_only_in_the_queue_retires() -> None:
    ha = FakeHA()
    adapter = ocpp(ha)
    step(ha, "Charging")
    adapter.read()
    step(ha, "Preparing")
    adapter.observe_status("Faulted", "Charging")
    adapter.read()
    adapter.observe_status("Preparing", "Faulted")
    step(ha, "Charging")
    assert adapter.read().transaction_conflict


def test_new_transaction_after_a_pause_is_usable() -> None:
    ha = FakeHA()
    adapter = ocpp(ha)
    closed: list[str] = []
    adapter._on_closed = closed.append
    # The integration retires every ID it has seen, including the new one.
    adapter._on_disconnect = lambda: frozenset({"42", "43"})
    for status, tx in (
        ("Charging", "42"),
        ("Preparing", "42"),
        ("Preparing", "43"),
        ("Charging", "43"),
    ):
        step(ha, status, tx)
        adapter.read()
    assert closed == ["42"]
    assert send(adapter) is Handoff.HA_COMPLETED
