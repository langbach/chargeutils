"""One outlet, a simulated HA service queue and a clock advanced only by tests."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from test_home_assistant import TARGET, FakeHA, FakeState, hand_over, matter
from test_paused_transaction import NUMBER, SWITCH
from test_paused_transaction import step as publish

from chargeutils.control import (
    BlockReason,
    ControlSettings,
    ControlState,
    ControlView,
    Hold,
    OutletControl,
)
from chargeutils.home_assistant import Handoff, OcppAdapter
from chargeutils.model import Action

STOP = ("switch", "turn_off", {"entity_id": SWITCH})
START = (
    "ocpp",
    "start_transaction",
    {"devid": "garage", "conn_id": 1, "limit_amps": 10},
)
POINTS = ("grace", "stopping", "ended", "retry", "starting")


def limit(value: int) -> tuple[str, str, dict[str, object]]:
    return "number", "set_value", {"entity_id": NUMBER, "value": value}


class Outlet:
    def __init__(self, *, watts: bool = False, phases: int | None = 3) -> None:
        self.now = datetime(2030, 1, 1, tzinfo=UTC)
        self.ha = FakeHA()
        self.calls = self.ha.services.calls
        self.holds: list[Hold | None] = []
        self.watts = watts
        self.active("Charging", 12)
        self.adapter = OcppAdapter(
            self.ha,
            TARGET,
            status="sensor.status",
            session_current=None if watts else NUMBER,
            session_power=NUMBER if watts else None,
            charge_control=SWITCH,
            allow_manual=True,
            manual_guard=hand_over(self.ha),
            profile_type="W" if watts else "A",
            phases=phases,
            clock=lambda: self.now,
        )
        self.control = OutletControl(self.adapter, on_hold=self.holds.append)

    def active(self, status: str, amps: int | None, tx: str = "42") -> None:
        publish(self.ha, status, tx)
        number = self.ha.states[NUMBER]
        value = amps if not self.watts or amps is None else amps * 690
        if self.watts:
            number.attributes.update(unit_of_measurement="W", max=11040)
        key = "confirmed_power" if self.watts else "confirmed_current"
        number.attributes[key] = value
        number.state = str(value) if value is not None else "unknown"

    def tick(self, seconds: int = 0) -> ControlView:
        self.now += timedelta(seconds=seconds)
        return asyncio.run(self.control.step())

    def hold(self) -> None:
        self.control.set_ceiling(0)
        self.tick()
        assert self.calls[-1] == limit(0)
        self.active("SuspendedEVSE", 0)
        assert self.tick().state is ControlState.HELD

    def resume_to(self, point: str) -> None:
        self.hold()
        self.control.set_ceiling(10999)
        assert self.tick().state is ControlState.RESUMING
        self.active("SuspendedEVSE", 10)
        self.tick(14)
        assert self.calls == [limit(0), limit(6900 if self.watts else 10)]
        if point == "grace":
            return
        self.tick(1)
        assert self.calls[-1] == STOP
        if point == "stopping":
            return
        publish(self.ha, "Finishing", None)
        if point == "ended":
            return
        if point == "retry":
            del self.ha.states[SWITCH].attributes["devid"]
        self.tick()
        self.ha.states[SWITCH].attributes["devid"] = "garage"


def test_resume_by_raising_only() -> None:
    outlet = Outlet()
    assert outlet.tick().state is ControlState.RELEASED
    outlet.resume_to("grace")
    outlet.active("Charging", 10)
    view = outlet.tick(1)
    assert view.state is ControlState.FOLLOWING
    assert (view.ceiling_ma, view.applied_ma, view.maximum_ma) == (10999, 10000, 32000)
    assert outlet.holds == [Hold("42", 1, outlet.now - timedelta(seconds=15)), None]
    assert outlet.calls == [limit(0), limit(10)]


def test_wait_for_old_session_then_start_once_and_remember() -> None:
    outlet = Outlet()
    outlet.resume_to("stopping")
    for status in ("SuspendedEVSE", "Finishing"):
        publish(outlet.ha, status, "42")
        outlet.tick(2)
        assert outlet.calls == [limit(0), limit(10), STOP]
    publish(outlet.ha, "Finishing", None)
    assert outlet.tick().plugged
    assert outlet.calls[-1] == START
    outlet.tick(30)
    assert outlet.calls.count(START) == 1
    outlet.active("Charging", 10, "43")
    assert outlet.tick().state is ControlState.FOLLOWING
    outlet.control.set_ceiling(0)
    outlet.tick()
    outlet.active("SuspendedEVSE", 0, "43")
    outlet.tick()
    outlet.control.set_ceiling(8000)
    outlet.tick()
    assert outlet.calls[-1] == STOP


def test_refused_start_retries_only_after_delay() -> None:
    outlet = Outlet()
    outlet.resume_to("retry")
    outlet.tick(29)
    assert outlet.calls[-1] == STOP
    outlet.tick(1)
    assert outlet.calls[-1] == START


def test_three_refusals_block_until_new_ceiling() -> None:
    outlet = Outlet()
    outlet.resume_to("retry")
    del outlet.ha.states[SWITCH].attributes["conn_id"]
    assert outlet.tick(30).state is ControlState.RESUMING
    assert outlet.tick(30).reason is BlockReason.START_REFUSED
    outlet.ha.states[SWITCH].attributes["conn_id"] = 1
    assert outlet.tick(300).state is ControlState.BLOCKED
    assert outlet.calls[-1] == STOP
    outlet.control.set_ceiling(8000)
    outlet.tick()
    assert outlet.calls[-1][2]["limit_amps"] == 8


@pytest.mark.parametrize("delay", [30, 120])
def test_refused_start_then_accepted_after_both_waits(delay: int) -> None:
    outlet = Outlet()
    outlet.control = OutletControl(
        outlet.adapter, settings=ControlSettings(start_retry=timedelta(seconds=delay))
    )
    outlet.resume_to("ended")
    outlet.ha.services.timeout = True

    async def queued_start() -> None:
        async with outlet.adapter._lock:
            start = asyncio.create_task(outlet.control.step())
            await asyncio.sleep(0)
            outlet.now += timedelta(seconds=10)
        assert (await start).state is ControlState.RESUMING

    asyncio.run(queued_start())
    outlet.ha.services.timeout = False
    assert outlet.tick(max(90, delay) - 1).state is ControlState.RESUMING
    assert outlet.calls.count(START) == 1
    assert outlet.tick(1).state is ControlState.RESUMING
    assert outlet.calls[-2:] == [START, START]
    outlet.active("Charging", 10, "43")
    assert outlet.tick().state is ControlState.FOLLOWING


@pytest.mark.parametrize("timeout", [True, False])
def test_three_sent_starts_need_three_full_reservations(timeout: bool) -> None:
    outlet = Outlet()
    outlet.resume_to("ended")
    outlet.ha.services.timeout = timeout
    for attempt in range(1, 4):
        assert outlet.tick(0 if attempt == 1 else 1).state is ControlState.RESUMING
        assert outlet.tick(89).state is ControlState.RESUMING
        assert outlet.calls.count(START) == attempt
    assert outlet.tick(1).reason is BlockReason.START_REFUSED
    assert outlet.tick(90).state is ControlState.BLOCKED
    assert outlet.calls.count(START) == 3


@pytest.mark.parametrize("timeout", [True, False])
@pytest.mark.parametrize("pending", [True, False])
@pytest.mark.parametrize(
    "signal", ["Charging", "SuspendedEV", "SuspendedEVSE", "switch", "tx", "number"]
)
def test_person_stopped_session_between_steps(
    timeout: bool, pending: bool, signal: str
) -> None:
    outlet = Outlet()
    outlet.resume_to("ended")
    services = outlet.ha.services
    services.timeout = timeout

    async def run() -> None:
        if pending:
            services.gate.clear()
        start = asyncio.create_task(outlet.control.step())
        await asyncio.sleep(0)
        assert outlet.calls[-1] == START
        assert start.done() is not pending
        if signal in ("switch", "tx", "number"):
            publish(outlet.ha, "Preparing", "43" if signal == "tx" else None)
            if signal == "switch":
                outlet.ha.states[SWITCH].state = "on"
            if signal == "number":
                outlet.ha.states[NUMBER] = FakeState(
                    "unknown", {"transaction_id": "43"}
                )
            outlet.adapter.read()
        else:
            outlet.adapter.observe_status(signal)
        publish(outlet.ha, "Finishing", None)
        outlet.adapter.observe_status("Finishing")
        services.gate.set()
        await start

    asyncio.run(run())
    assert outlet.tick(90).state is ControlState.WAITING
    assert outlet.holds[-1] is None
    outlet.control.set_ceiling(8000)
    outlet.tick(90)
    assert outlet.calls == [limit(0), limit(10), STOP, START]


def test_active_reading_without_id_cancels_retry() -> None:
    outlet = Outlet()
    outlet.resume_to("starting")
    outlet.ha.states["sensor.status"].state = "SuspendedEV"
    outlet.adapter.read()
    publish(outlet.ha, "Preparing", None)
    assert outlet.tick(90).state is ControlState.WAITING
    assert outlet.calls.count(START) == 1


@pytest.mark.parametrize("signal", ["switch", "tx", "previous"])
def test_status_event_alone_can_reveal_a_session(signal: str) -> None:
    outlet = Outlet()
    outlet.resume_to("starting")
    publish(outlet.ha, "Preparing", "43" if signal == "tx" else None)
    if signal == "switch":
        outlet.ha.states[SWITCH].state = "on"
    previous = "Charging" if signal == "previous" else "Finishing"
    outlet.adapter.observe_status("Preparing", previous)
    publish(outlet.ha, "Finishing", None)
    assert outlet.tick(90).state is ControlState.WAITING
    assert outlet.calls.count(START) == 1


def test_person_stops_while_retry_is_queued() -> None:
    outlet = Outlet()
    outlet.resume_to("starting")
    outlet.now += timedelta(seconds=90)

    async def run() -> None:
        async with outlet.adapter._lock:
            retry = asyncio.create_task(outlet.control.step())
            await asyncio.sleep(0)
            outlet.adapter.observe_status("Charging")
            outlet.adapter.observe_status("Finishing", "Charging")
        await retry

    asyncio.run(run())
    assert outlet.calls.count(START) == 1
    assert outlet.tick().state is ControlState.WAITING


def test_only_an_explicit_request_starts_after_a_session_ended() -> None:
    outlet = Outlet()
    outlet.resume_to("starting")
    outlet.active("Charging", 10, "43")
    outlet.tick()
    publish(outlet.ha, "Preparing", None)
    outlet.tick(60)
    assert outlet.calls.count(START) == 1
    context = outlet.adapter.read().snapshot.context
    result = asyncio.run(outlet.adapter.request_switch(context, Action.START))
    assert result is Handoff.HA_COMPLETED


@pytest.mark.parametrize("timeout", [True, False])
@pytest.mark.parametrize("source", ["event", "reading", "step", "offline"])
def test_unavailable_during_start_wait_blocks(timeout: bool, source: str) -> None:
    outlet = Outlet()
    outlet.resume_to("ended")
    outlet.ha.services.timeout = timeout
    outlet.tick()
    if source == "event":
        outlet.adapter.observe_status("unavailable")
    else:
        publish(outlet.ha, "unavailable", None)
        if source == "offline":
            outlet.ha.states[SWITCH] = FakeState("unavailable")
        if source in ("step", "offline"):
            outlet.tick(10)
        else:
            outlet.adapter.read()
    publish(outlet.ha, "Preparing", None)
    view = outlet.tick(90)
    assert view.state is ControlState.BLOCKED
    assert view.reason is BlockReason.START_UNKNOWN
    assert outlet.holds[-1] is None
    outlet.control.set_ceiling(8000)
    assert outlet.tick().state is ControlState.WAITING
    assert outlet.calls[-1] == START
    assert outlet.calls.count(START) == 1


def test_unanswered_start_then_cable_moved() -> None:
    outlet = Outlet()
    outlet.resume_to("ended")
    outlet.ha.services.timeout = True
    outlet.tick()
    outlet.adapter.observe_status("Available")
    publish(outlet.ha, "Preparing", None)
    assert outlet.tick(90).state is ControlState.WAITING
    assert outlet.holds[-1] is None
    assert outlet.calls.count(START) == 1


def test_unanswered_start_then_zero_ceiling() -> None:
    outlet = Outlet()
    outlet.resume_to("ended")
    outlet.ha.services.timeout = True
    outlet.tick()
    outlet.control.set_ceiling(0)
    assert outlet.tick(90).state is ControlState.HELD
    assert outlet.calls.count(START) == 1
    outlet.ha.services.timeout = False
    outlet.active("Charging", 10, "43")
    outlet.tick()
    assert outlet.calls[-1] == limit(0)


def test_stop_timeout_never_restarts_a_late_session() -> None:
    outlet = Outlet()
    outlet.resume_to("stopping")
    assert outlet.tick(59).state is ControlState.RESUMING
    assert outlet.tick(1).reason is BlockReason.SESSION_DID_NOT_END
    publish(outlet.ha, "Preparing", None)
    assert outlet.tick().state is ControlState.BLOCKED
    assert outlet.calls == [limit(0), limit(10), STOP]


@pytest.mark.parametrize("point", POINTS)
@pytest.mark.parametrize("ceiling", [0, 8000])
def test_new_ceiling_during_resume(point: str, ceiling: int) -> None:
    outlet = Outlet()
    outlet.resume_to(point)
    outlet.control.set_ceiling(ceiling)
    outlet.calls.clear()
    outlet.tick()
    if point == "grace":
        assert outlet.calls == [limit(ceiling // 1000)]
    else:
        if point == "stopping":
            # The old session is still writable while the stop is pending.
            assert outlet.calls == [limit(ceiling // 1000)]
            outlet.calls.clear()
            publish(outlet.ha, "Preparing", None)
            outlet.tick()
        if point == "starting":
            outlet.active("Charging", 10, "43")
            outlet.tick()
            assert outlet.calls == [limit(ceiling // 1000)]
        elif ceiling:
            outlet.tick(30)
            assert outlet.calls == [
                (
                    "ocpp",
                    "start_transaction",
                    {"devid": "garage", "conn_id": 1, "limit_amps": 8},
                )
            ]
        else:
            assert outlet.tick(100).state is ControlState.HELD
            assert not outlet.calls
            outlet.control.set_ceiling(10000)
            outlet.tick()
            assert outlet.calls == [START]


@pytest.mark.parametrize("point", POINTS)
@pytest.mark.parametrize("queued", [False, True])
def test_never_resume_a_different_car(point: str, queued: bool) -> None:
    outlet = Outlet()
    outlet.resume_to(point)
    outlet.calls.clear()
    if queued:
        outlet.adapter.observe_status("Available")
    else:
        publish(outlet.ha, "Available", None)
        assert outlet.tick().plugged is False
    publish(outlet.ha, "Preparing", None)
    assert outlet.tick(100).plugged is True
    assert outlet.holds[-1] is None
    assert not outlet.calls
    outlet.active("SuspendedEVSE", None, "99")
    outlet.tick()
    outlet.tick(100)
    assert outlet.calls == [limit(10)]


@pytest.mark.parametrize("restore", [False, True])
def test_restart_requires_stored_hold(restore: bool) -> None:
    outlet = Outlet()
    outlet.hold()
    stored = outlet.holds[-1] if restore else None
    restarted = Outlet()
    restarted.active("SuspendedEVSE", 0)
    restarted.control = OutletControl(restarted.adapter, hold=stored)
    restarted.control.set_ceiling(10000)
    restarted.tick()
    restarted.active("SuspendedEVSE", 10)
    restarted.tick(15)
    assert restarted.calls == ([limit(10), STOP] if restore else [limit(10)])


def test_someone_elses_stop_is_not_a_hold() -> None:
    outlet = Outlet()
    publish(outlet.ha, "Preparing", None)
    outlet.control.set_ceiling(0)
    outlet.tick()
    outlet.control.set_ceiling(10000)
    assert outlet.tick(60).state is ControlState.WAITING
    assert not outlet.calls and not outlet.holds


def test_override_stays_visible_until_new_request_or_session() -> None:
    outlet = Outlet()
    outlet.control.set_ceiling(10000)
    outlet.tick()
    outlet.active("Charging", 10)
    assert outlet.tick().state is ControlState.FOLLOWING
    outlet.active("Charging", 8)
    view = outlet.tick()
    assert view.state is ControlState.OVERRIDDEN and view.applied_ma == 8000
    outlet.tick(60)
    assert outlet.calls == [limit(10)]
    outlet.control.set_ceiling(9000)
    outlet.tick()
    assert outlet.calls[-1] == limit(9)
    outlet.active("Charging", 9)
    outlet.tick()
    outlet.active("Charging", 8)
    assert outlet.tick().state is ControlState.OVERRIDDEN
    outlet.active("Charging", None, "43")
    outlet.tick()
    assert outlet.calls == [limit(10), limit(9), limit(9)]


def test_hand_over_withdrawn_before_start() -> None:
    outlet = Outlet()
    outlet.resume_to("ended")
    outlet.ha.states[hand_over(outlet.ha)].state = "off"
    assert outlet.tick().reason is BlockReason.NO_PERMISSION
    assert outlet.calls[-1] == STOP


def test_watts_round_down_for_both_limit_and_start() -> None:
    outlet = Outlet(watts=True)
    outlet.resume_to("starting")
    assert outlet.calls == [
        limit(0),
        limit(6900),
        STOP,
        (
            "ocpp",
            "start_transaction",
            {"devid": "garage", "conn_id": 1, "limit_watts": 6900},
        ),
    ]


def test_unknown_phases_cannot_write_watts() -> None:
    outlet = Outlet(watts=True, phases=None)
    outlet.control.set_ceiling(10000)
    assert outlet.tick().reason is BlockReason.UNSUPPORTED
    assert not outlet.calls


def test_matter_disables_then_sets_limit_before_enabling() -> None:
    ha = FakeHA()
    ha.states[NUMBER] = FakeState("12", ha.states[NUMBER].attributes)
    adapter = matter(ha, current=NUMBER, start=True)
    now = datetime(2030, 1, 1, tzinfo=UTC)
    ha.states["binary_sensor.plug"].last_changed = now
    adapter._clock = lambda: now
    control = OutletControl(adapter)
    control.set_ceiling(5999)
    asyncio.run(control.step())
    ha.states[SWITCH].state = ha.states["binary_sensor.enabled"].state = "off"
    assert asyncio.run(control.step()).state is ControlState.HELD
    control.set_ceiling(10500)
    asyncio.run(control.step())
    assert ha.services.calls == [STOP, limit(10)]
    ha.states[NUMBER].state = "10"
    asyncio.run(control.step())
    ha.states[SWITCH].state = ha.states["binary_sensor.enabled"].state = "on"
    assert asyncio.run(control.step()).state is ControlState.FOLLOWING
    assert ha.services.calls == [
        STOP,
        limit(10),
        ("switch", "turn_on", {"entity_id": SWITCH}),
    ]


def test_simultaneous_steps_send_one_limit() -> None:
    async def run() -> None:
        outlet = Outlet()
        outlet.control.set_ceiling(10000)
        await asyncio.gather(outlet.control.step(), outlet.control.step())
        assert outlet.calls == [limit(10)]

    asyncio.run(run())


def test_ceiling_can_change_in_dispatch_queue() -> None:
    outlet = Outlet()
    outlet.resume_to("ended")

    async def run() -> None:
        async with outlet.adapter._lock:
            pending = asyncio.create_task(outlet.control.step())
            await asyncio.sleep(0)
            outlet.control.set_ceiling(0)
        await pending
        assert outlet.calls[-1] == STOP

    asyncio.run(run())


def test_no_ordinary_zero_or_unowned_finishing_start() -> None:
    outlet = Outlet()
    adapter = outlet.adapter
    context = adapter.read().snapshot.context
    assert asyncio.run(adapter.request_current(context, 0)) is Handoff.NOT_SENT
    publish(outlet.ha, "Finishing", None)
    idle = adapter.read()
    start = adapter.request_switch(idle.snapshot.context, Action.START)
    assert asyncio.run(start) is Handoff.NOT_SENT
    assert not outlet.calls


def test_override_while_resuming_cancels_restart() -> None:
    outlet = Outlet()
    outlet.resume_to("grace")
    outlet.active("SuspendedEVSE", 8)
    assert outlet.tick(1).state is ControlState.OVERRIDDEN
    assert outlet.holds[-1] is None
    assert outlet.calls == [limit(0), limit(10)]


def test_new_session_after_unknown_start_applies_latest_ceiling() -> None:
    outlet = Outlet()
    outlet.resume_to("ended")
    outlet.ha.services.timeout = True
    assert outlet.tick().state is ControlState.RESUMING
    outlet.control.set_ceiling(8000)
    outlet.ha.services.timeout = False
    outlet.tick(89)
    assert outlet.calls.count(START) == 1
    assert outlet.calls[-1] == START
    outlet.active("Charging", None, "99")
    outlet.tick()
    assert outlet.calls[-1] == limit(8)


def test_failed_hold_never_grants_resume() -> None:
    outlet = Outlet()
    outlet.control.set_ceiling(0)
    outlet.ha.services.timeout = True
    assert outlet.tick().reason is BlockReason.LIMIT_REFUSED
    outlet.ha.services.timeout = False
    outlet.active("SuspendedEVSE", 0)
    outlet.control.set_ceiling(10000)
    outlet.tick()
    outlet.tick(30)
    assert not outlet.holds
    assert outlet.calls == [limit(0), limit(10)]


def test_held_car_can_be_released() -> None:
    outlet = Outlet()
    outlet.resume_to("ended")
    outlet.control.set_ceiling(None)
    assert outlet.tick(300).state is ControlState.RELEASED
    assert outlet.holds[-1] is None
    outlet.control.set_ceiling(9000)
    assert outlet.tick().state is ControlState.WAITING
    assert outlet.calls[-1] == STOP


def test_limit_loss_and_new_session_require_fresh_limit() -> None:
    outlet = Outlet()
    outlet.control.set_ceiling(10000)
    outlet.active("Charging", 10)
    assert outlet.tick().state is ControlState.FOLLOWING
    outlet.active("Charging", None)
    outlet.tick()
    outlet.active("Charging", None, "43")
    outlet.tick()
    assert outlet.calls == [limit(10), limit(10)]


def test_stopped_by_someone_else_during_hold() -> None:
    outlet = Outlet()
    outlet.hold()
    publish(outlet.ha, "Finishing", None)
    outlet.control.set_ceiling(8000)
    assert outlet.tick(60).state is ControlState.WAITING
    assert outlet.holds[-1] is None
    assert outlet.calls == [limit(0)]


def test_generation_change_invalidates_resume() -> None:
    outlet = Outlet()
    outlet.resume_to("ended")
    publish(outlet.ha, "Preparing", None, generation=2)
    assert outlet.tick().state is ControlState.WAITING
    assert outlet.calls[-1] == STOP


def test_matter_replug_during_hold_cannot_enable() -> None:
    ha = FakeHA()
    ha.states[NUMBER].attributes["min"] = 0
    adapter = matter(ha, current=NUMBER, start=True)
    now = datetime(2030, 1, 1, tzinfo=UTC)
    ha.states["binary_sensor.plug"].last_changed = now
    adapter._clock = lambda: now
    control = OutletControl(adapter)
    control.set_ceiling(0)
    asyncio.run(control.step())
    ha.states[SWITCH].state = ha.states["binary_sensor.enabled"].state = "off"
    assert asyncio.run(control.step()).state is ControlState.HELD
    ha.states["binary_sensor.plug"].last_changed = now + timedelta(seconds=1)
    control.set_ceiling(16000)
    asyncio.run(control.step())
    assert ha.services.calls == [STOP]


def test_clamp_to_last_supported_step() -> None:
    outlet = Outlet()
    outlet.ha.states[NUMBER].attributes.update(step=3, max=32)
    outlet.control.set_ceiling(40000)
    assert outlet.tick().maximum_ma == 30000
    assert outlet.calls == [limit(30)]


def test_first_limit_after_switch_precedes_number() -> None:
    outlet = Outlet()
    number = outlet.ha.states[NUMBER]
    outlet.ha.states[NUMBER] = FakeState("unavailable")
    outlet.control.set_ceiling(10000)
    outlet.tick()
    outlet.ha.states[NUMBER] = number
    outlet.tick()
    assert outlet.calls == [limit(10)]


def test_explicit_limited_start_checks_unit_address_and_reservation() -> None:
    outlet = Outlet()
    adapter = outlet.adapter
    publish(outlet.ha, "Preparing", None)
    context = adapter.read().snapshot.context

    def send() -> Handoff:
        return asyncio.run(adapter.dispatch(context, action=Action.START, limit_amps=8))

    wrong_unit = adapter.dispatch(context, action=Action.START, limit_watts=5520)
    assert asyncio.run(wrong_unit) is Handoff.NOT_SENT
    outlet.ha.states[SWITCH].attributes["conn_id"] = 0
    assert send() is Handoff.NOT_SENT
    outlet.ha.states[SWITCH].attributes["conn_id"] = 1
    assert send() is Handoff.HA_COMPLETED
    assert send() is Handoff.NOT_SENT
    assert outlet.calls == [
        (
            "ocpp",
            "start_transaction",
            {"devid": "garage", "conn_id": 1, "limit_amps": 8},
        )
    ]


def test_no_start_from_finishing_with_merely_a_limit() -> None:
    outlet = Outlet()
    publish(outlet.ha, "Finishing", None)
    context = outlet.adapter.read().snapshot.context
    start = outlet.adapter.dispatch(context, action=Action.START, limit_amps=10)
    assert asyncio.run(start) is Handoff.NOT_SENT
    assert not outlet.calls


def test_hand_over_withdrawn_in_start_queue() -> None:
    outlet = Outlet()
    outlet.resume_to("ended")

    async def run() -> None:
        async with outlet.adapter._lock:
            pending = asyncio.create_task(outlet.control.step())
            await asyncio.sleep(0)
            outlet.ha.states[hand_over(outlet.ha)].state = "off"
        assert (await pending).reason is BlockReason.NO_PERMISSION
        assert outlet.calls[-1] == STOP

    asyncio.run(run())


def test_changed_ceiling_after_stop_timeout_clears_block() -> None:
    outlet = Outlet()
    outlet.resume_to("stopping")
    assert outlet.tick(60).reason is BlockReason.SESSION_DID_NOT_END
    outlet.control.set_ceiling(0)
    outlet.tick()
    assert outlet.calls[-1] == limit(0)


def test_restored_hold_cannot_restart_a_different_session() -> None:
    outlet = Outlet()
    stored = Hold("41", 1, outlet.now)
    outlet.control = OutletControl(outlet.adapter, hold=stored)
    outlet.active("SuspendedEVSE", 0)
    outlet.control.set_ceiling(10000)
    outlet.tick()
    outlet.active("SuspendedEVSE", 10)
    outlet.tick(15)
    assert outlet.calls == [limit(10)]


def test_a_pause_command_cannot_target_a_positive_only_number() -> None:
    outlet = Outlet()
    outlet.ha.states[NUMBER].attributes["min"] = 6
    outlet.control.set_ceiling(0)
    assert outlet.tick().reason is BlockReason.LIMIT_REFUSED
    assert not outlet.calls and not outlet.holds


def test_unknown_during_start_cannot_weaken_reservation() -> None:
    outlet = Outlet()
    outlet.resume_to("ended")
    outlet.ha.services.timeout = True
    outlet.tick()
    publish(outlet.ha, "Preparing", None)
    outlet.tick(30)
    context = outlet.adapter.read().snapshot.context
    result = asyncio.run(outlet.adapter.request_switch(context, Action.START))
    assert result is Handoff.NOT_SENT
    assert outlet.calls.count(START) == 1


def test_override_survives_temporary_number_loss_in_same_transaction() -> None:
    outlet = Outlet()
    outlet.control.set_ceiling(12000)
    assert outlet.tick().state is ControlState.FOLLOWING
    outlet.active("Charging", 8)
    assert outlet.tick().state is ControlState.OVERRIDDEN
    outlet.ha.states[NUMBER] = FakeState("unavailable")
    outlet.tick()
    outlet.active("Charging", 8)
    assert outlet.tick().state is ControlState.OVERRIDDEN
    assert not outlet.calls


def test_superseded_pause_cannot_swallow_the_next_hold() -> None:
    outlet = Outlet()
    outlet.control.set_ceiling(0)
    outlet.tick()
    outlet.control.set_ceiling(10000)
    outlet.tick()
    outlet.active("Charging", 10)
    assert outlet.tick().state is ControlState.FOLLOWING
    outlet.control.set_ceiling(0)
    outlet.tick()
    assert outlet.calls == [limit(0), limit(10), limit(0)]


@pytest.mark.parametrize(("ceiling", "maximum"), [(0, 32), (10000, 32), (10000, 8)])
def test_changed_reading_in_limit_queue_is_not_a_refusal(
    ceiling: int, maximum: int
) -> None:
    outlet = Outlet()
    outlet.control.set_ceiling(ceiling)

    async def run() -> None:
        async with outlet.adapter._lock:
            pending = asyncio.create_task(outlet.control.step())
            await asyncio.sleep(0)
            if maximum == 8:
                outlet.ha.states[NUMBER].attributes["max"] = maximum
            else:
                outlet.active("Charging", 11)
        await pending
        assert not outlet.calls
        await outlet.control.step()
        assert outlet.calls == [limit(min(ceiling // 1000, maximum))]

    asyncio.run(run())


@pytest.mark.parametrize("overridden", [True, False])
def test_status_gap_does_not_authorise_overwriting_same_session(
    overridden: bool,
) -> None:
    outlet = Outlet()
    outlet.control.set_ceiling(12000)
    assert outlet.tick().state is ControlState.FOLLOWING
    if overridden:
        outlet.active("Charging", 8)
        assert outlet.tick().state is ControlState.OVERRIDDEN
    outlet.ha.states["sensor.status"].state = "unavailable"
    assert outlet.tick().plugged is None
    outlet.active("Charging", 8)
    assert outlet.tick().state is ControlState.OVERRIDDEN
    assert not outlet.calls


def test_unknown_setting_during_stop_requires_lower_ceiling() -> None:
    outlet = Outlet()
    outlet.resume_to("stopping")
    outlet.active("SuspendedEVSE", None)
    outlet.control.set_ceiling(8000)
    outlet.tick()
    assert outlet.calls[-1] == limit(8)


def test_pending_higher_limit_during_stop_is_superseded() -> None:
    outlet = Outlet()
    outlet.resume_to("stopping")
    outlet.control.set_ceiling(9000)
    outlet.tick()
    assert outlet.calls[-1] == limit(9)
    outlet.active("SuspendedEVSE", 7)
    outlet.control.set_ceiling(8000)
    outlet.tick()
    assert outlet.calls[-1] == limit(8)


def test_matter_can_disable_while_number_is_missing() -> None:
    ha = FakeHA()
    ha.states[NUMBER] = FakeState("unavailable")
    control = OutletControl(matter(ha, current=NUMBER, start=True))
    control.set_ceiling(0)
    asyncio.run(control.step())
    assert ha.services.calls == [STOP]
    ha.states[SWITCH].state = ha.states["binary_sensor.enabled"].state = "off"
    assert asyncio.run(control.step()).state is ControlState.HELD


def test_matter_waits_for_supply_reading_before_enabling() -> None:
    ha = FakeHA()
    control = OutletControl(matter(ha, current=NUMBER, start=True))
    control.set_ceiling(0)
    asyncio.run(control.step())
    ha.states[SWITCH].state = ha.states["binary_sensor.enabled"].state = "off"
    assert asyncio.run(control.step()).state is ControlState.HELD
    control.set_ceiling(16000)
    ha.states["binary_sensor.enabled"].state = "unavailable"
    asyncio.run(control.step())
    assert ha.services.calls == [STOP]
    ha.states["binary_sensor.enabled"].state = "off"
    asyncio.run(control.step())
    assert ha.services.calls[-1] == ("switch", "turn_on", {"entity_id": SWITCH})


def test_matter_can_hold_after_supply_recovers() -> None:
    ha = FakeHA()
    control = OutletControl(matter(ha, current=NUMBER, start=True))
    control.set_ceiling(0)
    ha.states["binary_sensor.enabled"].state = "unavailable"
    asyncio.run(control.step())
    assert not ha.services.calls
    ha.states["binary_sensor.enabled"].state = "on"
    asyncio.run(control.step())
    assert ha.services.calls == [STOP]


@pytest.mark.parametrize("held", [True, False])
def test_override_after_brief_loss_of_accepted_limit(held: bool) -> None:
    outlet = Outlet()
    if held:
        outlet.hold()
    else:
        outlet.control.set_ceiling(12000)
        assert outlet.tick().state is ControlState.FOLLOWING
    outlet.active("SuspendedEVSE" if held else "Charging", None)
    outlet.tick()
    outlet.active("Charging", 8)
    assert outlet.tick().state is ControlState.OVERRIDDEN
    assert outlet.tick(60).state is ControlState.OVERRIDDEN
    assert outlet.calls[-1] == limit(0 if held else 12)


def test_status_gap_does_not_clear_timeout_for_same_transaction() -> None:
    outlet = Outlet()
    outlet.resume_to("stopping")
    assert outlet.tick(60).reason is BlockReason.SESSION_DID_NOT_END
    outlet.ha.states["sensor.status"].state = "unavailable"
    assert outlet.tick().plugged is None
    outlet.active("SuspendedEVSE", 10)
    assert outlet.tick().reason is BlockReason.SESSION_DID_NOT_END
    assert outlet.calls[-1] == STOP


def test_matter_person_enables_while_enable_is_queued() -> None:
    ha = FakeHA()
    adapter = matter(ha, current=NUMBER, start=True)
    control = OutletControl(adapter)

    async def run() -> None:
        control.set_ceiling(0)
        await control.step()
        ha.states[SWITCH].state = ha.states["binary_sensor.enabled"].state = "off"
        assert (await control.step()).state is ControlState.HELD
        control.set_ceiling(16000)
        async with adapter._lock:
            pending = asyncio.create_task(control.step())
            await asyncio.sleep(0)
            ha.states[SWITCH].state = ha.states["binary_sensor.enabled"].state = "on"
        await pending
        assert (await control.step()).state is ControlState.FOLLOWING
        assert ha.services.calls == [STOP]

    asyncio.run(run())


@pytest.mark.parametrize("ceiling", [0, 8000])
def test_lower_ceiling_on_stop_deadline_is_still_sent(ceiling: int) -> None:
    outlet = Outlet()
    outlet.resume_to("stopping")
    outlet.control.set_ceiling(ceiling)
    assert outlet.tick(60).reason is BlockReason.SESSION_DID_NOT_END
    assert outlet.calls[-1] == limit(ceiling // 1000)


@pytest.mark.parametrize(
    "event", ["address_loss", "withdraw", "replug", "zero", "transient"]
)
def test_resume_retry_after_queued_refusal(event: str) -> None:
    outlet = Outlet()
    outlet.resume_to("ended")
    outlet.calls.clear()
    attrs = outlet.ha.states[SWITCH].attributes

    async def run() -> None:
        if event == "transient":
            # Never entered the queue. The original connector is still present.
            del attrs["devid"]
        async with outlet.adapter._lock:
            pending = asyncio.create_task(outlet.control.step())
            await asyncio.sleep(0)
            if event == "address_loss":
                del attrs["devid"]
            elif event == "replug":
                outlet.adapter.record_disconnect()
            elif event == "withdraw":
                outlet.adapter.set_manual(False)
                outlet.adapter.set_manual(True)
            elif event == "zero":
                outlet.control.set_ceiling(0)
        view = await pending
        assert not outlet.calls
        attrs["devid"] = "garage"
        start = outlet.now
        for seconds in (29, 30, 31):
            outlet.now = start + timedelta(seconds=seconds)
            if seconds == 31 and event in ("replug", "address_loss"):
                outlet.adapter.observe_status("Available")
                publish(outlet.ha, "Preparing", None)
            await outlet.control.step()
            assert outlet.calls == (
                [START] if event == "transient" and seconds >= 30 else []
            )
        if event in ("address_loss", "withdraw", "replug"):
            assert view.reason is BlockReason.RESUME_INVALIDATED
            assert outlet.holds[-1] is None

    asyncio.run(run())


def test_retry_cannot_change_connector() -> None:
    outlet = Outlet()
    outlet.resume_to("retry")
    outlet.ha.states[SWITCH].attributes["conn_id"] = 2
    assert outlet.tick(30).reason is BlockReason.RESUME_INVALIDATED
    outlet.ha.states[SWITCH].attributes["conn_id"] = 1
    outlet.tick(90)
    assert outlet.calls[-1] == STOP


def test_replug_during_late_start_reply_cancels_further_starts() -> None:
    outlet = Outlet()
    outlet.resume_to("ended")
    outlet.calls.clear()

    async def run() -> None:
        outlet.ha.services.gate.clear()
        pending = asyncio.create_task(outlet.control.step())
        await asyncio.sleep(0)
        assert outlet.calls == [START]
        outlet.adapter.observe_status("Available")
        publish(outlet.ha, "Preparing", None)
        outlet.ha.services.gate.set()
        await pending

    asyncio.run(run())
    outlet.tick(90)
    assert outlet.calls == [START]
    assert outlet.holds[-1] is None
