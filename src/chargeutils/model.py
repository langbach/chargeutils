"""Values exchanged at the boundary between a controller and its clients."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum


def _aware(value: datetime) -> None:
    if value.utcoffset() is None:
        raise ValueError("A timestamp must include a UTC offset")


def _positive(value: int) -> None:
    if type(value) is not int or value <= 0:
        raise ValueError("Expected a positive integer")


@dataclass(frozen=True)
class Target:
    station: str
    outlet: str | None  # None explicitly targets the entire station.

    def __post_init__(self) -> None:
        if not self.station.strip() or (
            self.outlet is not None and not self.outlet.strip()
        ):
            raise ValueError("Target identifiers cannot be blank")


@dataclass(frozen=True)
class Context:
    target: Target
    epoch: str  # Opaque generation, including idle periods and reconnects.
    session_id: str | None = None

    def __post_init__(self) -> None:
        if not self.epoch.strip():
            raise ValueError("An epoch is required")
        if self.session_id is not None and (
            not self.session_id.strip() or self.target.outlet is None
        ):
            raise ValueError("Sessions belong to a specific outlet")


class Action(StrEnum):
    START = "start"
    STOP = "stop"
    LIMIT = "limit"
    CLEAR = "clear"


@dataclass(frozen=True)
class Capabilities:
    actions: frozenset[Action] = frozenset()
    guarded_send: bool = False
    min_power_w: int | None = None
    max_power_w: int | None = None
    power_step_w: int | None = None

    def __post_init__(self) -> None:
        for value in (self.min_power_w, self.max_power_w, self.power_step_w):
            if value is not None:
                _positive(value)
        if (
            self.min_power_w
            and self.max_power_w
            and self.min_power_w > self.max_power_w
        ):
            raise ValueError("Inverted power range")


class CurrentLimitKind(StrEnum):
    """What the reported value represents, independent of write access."""

    USER_MAXIMUM = "user_maximum"
    ACCEPTED_SESSION_LIMIT = "accepted_session_limit"


@dataclass(frozen=True)
class Snapshot:
    context: Context
    capabilities: Capabilities
    observed_at: datetime
    connected: bool | None = None
    enabled: bool | None = None
    charging: bool | None = None
    power_w: int | None = None
    current_limit_ma: int | None = None
    current_limit_kind: CurrentLimitKind | None = None

    def __post_init__(self) -> None:
        _aware(self.observed_at)
        if self.current_limit_kind is not None:
            if not isinstance(self.current_limit_kind, CurrentLimitKind):
                raise ValueError("Unknown current limit kind")
            if self.current_limit_ma is None:
                raise ValueError("A current limit kind needs a value")
            if (
                self.current_limit_kind is CurrentLimitKind.ACCEPTED_SESSION_LIMIT
                and self.context.session_id is None
            ):
                raise ValueError("An accepted session limit needs a session")
        if self.current_limit_ma is not None and (
            type(self.current_limit_ma) is not int or self.current_limit_ma < 0
        ):
            raise ValueError("Expected non-negative whole milliamps")


@dataclass(frozen=True)
class Budget:
    """A ceiling on imported power for one context, valid until an exclusive deadline."""

    context: Context
    revision: int
    watts: int
    expires_at: datetime

    def __post_init__(self) -> None:
        _aware(self.expires_at)
        _positive(self.revision)
        if type(self.watts) is not int or self.watts < 0:
            raise ValueError("A budget must contain non-negative whole watts")


@dataclass(frozen=True)
class Command:
    context: Context
    revision: int
    action: Action
    expires_at: datetime
    watts: int | None = None

    def __post_init__(self) -> None:
        _aware(self.expires_at)
        _positive(self.revision)
        if not isinstance(self.action, Action):
            raise ValueError("An explicit Action is required")
        if self.action is Action.LIMIT:
            if self.watts is None:
                raise ValueError("A limit requires watts")
            _positive(self.watts)
        elif self.watts is not None:
            raise ValueError("Only a limit accepts watts")


class Reason(StrEnum):
    STALE_CONTEXT = "stale_context"
    EXPIRED = "expired"
    SUPERSEDED = "superseded"
    UNSUPPORTED = "unsupported"
    OUT_OF_RANGE = "out_of_range"
    UNGUARDED = "unguarded"


class Outcome(StrEnum):
    NOT_SENT = "not_sent"
    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Result:
    command: Command
    outcome: Outcome
    sent_at: datetime | None = None
    reason: Reason | None = None

    def __post_init__(self) -> None:
        if self.outcome is Outcome.NOT_SENT:
            if self.sent_at is not None or self.reason is None:
                raise ValueError("An unsent command needs a reason and no send time")
        elif self.sent_at is None or self.reason is not None:
            raise ValueError("A transmitted command needs its send time")
        else:
            _aware(self.sent_at)


@dataclass(frozen=True)
class DeclinedBudget:
    """A proposal the controller cannot implement, before any command exists."""

    budget: Budget
    reason: Reason
