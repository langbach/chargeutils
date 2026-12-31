"""Keep one outlet at or below a ceiling, including pause and resume.

A client such as a load balancer or a price planner says how much the car may
draw. This module decides which charger operations that takes. The client never
sees transactions, profiles, units or restarts. See docs/control.md.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from .home_assistant import (
    Adapter,
    Handoff,
    MatterAdapter,
    Reading,
    StartEvidence,
    amps_to_watts,
)
from .model import Action


class ControlState(StrEnum):
    """What the outlet is doing about the client's ceiling."""

    RELEASED = "released"  # The client has set no ceiling. Nothing is sent.
    WAITING = "waiting"  # No car, or no session that a ceiling can apply to.
    APPLYING = "applying"  # A command is needed or its effect is not yet visible.
    FOLLOWING = "following"  # The charger has accepted the ceiling.
    HELD = "held"  # Paused by this control because the ceiling is too low.
    RESUMING = "resuming"  # Ending the hold. This may need a new transaction.
    OVERRIDDEN = "overridden"  # Someone else changed the limit. Hands off.
    BLOCKED = "blocked"  # Cannot continue alone. See ControlView.reason.


class BlockReason(StrEnum):
    NO_PERMISSION = "no_permission"
    UNSUPPORTED = "unsupported"
    LIMIT_REFUSED = "limit_refused"
    SESSION_DID_NOT_END = "session_did_not_end"
    START_REFUSED = "start_refused"
    START_UNKNOWN = "start_unknown"
    RESUME_INVALIDATED = "resume_invalidated"


@dataclass(frozen=True)
class Hold:
    """Proof that this control paused the car. The host stores it over a restart."""

    session_id: str | None
    generation: int | None
    since: datetime


@dataclass(frozen=True)
class ControlView:
    """Everything a client needs. Missing facts are None."""

    state: ControlState
    plugged: bool | None
    charging: bool | None
    ceiling_ma: int | None  # What the client asked for, per phase.
    applied_ma: int | None  # What the charger has accepted, per phase.
    maximum_ma: int | None  # Highest setting the outlet offers.
    reason: BlockReason | None = None


@dataclass(frozen=True)
class ControlSettings:
    minimum_ma: int = 6000  # Below this the car is held, never given less.
    resume_grace: timedelta = timedelta(seconds=15)
    end_timeout: timedelta = timedelta(seconds=60)
    start_retry: timedelta = timedelta(seconds=30)
    start_attempts: int = 3


@dataclass
class _Restart:
    """Retain the old range while the session number is unavailable."""

    before: Reading
    stopped_at: datetime
    attempts: int = 0
    retry_at: datetime | None = None


class OutletControl:
    """One client and one outlet. The host calls step() on changes and on a timer."""

    def __init__(
        self,
        adapter: Adapter,
        *,
        settings: ControlSettings | None = None,
        hold: Hold | None = None,
        on_hold: Callable[[Hold | None], None] | None = None,
    ) -> None:
        self._adapter = adapter
        self._matter = isinstance(adapter, MatterAdapter)
        self._settings = settings or ControlSettings()
        self._hold = hold
        self._on_hold = on_hold
        self._lock = asyncio.Lock()
        self._ceiling: int | None = None
        self._revision = 0
        self._reading = adapter.read()
        self._state = ControlState.RELEASED
        self._reason: BlockReason | None = None
        self._accepted: int | None = None
        self._pending: int | None = None
        self._pausing: Hold | None = None
        self._raised_at: datetime | None = None
        self._restart: _Restart | None = None
        self._needs_restart = False
        self._enabling = False

    def set_ceiling(self, milliamps: int | None) -> None:
        """Replace the per-phase ceiling. Zero holds. None releases control."""
        if milliamps is not None and (type(milliamps) is not int or milliamps < 0):
            raise ValueError("Expected a non-negative integer ceiling")
        if milliamps == self._ceiling and milliamps is not None:
            return
        self._revision += 1
        self._ceiling = milliamps
        if (
            self._reason is BlockReason.SESSION_DID_NOT_END
            and self._reading.snapshot.context.session_id is not None
        ):
            self._restart = None
            self._raised_at = None
        self._reason = None
        self._accepted = None
        if milliamps is None:
            self._drop_hold()
            self._state = ControlState.RELEASED
        else:
            self._state = ControlState.APPLYING
            if milliamps < self._settings.minimum_ma:
                self._raised_at = None
            if self._restart:
                self._restart.attempts = 0

    @property
    def view(self) -> ControlView:
        reading = self._reading
        maximum = self._restart.before if self._restart else reading
        return ControlView(
            self._state,
            reading.plugged,
            reading.snapshot.charging,
            self._ceiling,
            reading.applied_ma,
            maximum.maximum_ma,
            self._reason,
        )

    def _save(self, hold: Hold | None) -> None:
        if self._hold != hold:
            self._hold = hold
            if self._on_hold:
                self._on_hold(hold)

    def _drop_hold(self) -> None:
        self._save(None)
        self._pausing = None
        self._raised_at = None
        self._restart = None
        self._pending = None
        self._enabling = False

    def _block(self, reason: BlockReason) -> ControlState:
        self._reason = reason
        return ControlState.BLOCKED

    async def step(self) -> ControlView:
        """Read the outlet and send at most one command towards the ceiling."""
        async with self._lock:
            previous = self._reading
            reading = self._reading = self._adapter.read()
            session = reading.snapshot.context.session_id
            # A status gap breaks cable proof for a restart, but does not
            # undo an override in an identifiable OCPP transaction.
            changed = (
                session != previous.snapshot.context.session_id
                or reading.charger_generation != previous.charger_generation
            )
            hold = self._hold or self._pausing
            moved = reading.cable_epoch != previous.cable_epoch
            since = reading.plugged_since
            between_sessions = session is None and self._restart is not None
            evidence = self._adapter.start_evidence if self._restart else None
            if reading.plugged is False or (self._matter and moved):
                changed = True
                self._drop_hold()
            elif evidence in (StartEvidence.SESSION, StartEvidence.GAP):
                # The session may already have ended between two steps.
                self._drop_hold()
                self._reason = None
                if evidence is StartEvidence.GAP and session is None:
                    self._reason = BlockReason.START_UNKNOWN
            elif hold and (
                moved
                or hold.generation != reading.charger_generation
                or (since and since > hold.since)
                or (session != hold.session_id and not between_sessions)
            ):
                self._drop_hold()
            if changed:
                self._accepted = self._pending = None
                # Losing and recovering the generation is not a new car.
                keep_unknown = (
                    self._reason is BlockReason.START_UNKNOWN
                    and session is None
                    and reading.plugged is not False
                )
                if not self._restart and not keep_unknown:
                    self._reason = None
                self._state = ControlState.APPLYING
            elif self._state is ControlState.OVERRIDDEN:
                return self.view
            if (
                self._ceiling is not None
                and reading.plugged
                and (not self._adapter.yielding() or not self._adapter.allow_manual)
            ):
                self._state = self._block(BlockReason.NO_PERMISSION)
                return self.view
            revision = self._revision
            state = await self._advance(reading)
            if revision == self._revision:
                # Dispatch can discover a withdrawal while waiting for its lock.
                if state not in (ControlState.RELEASED, ControlState.WAITING):
                    if not self._adapter.allow_manual:
                        state = self._block(BlockReason.NO_PERMISSION)
                self._state = state
            else:
                self._reason = None
                if self._ceiling is None:
                    self._drop_hold()
            return self.view

    def _guard(self, reading: Reading) -> Callable[[Reading], bool]:
        revision = self._revision
        return lambda live: (
            revision == self._revision
            and live.snapshot.context == reading.snapshot.context
            and live.adjustable_current == reading.adjustable_current
            and live.adjustable_power == reading.adjustable_power
            and live.cable_epoch == reading.cable_epoch
            and live.applied_ma == reading.applied_ma
            and live.snapshot.charging == reading.snapshot.charging
            and live.snapshot.enabled == reading.snapshot.enabled
        )

    async def _advance(self, reading: Reading) -> ControlState:
        ceiling = self._ceiling
        if ceiling is None:
            return ControlState.RELEASED
        if self._reason in (BlockReason.NO_PERMISSION, BlockReason.UNSUPPORTED):
            self._reason = None
        if self._reason:
            return ControlState.BLOCKED
        if not reading.plugged:
            return ControlState.WAITING

        now = reading.read_at
        assert now is not None
        low = ceiling < self._settings.minimum_ma
        actual = reading.applied_ma
        if self._pausing and (
            reading.snapshot.enabled is False if self._matter else actual == 0
        ):
            self._save(self._pausing)
            self._pausing = None
        if self._pending is not None and self._pending == actual:
            if not self._matter and actual:
                # A later positive setting superseded an unconfirmed zero.
                self._pausing = None
            self._accepted = actual
            self._pending = None
        if self._accepted is not None and actual not in (None, self._accepted):
            self._drop_hold()
            return ControlState.OVERRIDDEN

        if self._restart:
            return await self._restart_step(reading, now, ceiling, low)
        if not self._matter and reading.snapshot.context.session_id is None:
            return ControlState.WAITING
        if reading.transaction_conflict or (
            low and not self._matter and reading.maximum_ma is None
        ):
            return self._block(BlockReason.UNSUPPORTED)
        if low:
            return await self._apply(reading, 0, now)

        target = reading.setting_ma(ceiling)
        if target is None or target < self._settings.minimum_ma:
            return self._block(BlockReason.UNSUPPORTED)
        if self._hold and not self._matter and reading.evse_suspended:
            if self._needs_restart or (
                self._raised_at is not None
                and now - self._raised_at >= self._settings.resume_grace
            ):
                result = await self._adapter.dispatch(
                    reading.snapshot.context,
                    action=Action.STOP,
                    resume_from=reading,
                    still_valid=self._guard(reading),
                )
                if result is Handoff.NOT_SENT:
                    return self._block(BlockReason.UNSUPPORTED)
                self._restart = _Restart(reading, now)
                return ControlState.RESUMING

        if actual != target or self._pending is not None:
            return await self._apply(reading, target, now)

        self._accepted = actual
        if self._hold:
            if self._matter and reading.snapshot.enabled is not True:
                if not self._enabling:
                    result = await self._adapter.dispatch(
                        reading.snapshot.context,
                        action=Action.START,
                        still_valid=self._guard(reading),
                    )
                    if result is Handoff.NOT_SENT:
                        return self._block(BlockReason.UNSUPPORTED)
                    if result is Handoff.UNKNOWN:
                        return self._block(BlockReason.START_REFUSED)
                    self._enabling = True
                return ControlState.RESUMING
            if reading.evse_suspended:
                if self._raised_at is None:
                    self._raised_at = now
                return ControlState.RESUMING
            self._drop_hold()
        return ControlState.FOLLOWING

    async def _apply(
        self, reading: Reading, target: int, now: datetime
    ) -> ControlState:
        snapshot = reading.snapshot
        disable = self._matter and target == 0
        if not target:
            paused = (
                snapshot.enabled is False and not self._enabling
                if disable
                else reading.applied_ma == 0 and self._pending is None
            )
            if paused:
                self._accepted = reading.applied_ma
                return ControlState.HELD if self._hold else ControlState.WAITING
        resuming = target > 0 and self._hold is not None
        waiting = ControlState.RESUMING if resuming else ControlState.APPLYING
        if self._pending == target or (disable and self._pausing):
            return waiting

        power = reading.adjustable_power is not None
        valid = self._guard(reading)
        result = await self._adapter.dispatch(
            snapshot.context,
            action=Action.STOP if disable else None,
            hold=not target and not disable,
            ma=target if target and not power else None,
            ceiling_w=amps_to_watts(target // 1000, phases=reading.phases)
            if target and power
            else None,
            still_valid=valid,
        )
        if result is Handoff.NOT_SENT:
            if disable:
                return self._block(BlockReason.UNSUPPORTED)
            if not valid(self._adapter.read()):
                return ControlState.APPLYING
        if result is not Handoff.HA_COMPLETED:
            return self._block(BlockReason.LIMIT_REFUSED)
        self._pending = None if disable else target
        if self._accepted != target:
            self._accepted = None
        if not target:
            self._enabling = False
            if disable or snapshot.charging:
                self._pausing = Hold(
                    snapshot.context.session_id, reading.charger_generation, now
                )
        elif self._hold or self._pausing:
            self._raised_at = now
        return waiting

    async def _restart_step(
        self, reading: Reading, now: datetime, ceiling: int, low: bool
    ) -> ControlState:
        restart = self._restart
        assert restart is not None
        context = reading.snapshot.context
        if context.session_id is not None or reading.transaction_conflict:
            # Enforce a lower ceiling even on the step that times out.
            state = ControlState.RESUMING
            actual = reading.applied_ma
            if actual is None:
                actual = restart.before.applied_ma
            if low and reading.maximum_ma:
                state = await self._apply(reading, 0, now)
            elif not low and max(actual or 0, self._pending or 0) > ceiling:
                lower = reading.setting_ma(ceiling)
                if lower is not None and lower >= self._settings.minimum_ma:
                    state = await self._apply(reading, lower, now)
            if now - restart.stopped_at >= self._settings.end_timeout:
                return self._block(BlockReason.SESSION_DID_NOT_END)
            return state
        if low:
            return ControlState.HELD
        if self._adapter.start_reserved or (
            restart.retry_at is not None and now < restart.retry_at
        ):
            return ControlState.RESUMING
        if restart.attempts >= self._settings.start_attempts:
            return self._block(BlockReason.START_REFUSED)
        before = restart.before
        target = before.setting_ma(ceiling)
        if target is None or target < self._settings.minimum_ma:
            return self._block(BlockReason.UNSUPPORTED)
        amps = target // 1000
        power = before.adjustable_power is not None

        def sent(_reading: Reading, _watts: int | None, at: datetime) -> None:
            restart.retry_at = at + self._settings.start_retry

        result = await self._adapter.dispatch(
            context,
            action=Action.START,
            limit_amps=None if power else amps,
            limit_watts=amps_to_watts(amps, phases=before.phases) if power else None,
            resume_from=before,
            still_valid=self._guard(reading),
            on_send=sent,
        )
        restart.attempts += 1
        if result is Handoff.NOT_SENT:
            if not self._adapter.owns_resume(before):
                self._drop_hold()
                if self._adapter.start_evidence is StartEvidence.SESSION:
                    return ControlState.WAITING
                return self._block(BlockReason.RESUME_INVALIDATED)
            restart.retry_at = now + self._settings.start_retry
            if restart.attempts >= self._settings.start_attempts:
                return self._block(BlockReason.START_REFUSED)
        else:
            self._needs_restart = True
        return ControlState.RESUMING
