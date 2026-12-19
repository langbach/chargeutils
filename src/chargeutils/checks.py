"""Pure checks for adapters. A check alone cannot guarantee atomic dispatch."""

from datetime import datetime, timedelta
from enum import StrEnum

from .model import (
    Action,
    Budget,
    Capabilities,
    Command,
    DeclinedBudget,
    Outcome,
    Reason,
    Result,
    Snapshot,
    _aware,
)


def _outside(watts: int, caps: Capabilities) -> bool:
    if caps.power_step_w is not None and watts % caps.power_step_w:
        return True
    return (caps.min_power_w is not None and watts < caps.min_power_w) or (
        caps.max_power_w is not None and watts > caps.max_power_w
    )


def propose_limit(
    budget: Budget, state: Snapshot, *, now: datetime
) -> Command | DeclinedBudget:
    """Propose the exact watt limit only. Never infer start, stop or a phase change."""
    _aware(now)
    if state.context != budget.context:
        return DeclinedBudget(budget, Reason.STALE_CONTEXT)
    if now >= budget.expires_at:
        return DeclinedBudget(budget, Reason.EXPIRED)
    if Action.LIMIT not in state.capabilities.actions:
        return DeclinedBudget(budget, Reason.UNSUPPORTED)
    if not state.capabilities.guarded_send:
        return DeclinedBudget(budget, Reason.UNGUARDED)
    if not budget.watts or _outside(budget.watts, state.capabilities):
        return DeclinedBudget(budget, Reason.OUT_OF_RANGE)
    return Command(
        budget.context, budget.revision, Action.LIMIT, budget.expires_at, budget.watts
    )


def blocked_by(
    command: Command, current: Snapshot, *, latest_revision: int, now: datetime
) -> Reason | None:
    """Compare with authoritative state for this target and command stream."""
    _aware(now)
    if command.context != current.context:
        return Reason.STALE_CONTEXT
    if now >= command.expires_at:
        return Reason.EXPIRED
    if command.revision != latest_revision:
        return Reason.SUPERSEDED
    caps = current.capabilities
    if command.action not in caps.actions:
        return Reason.UNSUPPORTED
    if (
        command.action in (Action.START, Action.STOP)
        and current.context.target.outlet is None
    ):
        return Reason.UNSUPPORTED
    if not caps.guarded_send:
        return Reason.UNGUARDED
    if command.watts is not None and _outside(command.watts, caps):
        return Reason.OUT_OF_RANGE
    return None


class Evidence(StrEnum):
    WITHIN_LIMIT = "within_limit"
    ABOVE_LIMIT = "above_limit"
    UNKNOWN = "unknown"


def observe_limit(
    result: Result, sample: Snapshot | None, *, now: datetime, max_age: timedelta
) -> Evidence:
    """Classify a single power reading. This never proves causality."""
    _aware(now)
    if max_age <= timedelta(0):
        raise ValueError("A positive freshness window is required")
    command = result.command
    if (
        command.watts is None
        or result.outcome is not Outcome.ACCEPTED
        or result.sent_at is None
        or sample is None
        or sample.context != command.context
        or sample.power_w is None
        or not result.sent_at < sample.observed_at <= now < command.expires_at
        or now - sample.observed_at > max_age
    ):
        return Evidence.UNKNOWN
    if sample.power_w > command.watts:
        return Evidence.ABOVE_LIMIT
    return Evidence.WITHIN_LIMIT
