"""A start blocks the next one only until its session has come and gone."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from test_home_assistant import TARGET, FakeHA, hand_over
from test_paused_transaction import NUMBER, SWITCH
from test_paused_transaction import step as publish

from chargeutils.home_assistant import Handoff, OcppAdapter
from chargeutils.model import Action


@pytest.mark.parametrize("ended", ["Available", "Finishing"])
def test_the_next_car_can_start_within_ninety_seconds(ended: str) -> None:
    now = datetime(2030, 1, 1, tzinfo=UTC)
    ha = FakeHA()
    publish(ha, "Preparing", None)
    adapter = OcppAdapter(
        ha,
        TARGET,
        status="sensor.status",
        session_current=NUMBER,
        charge_control=SWITCH,
        allow_manual=True,
        manual_guard=hand_over(ha),
        profile_type="A",
        phases=3,
        clock=lambda: now,
    )

    def start() -> Handoff:
        context = adapter.read().snapshot.context
        return asyncio.run(adapter.dispatch(context, action=Action.START))

    assert start() is Handoff.HA_COMPLETED
    assert start() is Handoff.NOT_SENT
    for status, session in (("Charging", "42"), (ended, None), ("Preparing", None)):
        now += timedelta(seconds=5)
        publish(ha, status, session)
        adapter.read()
    assert start() is Handoff.HA_COMPLETED
