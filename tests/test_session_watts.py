"""Native session watts never depend on an assumed grid voltage or phase count."""

import asyncio
from dataclasses import replace
from typing import Any

import pytest
from test_home_assistant import TARGET, FakeHA, FakeServices, FakeState, hand_over

from chargeutils.home_assistant import Handoff, OcppAdapter, SessionWatts

BINDING = SessionWatts(
    900, 9000, lambda station, port: (station, port) == ("garage", 2)
)


class Services(FakeServices):
    available = True

    def has_service(self, domain: str, service: str) -> bool:
        return self.available and (domain, service) == ("ocpp", "set_session_limit")


def setup(**kwargs: Any) -> tuple[FakeHA, Services, OcppAdapter]:
    ha = FakeHA()
    services = Services()
    ha.services = services
    ha.states["switch.control"] = FakeState(
        "on", dict(devid="garage", conn_id=2, transaction_id=42, charger_generation=3)
    )
    options: dict[str, Any] = dict(
        status="sensor.status",
        charge_control="switch.control",
        profile_type="W",
        session_watts=BINDING,
        manual_guard=hand_over(ha),
        allow_manual=True,
    )
    return ha, services, OcppAdapter(ha, TARGET, **(options | kwargs))


@pytest.mark.parametrize("phases", [None, 1, 3])
def test_native_watts(phases: int | None) -> None:
    _, services, adapter = setup(phases=phases, session_current="number.session")
    reading = adapter.read()
    assert reading.snapshot.current_limit_ma is None
    ctx = reading.snapshot.context
    for value in (0, -1, 899, 9001, True):
        assert asyncio.run(adapter.request_power(ctx, value)) is Handoff.NOT_SENT
    assert asyncio.run(adapter.request_power_for_amps(ctx, 10)) is Handoff.NOT_SENT
    assert asyncio.run(adapter.request_current(ctx, 10000)) is Handoff.NOT_SENT
    assert not services.calls
    for value in (900, 7001, 9000):
        assert asyncio.run(adapter.request_power(ctx, value)) is Handoff.HA_COMPLETED
    assert services.calls == [
        (
            "ocpp",
            "set_session_limit",
            {"devid": "garage", "conn_id": 2, "limit_watts": w},
        )
        for w in (900, 7001, 9000)
    ]


@pytest.mark.parametrize(
    "change",
    [
        dict(devid="other"),
        dict(devid=" garage"),
        dict(conn_id=True),
        dict(conn_id=1),
        dict(transaction_id=None),
        dict(charger_generation=True),
        dict(restored=True),
    ],
)
def test_bad_identity(change: dict[str, object]) -> None:
    ha, services, adapter = setup()
    ha.states["switch.control"].attributes.update(change)
    reading = adapter.read()
    assert reading.adjustable_power is None
    assert (
        asyncio.run(adapter.request_power(reading.snapshot.context, 2000))
        is Handoff.NOT_SENT
    )
    assert not services.calls


@pytest.mark.parametrize("transaction", [42, 43])
def test_recheck_after_queue_and_callback(transaction: int) -> None:
    async def run() -> None:
        ha, services, adapter = setup()
        ctx = adapter.read().snapshot.context
        services.gate.clear()
        first = asyncio.create_task(adapter.request_power(ctx, 4000))
        await asyncio.sleep(0)
        queued = asyncio.create_task(adapter.request_power(ctx, 3000))
        await asyncio.sleep(0)
        switch = ha.states["switch.control"]
        ha.states["switch.control"] = replace(
            switch, attributes=dict(switch.attributes, transaction_id=transaction)
        )
        services.gate.set()
        assert await first is Handoff.HA_COMPLETED
        assert await queued is Handoff.NOT_SENT
        ctx = adapter.read().snapshot.context

        def withdraw(*_: object) -> None:
            services.available = False

        assert (
            await adapter.dispatch(ctx, ceiling_w=2000, on_send=withdraw)
            is Handoff.NOT_SENT
        )
        assert len(services.calls) == 1

    asyncio.run(run())


def test_no_fallback_or_retry(caplog: pytest.LogCaptureFixture) -> None:
    ha, services, adapter = setup()
    ctx = adapter.read().snapshot.context
    assert (
        asyncio.run(adapter.dispatch(ctx, ceiling_w=7001, ma=7000)) is Handoff.NOT_SENT
    )
    assert "Conflicting limit units" in caplog.text
    services.available = False
    assert asyncio.run(adapter.request_power(ctx, 7001)) is Handoff.NOT_SENT
    services.available = True
    ha.states["switch.control"].state = "off"
    assert asyncio.run(adapter.request_power(ctx, 7001)) is Handoff.NOT_SENT
    ha.states["switch.control"].state = "on"
    assert not services.calls
    services.timeout = True
    assert (
        asyncio.run(adapter.request_power(adapter.read().snapshot.context, 7001))
        is Handoff.UNKNOWN
    )
    assert len(services.calls) == 1
    assert "garage" not in caplog.text


def test_requires_explicit_handover() -> None:
    ha, services, adapter = setup()
    ha.states["input_boolean.manual"].state = "off"
    assert (
        asyncio.run(adapter.request_power(adapter.read().snapshot.context, 2000))
        is Handoff.NOT_SENT
    )
    assert not services.calls


def test_invalid_configuration() -> None:
    for options in (
        dict(profile_type="A"),
        dict(session_power="number.other"),
        dict(charge_control=None),
    ):
        with pytest.raises(ValueError):
            setup(**options)
    for low, high in ((True, 9000), (0, 1000), (2000, 1999)):
        with pytest.raises(ValueError):
            replace(BINDING, minimum_w=low, maximum_w=high)


def test_stale_slider_and_generation_do_not_authorize_writes() -> None:
    ha, services, adapter = setup(session_current="number.session")
    ctx = adapter.read().snapshot.context
    ha.states["number.session"].attributes["transaction_id"] = 43
    assert asyncio.run(adapter.request_power(ctx, 2000)) is Handoff.NOT_SENT
    ha.states["number.session"].attributes["transaction_id"] = 42
    ctx = adapter.read().snapshot.context
    for name in ("number.session", "switch.control"):
        ha.states[name].attributes["charger_generation"] = 4
    assert asyncio.run(adapter.request_power(ctx, 2000)) is Handoff.NOT_SENT
    assert not services.calls


def test_no_destination_even_if_resolution_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A resolved ceiling alone must never authorize an unbound number write."""
    _, services, adapter = setup(session_watts=None, phases=1)
    ctx = adapter.read().snapshot.context
    monkeypatch.setattr(
        adapter, "resolve_power_limit", lambda ceiling, reading: ceiling
    )
    assert asyncio.run(adapter.request_power(ctx, 2300)) is Handoff.NOT_SENT
    assert not services.calls


@pytest.mark.parametrize("port", [2, 3])
def test_preparing_transition_preserves_only_the_same_outlet(port: int) -> None:
    binding = replace(
        BINDING, matches=lambda station, port: station == "garage" and port in (2, 3)
    )
    ha, services, adapter = setup(session_watts=binding)
    ha.states["sensor.status"].state = "Preparing"
    ctx = adapter.read().snapshot.context
    assert ctx.session_id == "42"
    ha.states["sensor.status"].state = "Charging"
    ha.states["switch.control"].attributes["conn_id"] = port
    assert (adapter.read().snapshot.context == ctx) is (port == 2)
    if port != 2:
        assert asyncio.run(adapter.request_power(ctx, 2000)) is Handoff.NOT_SENT
        assert not services.calls
