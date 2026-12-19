"""One simulated outlet. All mutations run on one asyncio event loop."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from .checks import blocked_by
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


class Profile(StrEnum):
    OCPP = "ocpp"
    MATTER = "matter"


def utcnow() -> datetime:
    return datetime.now(UTC)


class Simulator:
    """Synthetic AC charger. Profiles describe example capabilities, not wire protocols."""

    def __init__(
        self,
        profile: Profile = Profile.OCPP,
        *,
        clock: Callable[[], datetime] = utcnow,
        reply_delay: float = 0,
        reply: Outcome = Outcome.ACCEPTED,
    ) -> None:
        reply = Outcome(reply)
        if reply_delay < 0 or reply is Outcome.NOT_SENT:
            raise ValueError("Invalid simulated response")
        self.profile = Profile(profile)
        self.clock = clock
        self.reply_delay = reply_delay
        self.reply = reply
        self.target = Target(f"sim-{profile}", "1")
        self._generation = 1
        self._enabled = True
        self._limit = 11040
        self._latest: dict[bool, int] = {}
        self._gate = asyncio.Event()
        self._gate.set()
        self._lock = asyncio.Lock()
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

    def pause(self) -> None:
        self._gate.clear()

    def resume(self) -> None:
        self._gate.set()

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

    def validate(self, command: Command) -> Reason | None:
        """Check eligibility without reserving a revision."""
        state = self._read()
        reason = blocked_by(
            command, state, latest_revision=command.revision, now=state.observed_at
        )
        if reason:
            return reason
        if self._latest.get(_power_stream(command), 0) >= command.revision:
            return Reason.SUPERSEDED
        return None

    async def apply(self, command: Command) -> Result:
        """Register intent before waiting. Serialize the final check and simulated send."""
        reason = self.validate(command)
        if reason:
            return Result(command, Outcome.NOT_SENT, reason=reason)
        stream = _power_stream(command)
        self._latest[stream] = command.revision
        async with self._lock:
            await self._gate.wait()
            state = self._read()
            reason = blocked_by(
                command,
                state,
                latest_revision=self._latest.get(stream, 0),
                now=state.observed_at,
            )
            if reason:
                return Result(command, Outcome.NOT_SENT, reason=reason)
            self.sent.append(command)
            reply = self.reply
            if reply is not Outcome.REJECTED:
                self._execute(command)
            await asyncio.sleep(self.reply_delay)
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
