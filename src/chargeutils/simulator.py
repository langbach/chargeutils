"""One simulated outlet. All mutations run on one asyncio event loop."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from uuid import uuid4

from .checks import blocked_by
from .directional import (
    ChargingActivity,
    DirectionCapabilities,
    EnergyDirection,
    OutletPower,
    PowerCapabilities,
    PowerEnvelope,
    PowerProfile,
    PowerRequest,
)
from .model import (
    Action,
    Capabilities,
    Command,
    Context,
    Outcome,
    Reason,
    Result,
    Snapshot,
    Target,
)
from .trace import Trace, TraceLog


class Profile(StrEnum):
    OCPP = "ocpp"
    MATTER = "matter"


def utcnow() -> datetime:
    return datetime.now(UTC)


class _Dispatch:
    """Single-loop transport controls shared by simulated outlets."""

    def __init__(
        self, clock: Callable[[], datetime], reply_delay: float, reply: Outcome
    ) -> None:
        reply = Outcome(reply)
        if reply_delay < 0 or reply is Outcome.NOT_SENT:
            raise ValueError("Invalid simulated response")
        self.traces = TraceLog()
        self.caller = "api"
        self.clock = clock
        self.reply_delay = reply_delay
        self.reply = reply
        self._gate = asyncio.Event()
        self._gate.set()
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def _dispatch(self) -> AsyncIterator[None]:
        async with self._lock:
            await self._gate.wait()
            yield

    def pause(self) -> None:
        self._gate.clear()

    def resume(self) -> None:
        self._gate.set()


class Simulator(_Dispatch):
    """Synthetic AC charger with example capability profiles."""

    def __init__(
        self,
        profile: Profile = Profile.OCPP,
        *,
        clock: Callable[[], datetime] = utcnow,
        reply_delay: float = 0,
        reply: Outcome = Outcome.ACCEPTED,
    ) -> None:
        super().__init__(clock, reply_delay, reply)
        self.profile = Profile(profile)
        self.target = Target(f"sim-{profile}", "1")
        self._generation = 1
        self._enabled = True
        self._limit = 11040
        self._latest: dict[bool, int] = {}
        self.sent: list[Command] = []

    @property
    def context(self) -> Context:
        return Context(
            self.target, str(self._generation), "42" if self._enabled else None
        )

    def change_session(self) -> None:
        """Simulate a reconnect with a reused transaction ID."""
        self._generation += 1
        self._latest.clear()
        self._limit = 11040
        self._enabled = True

    def _read(self) -> Snapshot:
        return Snapshot(
            self.context,
            Capabilities(
                frozenset(Action),
                True,
                4140,
                11040,
                690 if self.profile is Profile.MATTER else 1,
            ),
            self.clock(),
            connected=True,
            enabled=self._enabled,
            charging=self._enabled,
            power_w=self._limit if self._enabled else 0,
            current_limit_ma=self._limit // 690 * 1000
            if self.profile is Profile.MATTER
            else None,
        )

    async def snapshot(self, target: Target) -> Snapshot:
        if target != self.target:
            raise ValueError("Unknown simulated outlet")
        return self._read()

    def validate(
        self, command: Command, *, _trace: Trace | None = None
    ) -> Reason | None:
        """Check eligibility without reserving a revision."""
        state = self._read()
        if _trace:
            caps = state.capabilities
            _trace.snapshot(
                state,
                profile=self.profile,
                min_w=caps.min_power_w,
                max_w=caps.max_power_w,
                step_w=caps.power_step_w,
            )
        reason = blocked_by(
            command, state, latest_revision=command.revision, now=state.observed_at
        )
        if reason:
            return reason
        if self._latest.get(_power_stream(command), 0) >= command.revision:
            return Reason.SUPERSEDED
        return None

    async def apply(self, command: Command) -> Result:
        """Register intent, then serialize the final check and simulated send."""
        trace = Trace(self.traces, "simulator")
        trace.receive(caller=self.caller, command=command)
        with trace.abort_on_error():
            return await self._apply(command, trace)

    async def _apply(self, command: Command, trace: Trace) -> Result:
        reason = self.validate(command, _trace=trace)
        if reason:
            trace.refuse(reason)
            trace.finish(Outcome.NOT_SENT)
            return Result(command, Outcome.NOT_SENT, reason=reason)
        stream = _power_stream(command)
        self._latest[stream] = command.revision
        async with self._dispatch():
            state = self._read()
            latest = self._latest.get(stream, 0)
            trace.snapshot(state, latest_revision=latest)
            reason = blocked_by(
                command,
                state,
                latest_revision=latest,
                now=state.observed_at,
            )
            if reason:
                trace.refuse(reason)
                trace.finish(Outcome.NOT_SENT)
                return Result(command, Outcome.NOT_SENT, reason=reason)
            self.sent.append(command)
            trace.step(
                "call",
                action=command.action,
                watts=command.watts,
                sent_at=state.observed_at,
            )
            reply = self.reply
            if reply is not Outcome.REJECTED:
                self._execute(command)
            await asyncio.sleep(self.reply_delay)
            trace.step("answer", result=reply)
            trace.finish(reply)
            return Result(command, reply, sent_at=state.observed_at)

    def _execute(self, command: Command) -> None:
        if command.action is Action.CLEAR:
            self._limit = 11040
        elif command.watts is not None:
            self._limit = command.watts
        else:
            enable = command.action is Action.START
            if enable != self._enabled:
                self._generation += 1
                self._latest.clear()
                self._enabled = enable
                self._limit = 11040


def _power_stream(command: Command) -> bool:
    return command.action in (Action.LIMIT, Action.CLEAR)


async def replay(sim: Simulator, *, reconnect: bool = False) -> tuple[Result, Result]:
    """Reproduce two competing decisions while dispatch is paused."""
    sim.pause()
    deadline = sim.clock() + timedelta(minutes=1)
    first = Command(sim.context, 1, Action.LIMIT, deadline, 11040)
    older = asyncio.create_task(sim.apply(first))
    await asyncio.sleep(0)
    if reconnect:
        sim.change_session()
    second = Command(sim.context, 2, Action.LIMIT, deadline, 6900)
    newer = asyncio.create_task(sim.apply(second))
    await asyncio.sleep(0)
    sim.resume()
    return await older, await newer


@dataclass(frozen=True)
class PowerResult:
    request: PowerRequest
    outcome: Outcome
    sent_at: datetime | None = None
    reason: Reason | None = None


def _capabilities(minimum: int, maximum: int, step: int) -> DirectionCapabilities:
    return DirectionCapabilities(
        actions=frozenset({Action.START, Action.LIMIT, Action.STOP}),
        guarded_send=True,
        bounded_start=True,
        min_power_w=minimum,
        max_power_w=maximum,
        power_step_w=step,
    )


_CLOSED = PowerEnvelope(max_charge_w=0, max_discharge_w=0)
_CHARGE_ONLY = PowerCapabilities()


class DirectionalSimulator(_Dispatch):
    """One synthetic bidirectional outlet. Each send consumes a revision."""

    def __init__(
        self,
        *,
        capabilities: PowerCapabilities = _CHARGE_ONLY,
        home_demand_w: int = 0,
        clock: Callable[[], datetime] = utcnow,
        reply_delay: float = 0,
        reply: Outcome = Outcome.ACCEPTED,
    ) -> None:
        super().__init__(clock, reply_delay, reply)
        self.target = Target("sim-bidirectional", "1")
        self.sent: list[PowerRequest] = []
        self._epoch = uuid4().hex
        self._revision = 1
        self._power = 0
        self._envelope = _CLOSED
        self._permission: EnergyDirection | None = None
        self._latest = 0
        self._capabilities = capabilities
        self._home_demand_w = home_demand_w
        self.read()  # Validate the initial assessment.

    @property
    def grid_w(self) -> int:
        """Simulated connection point. Negative means export."""
        return self._home_demand_w + self._power

    def configure(
        self,
        envelope: PowerEnvelope,
        *,
        start_allowed: EnergyDirection | None = None,
        capabilities: PowerCapabilities | None = None,
        home_demand_w: int | None = None,
    ) -> None:
        """Replace policy atomically. Changing limits never actuates the outlet."""
        if not isinstance(envelope, PowerEnvelope) or (
            start_allowed is not None and not isinstance(start_allowed, EnergyDirection)
        ):
            raise ValueError("Invalid directional policy")
        caps = self._capabilities if capabilities is None else capabilities
        demand = self._home_demand_w if home_demand_w is None else home_demand_w
        if (
            not isinstance(caps, PowerCapabilities)
            or type(demand) is not int
            or demand < 0
        ):
            raise ValueError("Invalid simulation settings")
        if self._power and (
            caps != self._capabilities or demand != self._home_demand_w
        ):
            raise ValueError("Stop before changing the simulated installation or load")
        if (
            caps.effective is PowerProfile.G2V
            and start_allowed is EnergyDirection.DISCHARGE
        ):
            raise ValueError("Charging-only profile")
        self._capabilities = caps
        self._home_demand_w = demand
        self._revision += 1
        self._envelope = envelope
        self._permission = start_allowed if not self._power else None

    def change_session(self) -> None:
        """Reconnect idle, without inheriting limits or permission."""
        self._epoch = uuid4().hex
        self._power = 0
        self.configure(_CLOSED)

    def read(self) -> OutletPower:
        now = self.clock()
        activity = ChargingActivity.IDLE
        if self._power > 0:
            activity = ChargingActivity.CHARGING
        elif self._power < 0:
            activity = ChargingActivity.DISCHARGING
        epoch = self._epoch
        return OutletPower(
            snapshot=Snapshot(
                Context(self.target, epoch, epoch if self._power else None),
                Capabilities(reportable_activity=frozenset(ChargingActivity)),
                now,
                connected=True,
                enabled=bool(self._power),
                charging=self._power > 0,
                power_w=self._power,
                charging_activity=activity,
            ),
            charge=_capabilities(1400, 11000, 100),
            capabilities=self._capabilities,
            home_demand_w=self._home_demand_w,
            discharge=None
            if self._capabilities.effective is PowerProfile.G2V
            else _capabilities(400, 5000, 200),
            start_allowed=self._permission,
            envelope=self._envelope,
            revision=self._revision,
            expires_at=now.astimezone(UTC) + timedelta(seconds=60),
        )

    def validate(
        self, request: PowerRequest, *, _trace: Trace | None = None
    ) -> Reason | None:
        state = self.read()
        if _trace:
            _trace.snapshot(
                state.snapshot,
                revision=state.revision,
                start_allowed=state.start_allowed,
                max_charge_w=state.envelope.max_charge_w,
                max_discharge_w=state.envelope.max_discharge_w,
            )
        return self._check(request, state)

    @staticmethod
    def _check(request: PowerRequest, state: OutletPower) -> Reason | None:
        return request.blocked_by(
            state, now=state.snapshot.observed_at, max_age=timedelta(seconds=10)
        )

    async def apply(self, request: PowerRequest) -> PowerResult:
        trace = Trace(self.traces, "simulator")
        trace.receive(caller=self.caller, command=request)
        with trace.abort_on_error():
            return await self._apply(request, trace)

    async def _apply(self, request: PowerRequest, trace: Trace) -> PowerResult:
        reason = self.validate(request, _trace=trace)
        if reason:
            trace.refuse(reason)
            trace.finish(Outcome.NOT_SENT)
            return PowerResult(request, Outcome.NOT_SENT, reason=reason)
        self._latest += 1
        ticket = self._latest
        async with self._dispatch():
            state = self.read()
            trace.snapshot(state.snapshot, revision=state.revision)
            now = state.snapshot.observed_at
            reason = self._check(request, state)
            if reason or ticket != self._latest:
                reason = reason or Reason.SUPERSEDED
                trace.refuse(reason)
                trace.finish(Outcome.NOT_SENT)
                return PowerResult(request, Outcome.NOT_SENT, reason=reason)
            self.sent.append(request)
            trace.step(
                "call",
                action=request.requested_action,
                direction=request.direction,
                watts=request.target_w,
                sent_at=now,
            )
            self._revision += 1
            self._permission = None
            reply = self.reply
            if reply is not Outcome.REJECTED:
                if request.requested_action in (Action.START, Action.STOP):
                    self._epoch = uuid4().hex
                magnitude = request.target_w or 0
                self._power = (
                    magnitude
                    if request.direction is EnergyDirection.CHARGE
                    else -magnitude
                )
            await asyncio.sleep(self.reply_delay)
            trace.step("answer", result=reply)
            trace.finish(reply)
            return PowerResult(request, reply, sent_at=now)
