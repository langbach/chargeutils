"""What an OCPP charger shows when it is plugged in but not charging."""

from datetime import UTC, datetime, timedelta

import pytest
from test_home_assistant import FakeHA, FakeState

from chargeutils.home_assistant import OcppAdapter
from chargeutils.model import Target

T0 = datetime(2026, 12, 26, 5, 50, tzinfo=UTC)
STOP = T0 + timedelta(minutes=65)


def reading(status: str, power: FakeState):  # type: ignore[no-untyped-def]
    ha = FakeHA()
    ha.states["sensor.status"] = FakeState(status, last_changed=STOP)
    ha.states["sensor.meter"] = power
    adapter = OcppAdapter(
        ha,
        Target("garage", "1"),
        status="sensor.status",
        power="sensor.meter",
        clock=lambda: STOP + timedelta(minutes=5),
    )
    return adapter.read()


def meter(value: str, at: datetime, **attributes: object) -> FakeState:
    return FakeState(value, {"unit_of_measurement": "kW", **attributes}, at)


@pytest.mark.parametrize(
    ("status", "connected", "charging"),
    [
        ("Available", False, False),
        ("Preparing", None, False),
        ("Finishing", None, False),
        ("Charging", True, True),
        ("SuspendedEV", True, False),
        ("SuspendedEVSE", True, False),
        ("Occupied", True, None),
        ("Reserved", None, None),
        ("Faulted", None, None),
        ("Unavailable", None, None),
    ],
)
def test_status(status: str, connected: bool | None, charging: bool | None) -> None:
    snapshot = reading(status, meter("0", T0)).snapshot
    assert (snapshot.connected, snapshot.charging) == (connected, charging)
    assert snapshot.charging_activity == ("idle" if status == "Available" else None)


BEFORE = STOP - timedelta(seconds=10)
AFTER = STOP + timedelta(seconds=10)


@pytest.mark.parametrize(
    ("status", "power", "shown"),
    [
        # 26 December: 10.54 kW stayed after the stop.
        ("Finishing", meter("10.54", BEFORE), None),
        ("Preparing", meter("10.54", BEFORE), None),
        ("Available", meter("10.54", BEFORE), None),
        ("SuspendedEVSE", meter("10.54", BEFORE), None),
        ("Preparing", meter("0.11", AFTER), 110),
        ("Preparing", meter("0", BEFORE), 0),
        # Steady charging does not change the value, so its age proves nothing.
        ("Charging", meter("10.54", T0), 10540),
        ("Faulted", meter("10.54", BEFORE), 10540),
        # The charger's own time wins over the time of the state change.
        (
            "Preparing",
            meter("10.54", BEFORE, source_timestamp=AFTER.isoformat()),
            10540,
        ),
        ("Preparing", meter("10.54", AFTER, source_timestamp=BEFORE.isoformat()), None),
    ],
)
def test_power_from_before_the_stop(
    status: str, power: FakeState, shown: int | None
) -> None:
    assert reading(status, power).reported_power_w == shown
