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


class Operation(StrEnum):
    """Intent behind a backend's existing start and stop controls."""

    ENABLE_CHARGING = "enable_charging"
    DISABLE_CHARGING = "disable_charging"
    START_TRANSACTION = "start_transaction"
    STOP_TRANSACTION = "stop_transaction"


class ChargingActivity(StrEnum):
    IDLE = "idle"
    CHARGING = "charging"
    DISCHARGING = "discharging"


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
    reportable_activity: frozenset[ChargingActivity] = frozenset()

    def __post_init__(self) -> None:
        if not isinstance(self.reportable_activity, frozenset) or any(
            not isinstance(item, ChargingActivity) for item in self.reportable_activity
        ):
            raise ValueError("Expected an immutable set of activity values")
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


class LimitUnit(StrEnum):
    MILLIAMPERE = "mA"
    WATT = "W"


class LimitMeaning(StrEnum):
    USER_MAXIMUM = "user_maximum"
    ACCEPTED_SETTING = "accepted_setting"
    REPORTED_MAXIMUM = "reported_maximum"


class LimitLifetime(StrEnum):
    UNKNOWN = "unknown"
    SESSION = "session"
    UNTIL_CHANGED = "until_changed"
    TIMED = "timed"


@dataclass(frozen=True, kw_only=True)
class ReportedLimit:
    """One source observation. It neither authorizes a write nor proves delivery."""

    target: Target
    value: int
    unit: LimitUnit
    meaning: LimitMeaning
    source: str
    lifetime: LimitLifetime = LimitLifetime.UNKNOWN
    observed_at: datetime | None = None
    expires_at: datetime | None = None
    session: Context | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.target, Target)
            or not isinstance(self.source, str)
            or not self.source.strip()
        ):
            raise ValueError("A limit requires a target and a source")
        if type(self.value) is not int or self.value < 0:
            raise ValueError("Expected non-negative whole mA or W")
        if (
            not isinstance(self.unit, LimitUnit)
            or not isinstance(self.meaning, LimitMeaning)
            or not isinstance(self.lifetime, LimitLifetime)
        ):
            raise ValueError("Invalid limit unit, meaning or lifetime")
        if self.lifetime is LimitLifetime.SESSION:
            if (
                not isinstance(self.session, Context)
                or self.session.target != self.target
                or self.session.session_id is None
            ):
                raise ValueError("Session limits require a matching transaction")
        elif self.session is not None:
            raise ValueError("Only a session limit may carry a session")
        if self.observed_at is not None:
            _aware(self.observed_at)
        if self.expires_at is not None:
            _aware(self.expires_at)
            if self.lifetime not in (LimitLifetime.TIMED, LimitLifetime.SESSION):
                raise ValueError("Only a timed or session limit may expire")
            if self.observed_at is not None and self.expires_at <= self.observed_at:
                raise ValueError("Limit already expired at observation")
        elif self.lifetime is LimitLifetime.TIMED:
            raise ValueError("Timed limits require an expiry")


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
    limits: tuple[ReportedLimit, ...] = ()
    charging_activity: ChargingActivity | None = None

    def __post_init__(self) -> None:
        _aware(self.observed_at)
        if self.charging_activity is not None and (
            self.context.target.outlet is None
            or not isinstance(self.charging_activity, ChargingActivity)
        ):
            raise ValueError("Expected an activity for one outlet")
        if not isinstance(self.limits, tuple):
            raise ValueError("Limits must be an immutable tuple")
        seen: set[tuple[Target, str, LimitUnit]] = set()
        for limit in self.limits:
            if not isinstance(limit, ReportedLimit):
                raise ValueError("Expected a reported limit")
            if limit.target not in (
                self.context.target,
                Target(self.context.target.station, None),
            ):
                raise ValueError("Limit belongs to a different target")
            if limit.session is not None and limit.session != self.context:
                raise ValueError("Limit belongs to a different session")
            key = (limit.target, limit.source, limit.unit)
            if key in seen:
                raise ValueError("Duplicate limit for one target, source and unit")
            seen.add(key)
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
