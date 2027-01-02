"""In-process Home Assistant adapters. No HA imports or automatic registration."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal, DecimalException
from enum import StrEnum
from typing import Protocol
from uuid import uuid4

from .model import (
    Action,
    Capabilities,
    Command,
    Context,
    CurrentLimitKind,
    LimitLifetime,
    LimitMeaning,
    LimitUnit,
    Operation,
    Outcome,
    Reason,
    ReportedLimit,
    Result,
    Snapshot,
    Target,
)
from .sources import (
    DEFAULT_MAX_AGE,
    DEFAULT_PHASE_VALUES,
    ENTITY_CONTROLS,
    SOURCES,
    mapping_errors,
)

_LOGGER = logging.getLogger(__name__)

# Identical reports advance last_reported without a state change.
REPORT_POLL_SECONDS = 1


class State(Protocol):
    @property
    def state(self) -> str: ...
    @property
    def attributes(self) -> Mapping[str, object]: ...
    @property
    def last_changed(self) -> datetime: ...


class States(Protocol):
    def get(self, entity_id: str, /) -> State | None: ...


class Services(Protocol):
    async def async_call(
        self, domain: str, service: str, data: dict[str, object], /, *, blocking: bool
    ) -> object: ...


class HomeAssistant(Protocol):
    @property
    def states(self) -> States: ...
    @property
    def services(self) -> Services: ...


def _entity(entity: str, *domains: str) -> None:
    if (
        not re.fullmatch(r"[a-z_]+\.[a-z0-9_]+", entity)
        or entity.split(".")[0] not in domains
    ):
        raise ValueError(f"Expected a single {' or '.join(domains)} entity")


def _value(state: State | None) -> str | None:
    if state is None or state.state in ("unknown", "unavailable", ""):
        return None
    return state.state


def _available(state: State | None) -> bool:
    """An available number is unknown until its first limit has been accepted."""
    return (
        state is not None
        and state.state not in ("unavailable", "")
        and not state.attributes.get("restored")
    )


def _flag(state: State | None) -> bool | None:
    return {"on": True, "off": False}.get(_value(state) or "")


def _scaled(value: object, factor: int) -> int | None:
    if not isinstance(value, (str, int, float)) or isinstance(value, bool):
        return None
    try:
        n = Decimal(str(value))
        if (
            not n.is_finite()
            or n.adjusted() > 9
            or len(n.as_tuple().digits) > 20
            or (n != 0 and n.adjusted() < -3)
        ):
            return None
        scaled = n * factor
        return int(scaled) if scaled == scaled.to_integral_value() else None
    except DecimalException:
        return None


def _measured(value: str, factor: int) -> int | None:
    """Round a meter reading up to a whole unit, so it never hides an overdraw.

    Setpoints and limits use _scaled and stay exact. Summed phases carry binary
    floating point noise, so digits below a millionth of a unit are dropped.
    """
    try:
        n = Decimal(value)
        if not n.is_finite() or n.adjusted() > 9 or len(n.as_tuple().digits) > 20:
            return None
        scaled = (n * factor).quantize(Decimal("1e-6"))
        return int(scaled.to_integral_value(rounding=ROUND_CEILING))
    except DecimalException:
        return None


NOMINAL_VOLTS = 230


class ProfileType(StrEnum):
    """Charging rate unit accepted by the target charger profile."""

    WATTS = "W"
    AMPS = "A"


class ProfilePurpose(StrEnum):
    """OCPP charging profile purpose. Only TxProfile targets a single session."""

    TX_PROFILE = "TxProfile"
    TX_DEFAULT_PROFILE = "TxDefaultProfile"
    CHARGE_POINT_MAX_PROFILE = "ChargePointMaxProfile"


@dataclass(frozen=True)
class CurrentRange:
    minimum_ma: int
    maximum_ma: int
    step_ma: int
    unit: str

    def permits(self, ma: int) -> bool:
        return (
            type(ma) is int
            and ma > 0
            and self.minimum_ma <= ma <= self.maximum_ma
            and (ma - self.minimum_ma) % self.step_ma == 0
        )


@dataclass(frozen=True)
class PowerRange:
    minimum_w: int
    maximum_w: int
    step_w: int
    unit: str = "W"

    def permits(self, watts: int) -> bool:
        return (
            type(watts) is int
            and watts > 0
            and self.minimum_w <= watts <= self.maximum_w
            and (watts - self.minimum_w) % self.step_w == 0
        )


@dataclass(frozen=True)
class SessionWatts:
    """Explicit local bounds and independent outlet check for ocpp.set_session_limit."""

    minimum_w: int
    maximum_w: int
    matches: Callable[[str, int], bool]

    def __post_init__(self) -> None:
        if (
            type(self.minimum_w) is not int
            or type(self.maximum_w) is not int
            or not 0 < self.minimum_w <= self.maximum_w
            or not callable(self.matches)
        ):
            raise ValueError("Expected positive local watt bounds and an outlet check")


def amps_to_watts(amps: int, *, phases: int | None) -> int | None:
    """Convert whole amperes to watts (W = A * phases * 230). Refuses unknown phases."""
    if (
        type(amps) is not int
        or amps <= 0
        or type(phases) is not int
        or phases not in (1, 3)
    ):
        return None
    return amps * phases * NOMINAL_VOLTS


def watt_limit_for_ceiling(
    ceiling_w: int,
    *,
    phases: int | None,
    power_range: PowerRange | None = None,
) -> int | None:
    """Highest whole-amp watt limit (W = A * phases * 230) that never exceeds ceiling_w."""
    if (
        type(ceiling_w) is not int
        or ceiling_w <= 0
        or type(phases) is not int
        or phases not in (1, 3)
    ):
        return None
    amp_step = phases * NOMINAL_VOLTS
    watts = (ceiling_w // amp_step) * amp_step
    if watts <= 0:
        return None
    if power_range is None:
        return watts
    if ceiling_w > power_range.maximum_w:
        return None
    if power_range.step_w <= 0:
        return None
    # Descend the charger's supported steps. Remainders modulo one amp
    # repeat within amp_step checks even for a very large power range.
    watts -= (watts - power_range.minimum_w) % power_range.step_w
    for _ in range(amp_step):
        if watts < power_range.minimum_w or watts <= 0:
            return None
        if watts % amp_step == 0:
            return watts
        watts -= power_range.step_w
    return None


def _range(state: State | None) -> CurrentRange | None:
    if state is None or not _available(state):
        return None
    attrs = state.attributes
    unit = str(attrs.get("unit_of_measurement"))
    if unit not in ("A", "mA"):
        return None
    low, high, step = (
        _scaled(attrs.get(key), 1000 if unit == "A" else 1)
        for key in ("min", "max", "step")
    )
    if (
        low is None
        or high is None
        or step is None
        or low < 0
        or high <= low
        or step <= 0
    ):
        return None
    return CurrentRange(low, high, step, unit)


def _power_range(state: State | None) -> PowerRange | None:
    if state is None or not _available(state):
        return None
    attrs = state.attributes
    if attrs.get("unit_of_measurement") != "W":
        return None
    low, high, step = (_scaled(attrs.get(key), 1) for key in ("min", "max", "step"))
    if (
        low is None
        or high is None
        or step is None
        or low < 0
        or high <= low
        or step <= 0
    ):
        return None
    return PowerRange(low, high, step, "W")


_SOURCE_KEYS = ("source_timestamp", "measured_at")


def _has_source_time(state: State) -> bool:
    return any(key in state.attributes for key in _SOURCE_KEYS)


def _source_time(state: State | None) -> datetime | None:
    """Accept either spelling, but require all supplied timestamps to agree."""
    if state is None:
        return None
    stamp = None
    for key in _SOURCE_KEYS:
        if key not in state.attributes:
            continue
        source = state.attributes[key]
        if not isinstance(source, str):
            return None
        try:
            candidate = datetime.fromisoformat(source)
        except ValueError:
            return None
        if candidate.utcoffset() is None or (stamp is not None and candidate != stamp):
            return None
        stamp = candidate
    return stamp


def _changed_at(state: State | None) -> datetime | None:
    """Only for values carried by the state itself, never a confirmed_* attribute."""
    if state is None or _value(state) is None or _has_source_time(state):
        return None
    changed = state.last_changed
    return changed if changed.utcoffset() is not None else None


def _state_updated_at(state: State | None) -> datetime | None:
    if state is None:
        return None
    if _has_source_time(state) and _source_time(state) is None:
        return None
    updated = getattr(state, "last_updated", None)
    if isinstance(updated, datetime) and updated.utcoffset() is not None:
        return updated
    changed = getattr(state, "last_changed", None)
    if isinstance(changed, datetime) and changed.utcoffset() is not None:
        return changed
    return None


def _declared_profile(state: State | None) -> tuple[ProfileType | None, bool]:
    """Return (profile_type, declared). Unknown or contradictory values give (None, True)."""
    if state is None or state.state == "unavailable":
        return None, False
    attrs = state.attributes
    raw_values = [
        attrs[key]
        for key in ("charging_rate_unit", "profile_type")
        if key in attrs and attrs[key] is not None
    ]
    if not raw_values:
        return None, False
    parsed: set[ProfileType] = set()
    for raw in raw_values:
        if not isinstance(raw, str):
            return None, True
        try:
            parsed.add(ProfileType(raw))
        except ValueError:
            return None, True
    if len(parsed) != 1:
        return None, True
    return next(iter(parsed)), True


def _resolve_profile(
    configured: ProfileType | None, *states: State | None
) -> tuple[ProfileType | None, bool]:
    """Combine configured and entity-declared profile types.

    Returns (effective_profile, has_conflict_or_unknown).
    """
    candidates: set[ProfileType] = set()
    if configured is not None:
        candidates.add(configured)
    for state in states:
        declared_profile, declared = _declared_profile(state)
        if declared:
            if declared_profile is None:
                return None, True
            candidates.add(declared_profile)
    if len(candidates) > 1:
        return None, True
    if len(candidates) == 1:
        return next(iter(candidates)), False
    return None, False


def _invalid_purpose(state: State | None, *, required: bool = False) -> bool:
    """Reject conflicting aliases and require explicit TxProfile for OCPP watts."""
    if state is None or not _available(state):
        return required
    purposes = [
        state.attributes[key]
        for key in ("charging_profile_purpose", "profile_purpose")
        if key in state.attributes
    ]
    return (required and not purposes) or any(
        value != ProfilePurpose.TX_PROFILE for value in purposes
    )


class Handoff(StrEnum):
    NOT_SENT = "not_sent"
    HA_COMPLETED = "ha_completed"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Reading:
    snapshot: Snapshot
    adjustable_current: CurrentRange | None
    reported_power_w: int | None
    adjustable_power: PowerRange | None = None
    confirmed_power_limit_w: int | None = None
    profile_type: ProfileType | None = None
    charger_generation: int | None = None
    limit_source_at: datetime | None = None
    status_source_at: datetime | None = None
    power_source_at: datetime | None = None
    limit_updated_at: datetime | None = None
    status_updated_at: datetime | None = None
    read_at: datetime | None = None
    limit_changed_at: datetime | None = None
    status_changed_at: datetime | None = None
    transaction_at: datetime | None = None
    transaction_conflict: bool = False
    connection_epoch: str | None = None


def _utcnow() -> datetime:
    return datetime.now(UTC)


class HASnapshot(Snapshot):
    """Composite read. Only Reading can date the individual fields."""

    @classmethod
    def operation_for(cls, action: Action) -> Operation:
        raise ValueError("This adapter has no switch operations")


class OcppSnapshot(HASnapshot):
    """OCPP controls the lifetime of a transaction."""

    @classmethod
    def operation_for(cls, action: Action) -> Operation:
        if action is Action.START:
            return Operation.START_TRANSACTION
        if action is Action.STOP:
            return Operation.STOP_TRANSACTION
        raise ValueError("Expected start or stop")


class PermissionSnapshot(HASnapshot):
    """A switch controls permission to charge, independently of demand."""

    @classmethod
    def operation_for(cls, action: Action) -> Operation:
        if action is Action.START:
            return Operation.ENABLE_CHARGING
        if action is Action.STOP:
            return Operation.DISABLE_CHARGING
        raise ValueError("Expected start or stop")


class MatterSnapshot(PermissionSnapshot):
    """Matter EVSE supply permission."""


@dataclass(frozen=True)
class LimitSensor:
    """Explicit read-only binding to a maximum, never to measured consumption."""

    entity_id: str
    target: Target

    def __post_init__(self) -> None:
        _entity(self.entity_id, "sensor")


def _limit_time(state: State, now: datetime) -> datetime | None:
    stamp = _source_time(state)
    return stamp if stamp is not None and stamp <= now else None


def _sensor_limit(
    binding: LimitSensor, state: State | None, now: datetime
) -> ReportedLimit | None:
    if state is None or state.attributes.get("restored"):
        return None
    unit = state.attributes.get("unit_of_measurement")
    if unit not in ("A", "mA", "kW", "W"):
        return None
    return _maximum(binding.target, binding.entity_id, state, unit, now)


def _maximum(
    target: Target, source: str, state: State, unit: object, now: datetime
) -> ReportedLimit | None:
    value = _scaled(_value(state), 1000 if unit in ("A", "kW") else 1)
    if value is None or value < 0:
        return None
    return ReportedLimit(
        target=target,
        value=value,
        unit=LimitUnit.WATT if unit in ("W", "kW") else LimitUnit.MILLIAMPERE,
        meaning=LimitMeaning.REPORTED_MAXIMUM,
        source=source,
        observed_at=_limit_time(state, now),
    )


@dataclass(frozen=True)
class EntityContext(Context):
    """The outlet epoch plus the phase count used to convert a watt ceiling."""

    active_phases: int | None = None


@dataclass(frozen=True)
class EntityReading(Reading):
    """Display values for the single mapped limit, in its original scope."""

    reported_limit_w: float | None = None
    reported_energy_kwh: float | None = None
    watts_per_amp: int | None = None
    control_enabled: bool | None = None
    control_ma: int | None = None
    phase_setting: int | None = None
    phase_updated_at: datetime | None = None
    refresh_at: datetime | None = None
    phase_count_unconfirmed: bool = False
    phase_control_state: str | None = None

    @property
    def active_phases(self) -> int | None:
        context = self.snapshot.context
        return context.active_phases if isinstance(context, EntityContext) else None

    @property
    def reported_limit_ma(self) -> int | None:
        for limit in self.snapshot.limits:
            if limit.unit is LimitUnit.MILLIAMPERE:
                return limit.value
        return None


def _status_flag(state: State | None, active: frozenset[str]) -> bool | None:
    if not active:
        return _flag(state)
    value = _value(state)
    return value in active if value is not None else None


def _energy_kwh(state: State | None) -> float | None:
    if state is None or _value(state) is None:
        return None
    unit = state.attributes.get("unit_of_measurement")
    if unit not in ("Wh", "kWh"):
        return None
    try:
        value = Decimal(state.state)
        if value.is_finite() and value.adjusted() <= 9:
            return float(value / 1000 if unit == "Wh" else value)
    except DecimalException:
        pass
    return None


@dataclass(frozen=True)
class _EntityHost:
    """State-only bindings have no access to the service registry."""

    states: States
    services: Services | None


class Adapter:
    """Bind one outlet. Only explicitly enabled, human-initiated requests can write."""

    snapshot_type = HASnapshot

    def __init__(
        self,
        hass: HomeAssistant | _EntityHost,
        target: Target,
        *,
        current: str | None,
        switch: str | None,
        allow_manual: bool,
        power: str | None,
        limit_sensors: tuple[LimitSensor, ...] = (),
        manual_guard: str | None = None,
        power_limit: str | None = None,
        phases: int | None = None,
        profile_type: ProfileType | str | None = None,
        power_limit_required: bool = False,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        if target.outlet is None:
            raise ValueError("An explicit outlet is required")
        if current is not None:
            _entity(current, "sensor", "number")
        if power_limit is not None:
            _entity(power_limit, "sensor", "number")
        if switch is not None:
            _entity(switch, "switch")
        if power is not None:
            _entity(power, "sensor")
        bound = {current, power, switch, power_limit, manual_guard}
        self._limit_sensors = tuple(limit_sensors)
        for binding in self._limit_sensors:
            if binding.target not in (target, Target(target.station, None)):
                raise ValueError(
                    "Limit source is outside the configured outlet or station"
                )
            if binding.entity_id in bound:
                raise ValueError("Limit sources must be distinct")
            bound.add(binding.entity_id)

        if manual_guard is not None:
            _entity(manual_guard, "input_boolean", "binary_sensor", "switch")
            if manual_guard == switch:
                raise ValueError("Hand-over must be independent of charge control")
        if phases is not None and (type(phases) is not int or phases not in (1, 3)):
            raise ValueError("Expected 1 or 3 phases")
        parsed_profile = ProfileType(profile_type) if profile_type is not None else None
        self.target = target
        self._hass = hass
        self._current = current
        self._power_limit = power_limit
        # A configured HA registry entry may have no live entity ID.
        self._power_limit_required = power_limit_required or power_limit is not None
        self._switch = switch
        self._power = power
        self._phases = phases
        self._profile_type = parsed_profile
        self._session_watts: SessionWatts | None = None
        self._permission_epoch = 0
        self._guard_since: datetime | None = None
        self._manual = False
        self._guard = manual_guard
        self.set_manual(allow_manual)
        self._clock = clock
        self._lock = asyncio.Lock()
        self._start_until: datetime | None = None
        self._start_in_flight = False
        self._start_sequence = 0
        self._future: dict[str, datetime] = {}
        self._connection_epoch: str | None = None
        self._identity: tuple[object, ...] | None = None
        self._since = self._clock()

    @property
    def allow_manual(self) -> bool:
        return self._manual

    def set_manual(self, enabled: bool) -> None:
        """Toggle runtime manual enablement without resetting session identity."""
        armed = enabled is True and self._live_guard() is not None
        if self._manual != armed:
            self._permission_epoch += 1
        self._manual = armed

    @property
    def phases(self) -> int | None:
        return self._phases

    @property
    def configured_profile_type(self) -> ProfileType | None:
        return self._profile_type

    def _get(self, entity: str | None) -> State | None:
        state = self._hass.states.get(entity) if entity else None
        return None if state and state.attributes.get("restored") else state

    def _context(self, session: str | None, *identity: object) -> Context:
        key = (session, *identity)
        if key != self._identity:
            self._epoch = uuid4().hex
            self._identity = key
            self._since = self._clock()
        return Context(self.target, self._epoch, session)

    def _reported_limits(
        self,
        context: Context,
        current: State | None,
        ma: int | None,
        limit_kind: CurrentLimitKind | None,
        now: datetime,
    ) -> tuple[ReportedLimit, ...]:
        observations = []
        if (
            ma is not None
            and limit_kind is not None
            and current is not None
            and self._current
        ):
            accepted = limit_kind is CurrentLimitKind.ACCEPTED_SESSION_LIMIT
            observed_at = self._source_stamp("current", current, now)
            if accepted and observed_at is not None and observed_at < self._since:
                observed_at = None
            observations.append(
                ReportedLimit(
                    target=context.target,
                    value=ma,
                    unit=LimitUnit.MILLIAMPERE,
                    meaning=LimitMeaning.ACCEPTED_SETTING
                    if accepted
                    else LimitMeaning.USER_MAXIMUM,
                    source=self._current,
                    lifetime=LimitLifetime.SESSION
                    if accepted
                    else LimitLifetime.UNTIL_CHANGED,
                    session=context if accepted else None,
                    observed_at=observed_at,
                )
            )
        for binding in self._limit_sensors:
            observation = _sensor_limit(binding, self._get(binding.entity_id), now)
            if observation is not None:
                observations.append(observation)
        return tuple(observations)

    def _source_stamp(
        self, channel: str, state: State | None, now: datetime
    ) -> datetime | None:
        stamp = _source_time(state)
        if stamp is None:
            return None
        # Rereads and metadata edits cannot rehabilitate a future timestamp.
        rejected = self._future.get(channel)
        if rejected is not None and stamp <= rejected:
            return None
        if stamp > now:
            self._future[channel] = stamp
            return None
        self._future.pop(channel, None)
        if channel != "meter" and _value(state) is None:
            return None
        return stamp

    def _reading(
        self,
        context: Context,
        connected: bool | None,
        enabled: bool | None,
        charging: bool | None,
        current: State | None,
        value: object,
        *,
        limit_kind: CurrentLimitKind | None,
        adjustable: bool,
        can_start: bool,
        can_stop: bool,
        power_limit: State | None = None,
        power_limit_value: object = None,
        power_adjustable: bool = False,
        native_watts: PowerRange | None = None,
        status_state: State | None = None,
        charger_generation: int | None = None,
        state_limits: bool = False,
        transaction_at: datetime | None = None,
        transaction_conflict: bool = False,
        idle_since: datetime | None = None,
    ) -> Reading:
        now = self._clock()
        effective_profile, profile_conflict = _resolve_profile(
            self._profile_type, current, power_limit
        )
        # A lost second source could be hiding a contradictory W declaration.
        if (
            effective_profile is ProfileType.AMPS
            and self._power_limit_required
            and _value(power_limit) is None
        ):
            effective_profile = None
        ma = None
        if (
            current is not None
            and _value(current) is not None
            and not _invalid_purpose(current)
        ):
            unit = current.attributes.get("unit_of_measurement")
            if unit in ("A", "mA"):
                ma = _scaled(value, 1000 if unit == "A" else 1)
        if ma is None or ma < 0:
            ma = None
            limit_kind = None
        observations = self._reported_limits(context, current, ma, limit_kind, now)

        confirmed_w = None
        if (
            power_limit is not None
            and _value(power_limit) is not None
            and power_limit.attributes.get("unit_of_measurement") == "W"
            and not _invalid_purpose(power_limit)
        ):
            parsed_w = _scaled(power_limit_value, 1)
            if parsed_w is not None and parsed_w >= 0:
                confirmed_w = parsed_w
        actions = set[Action]()
        switch = _flag(self._get(self._switch))
        if switch is False and can_start:
            actions.add(Action.START)
        if switch is True and can_stop:
            actions.add(Action.STOP)
        # Never expose an amp write range on a W-only or unknown/conflicting profile,
        # or on a station-maximum / default profile entity.
        amp_allowed = (
            adjustable
            and self._current is not None
            and self._current.startswith("number.")
            and effective_profile is ProfileType.AMPS
            and not profile_conflict
            and not _invalid_purpose(current)
        )
        limits = _range(current) if amp_allowed else None
        # Explicit W path requires known phases (1 or 3), explicit W profile,
        # and a session-scoped W number entity (never station maximum).
        watt_allowed = (
            power_adjustable
            and self._power_limit is not None
            and self._power_limit.startswith("number.")
            and self._phases in (1, 3)
            and self._profile_type is ProfileType.WATTS
            and effective_profile is ProfileType.WATTS
            and not profile_conflict
            and not _invalid_purpose(power_limit)
        )
        power_limits = _power_range(power_limit) if watt_allowed else None
        if (
            native_watts
            and effective_profile is ProfileType.WATTS
            and not profile_conflict
        ):
            power_limits = native_watts
        power = self._get(self._power)
        stamp = self._source_stamp("meter", power, now)
        watts = None
        reported = None
        power_source_at = None
        observed_at = now
        if power and _value(power) is not None:
            unit = power.attributes.get("unit_of_measurement")
            if unit in ("W", "kW"):
                reported = _measured(power.state, 1000 if unit == "kW" else 1)
            # OCPP keeps the last charging power after a stop. Its last_reported
            # moves with every ping, so only a change can date the reading.
            if reported and idle_since is not None:
                measured_at = stamp if _has_source_time(power) else power.last_changed
                if measured_at is None or measured_at < idle_since:
                    reported = None
            if reported is not None and stamp is not None and stamp >= self._since:
                power_source_at = stamp
                watts = reported
                observed_at = power_source_at
        # Quarantine future reports even while their channel is not selected.
        current_stamp = self._source_stamp("current", current, now)
        power_stamp = self._source_stamp("power_limit", power_limit, now)
        if current is None or (
            effective_profile is ProfileType.WATTS and power_limit is not None
        ):
            channel, limit_entity, limit_source_at = (
                "power_limit",
                power_limit,
                power_stamp,
            )
        else:
            channel, limit_entity, limit_source_at = "current", current, current_stamp
        limit_updated_at = _state_updated_at(limit_entity)
        status_source_at = self._source_stamp("status", status_state, now)
        status_updated_at = _state_updated_at(status_state)
        if confirmed_w is not None and self._power_limit:
            session_limit = context.session_id is not None
            observed = power_stamp
            if session_limit and observed is not None and observed < self._since:
                observed = None
            observations += (
                ReportedLimit(
                    target=context.target,
                    value=confirmed_w,
                    unit=LimitUnit.WATT,
                    meaning=LimitMeaning.ACCEPTED_SETTING
                    if session_limit
                    else LimitMeaning.USER_MAXIMUM,
                    source=self._power_limit,
                    lifetime=LimitLifetime.SESSION
                    if session_limit
                    else LimitLifetime.UNTIL_CHANGED,
                    session=context if session_limit else None,
                    observed_at=observed,
                ),
            )
        snapshot = self.snapshot_type(
            context,
            Capabilities(frozenset(actions)),
            observed_at,
            connected,
            enabled,
            charging,
            watts,
            current_limit_ma=ma,
            current_limit_kind=limit_kind,
            limits=observations,
        )
        return Reading(
            snapshot,
            limits,
            reported,
            adjustable_power=power_limits,
            confirmed_power_limit_w=confirmed_w,
            profile_type=None if profile_conflict else effective_profile,
            charger_generation=charger_generation,
            limit_source_at=limit_source_at,
            status_source_at=status_source_at,
            power_source_at=power_source_at,
            limit_updated_at=limit_updated_at,
            status_updated_at=status_updated_at,
            read_at=now,
            transaction_at=transaction_at,
            transaction_conflict=transaction_conflict,
            connection_epoch=self._connection_epoch,
            limit_changed_at=_changed_at(limit_entity)
            if state_limits and channel not in self._future
            else None,
            status_changed_at=_changed_at(status_state)
            if "status" not in self._future
            else None,
        )

    def read(self) -> Reading:
        raise NotImplementedError

    async def snapshot(self, target: Target) -> Snapshot:
        if target != self.target:
            raise ValueError("Unknown outlet")
        return self.read().snapshot

    async def apply(self, command: Command) -> Result:
        """Standard HA services cannot check our revision at device dispatch."""
        state = self.read().snapshot
        reason = Reason.UNGUARDED
        if command.context != state.context:
            reason = Reason.STALE_CONTEXT
        elif command.expires_at <= self._clock():
            reason = Reason.EXPIRED
        elif command.action not in state.capabilities.actions:
            reason = Reason.UNSUPPORTED
        return Result(command, Outcome.NOT_SENT, reason=reason)

    def _live_guard(self) -> datetime | None:
        """Invalidate queued work on every observed interruption, including restore."""
        state = self._get(self._guard)
        since = (
            state.last_changed if state is not None and state.state == "on" else None
        )
        if since != self._guard_since:
            self._permission_epoch += 1
            self._guard_since = since
            self._manual = False
        return since

    def _permission(self) -> tuple[int, datetime] | None:
        since = self._live_guard()
        if not self._manual or since is None:
            return None
        return self._permission_epoch, since

    def yielding(self) -> bool:
        """True only while a hand-over entity is configured and explicitly on."""
        return self._live_guard() is not None

    def resolve_power_limit(
        self, ceiling_w: int, reading: Reading | None = None
    ) -> int | None:
        """Native session watts are exact. Only the legacy number path quantizes."""
        current_reading = reading if reading is not None else self.read()
        if self._session_watts is not None:
            limits = current_reading.adjustable_power
            return ceiling_w if limits and limits.permits(ceiling_w) else None
        if (
            self._phases not in (1, 3)
            or self._profile_type is not ProfileType.WATTS
            or current_reading.profile_type is not ProfileType.WATTS
            or current_reading.adjustable_power is None
        ):
            return None
        return watt_limit_for_ceiling(
            ceiling_w,
            phases=self._phases,
            power_range=current_reading.adjustable_power,
        )

    async def request_current(self, context: Context, milliamps: int) -> Handoff:
        """Explicit manual current request. Refused on W-only chargers."""
        return await self.dispatch(context, ma=milliamps)

    async def request_power(self, context: Context, ceiling_w: int) -> Handoff:
        """Request a watt ceiling. Never send amps."""
        return await self.dispatch(context, ceiling_w=ceiling_w)

    async def request_power_for_amps(
        self, context: Context, amps: int, *, ceiling_w: int | None = None
    ) -> Handoff:
        """Convert whole amps to W = A * phases * 230 and send over the W path."""
        if self._session_watts is not None:
            return Handoff.NOT_SENT
        watts = amps_to_watts(amps, phases=self._phases)
        if watts is None:
            return Handoff.NOT_SENT
        if ceiling_w is not None and (type(ceiling_w) is not int or watts > ceiling_w):
            return Handoff.NOT_SENT
        return await self.request_power(context, watts)

    async def request_operation(
        self, context: Context, operation: Operation
    ) -> Handoff:
        """Reject a different backend's intent before entering guarded dispatch."""
        if isinstance(operation, Operation):
            for action in (Action.START, Action.STOP):
                if self.snapshot_type.operation_for(action) is operation:
                    return await self.request_switch(context, action)
        return Handoff.NOT_SENT

    async def request_switch(self, context: Context, action: Action) -> Handoff:
        if action is not Action.START and action is not Action.STOP:
            raise ValueError("Expected start or stop")
        return await self.dispatch(context, action=action)

    def _start_address(self) -> tuple[str, int, int] | None:
        """Read a one-shot address from the bound switch, never from the caller."""
        switch = self._get(self._switch)
        if not switch or switch.state != "off":
            return None
        attrs = switch.attributes
        cpid, port, generation = (
            attrs.get("devid"),
            attrs.get("conn_id"),
            attrs.get("charger_generation"),
        )
        if (
            attrs.get("transaction_id", False) is not None
            or not isinstance(cpid, str)
            or not cpid
            or cpid.strip() != cpid
            or type(port) is not int
            or port < 1
            or type(generation) is not int
            or generation < 0
        ):
            return None
        return cpid, port, generation

    async def dispatch(
        self,
        context: Context,
        *,
        action: Action | None = None,
        ma: int | None = None,
        ceiling_w: int | None = None,
        id_tag: str | None = None,
        on_send: Callable[[Reading, int | None, datetime], None] | None = None,
    ) -> Handoff:
        """Register the actual setpoint and baseline synchronously under the lock."""
        if ma is not None and ceiling_w is not None:
            _LOGGER.error(
                "Conflicting limit units. Specify watts or milliamps, never both. Nothing sent."
            )
            return Handoff.NOT_SENT
        if sum(x is not None for x in (action, ma, ceiling_w)) != 1:
            return Handoff.NOT_SENT
        permission = self._permission()
        if permission is None:
            return Handoff.NOT_SENT
        starting = action is Action.START and isinstance(self, OcppAdapter)
        sequence = self._start_sequence
        if starting and (
            self._start_in_flight
            or (self._start_until is not None and self._clock() < self._start_until)
        ):
            return Handoff.NOT_SENT
        address = None
        if id_tag is not None:
            if (
                action is not Action.START
                or not isinstance(self, OcppAdapter)
                or not isinstance(id_tag, str)
                or not 1 <= len(id_tag) <= 20
                or not id_tag.isprintable()
                or id_tag.strip() != id_tag
            ):
                return Handoff.NOT_SENT
            address = self._start_address()
            if address is None:
                return Handoff.NOT_SENT
        # A request without an eligible target must never wait for a profile
        # to become writable. Recheck all mutable constraints after queueing.
        initial = self.read()
        native = self._session_watts is not None and ceiling_w is not None
        control = self._get(self._switch) if native else None
        if initial.snapshot.context != context:
            return Handoff.NOT_SENT
        if (
            ceiling_w is not None
            and self.resolve_power_limit(ceiling_w, initial) is None
        ):
            return Handoff.NOT_SENT
        if ma is not None and (
            not initial.adjustable_current or not initial.adjustable_current.permits(ma)
        ):
            return Handoff.NOT_SENT
        if action is not None and (
            not isinstance(action, Action)
            or action not in initial.snapshot.capabilities.actions
        ):
            return Handoff.NOT_SENT
        async with self._lock:
            if permission != self._permission():
                # Manual control was disabled or the outlet was not handed over.
                return Handoff.NOT_SENT
            reading = self.read()
            # A request queued before another start cannot outlive its reservation.
            if starting and self._start_sequence != sequence:
                return Handoff.NOT_SENT
            if reading.snapshot.context != context:
                return Handoff.NOT_SENT
            watts = None
            data: dict[str, object]
            if ceiling_w is not None:
                watts = self.resolve_power_limit(ceiling_w, reading)
                if watts is None:
                    return Handoff.NOT_SENT
                if native and isinstance(self, OcppAdapter):
                    destination = self._session_address()
                    if destination is None or self._get(self._switch) is not control:
                        return Handoff.NOT_SENT
                    domain, service = "ocpp", "set_session_limit"
                    data = {
                        "devid": destination[0],
                        "conn_id": destination[1],
                        "limit_watts": watts,
                    }
                elif self._power_limit is not None:
                    domain, service = "number", "set_value"
                    data = {"entity_id": self._power_limit, "value": watts}
                else:
                    return Handoff.NOT_SENT
            elif action is None:
                limits = reading.adjustable_current
                if not limits or ma is None or not limits.permits(ma):
                    return Handoff.NOT_SENT
                domain, service = "number", "set_value"
                data = {
                    "entity_id": self._current,
                    "value": ma / 1000 if limits.unit == "A" else ma,
                }
            else:
                if (
                    action is not Action.START and action is not Action.STOP
                ) or action not in reading.snapshot.capabilities.actions:
                    return Handoff.NOT_SENT
                domain, service = (
                    "switch",
                    "turn_on" if action is Action.START else "turn_off",
                )
                data = {"entity_id": self._switch}
            if address is not None:
                if (
                    self._start_address() != address
                    or reading.charger_generation is None
                ):
                    return Handoff.NOT_SENT
                domain, service = "ocpp", "start_transaction"
                data = {"devid": address[0], "conn_id": address[1], "id_tag": id_tag}
            if on_send is not None:
                on_send(reading, watts, self._clock())
                # A public callback can synchronously change HA state.
                live = self.read()
                if (
                    (address is not None and self._start_address() != address)
                    or (native and self._get(self._switch) is not control)
                    or live.snapshot.context != context
                    or live.adjustable_current != reading.adjustable_current
                    or live.adjustable_power != reading.adjustable_power
                    or live.snapshot.capabilities != reading.snapshot.capabilities
                ):
                    return Handoff.NOT_SENT
            if permission != self._permission():
                return Handoff.NOT_SENT
            if starting:
                self._start_in_flight = True
                self._start_sequence += 1
                # Reserve the attempt under the dispatch lock, including ambiguous
                # service failures. Never retain the ID tag in the adapter.
                self._start_until = self._clock() + timedelta(seconds=90)
            try:
                services = self._hass.services
                assert services is not None
                await services.async_call(domain, service, data, blocking=True)
            except Exception as err:
                # A service error can occur after transmission. Never retry implicitly.
                # A start error can quote the ID tag, so log only its type.
                _LOGGER.warning(
                    "%s.%s failed with an unknown outcome: %s",
                    domain,
                    service,
                    type(err).__name__
                    if action is Action.START or native
                    else f"{type(err).__name__}: {err}",
                )
                return Handoff.UNKNOWN
            finally:
                if starting:
                    self._start_in_flight = False
            return Handoff.HA_COMPLETED


@dataclass(frozen=True)
class EntityCapabilities(Capabilities):
    """Native ranges also cover fractional amps and a non-zero step origin."""

    current: CurrentRange | None = None
    power: PowerRange | None = None
    phase_counts: tuple[int, ...] = ()


def _whole_watts(ma: int, watts_per_amp: int) -> int:
    """Round the quantized setpoint up like the meter, after flooring the current."""
    return (ma * watts_per_amp + 999) // 1000


def _reported_at(state: State | None) -> datetime | None:
    stamp = getattr(state, "last_reported", None)
    if stamp is None:
        stamp = getattr(state, "last_updated", None)
    if isinstance(stamp, datetime) and stamp.utcoffset() is not None:
        return stamp
    return None


def _permission_flag(state: State | None, inverted: bool) -> bool | None:
    enabled = _flag(state)
    return not enabled if enabled is not None and inverted else enabled


def _floor_step(value: int, low: int, high: int, step: int) -> int | None:
    if type(value) is not int or not low <= value <= high:
        return None
    return value - (value - low) % step


@dataclass(frozen=True)
class _Write:
    domain: str
    service: str
    data: dict[str, object]
    expected: int | bool
    profile: ProfileType | None = None


@dataclass(frozen=True)
class _SendResult:
    """HA completion and observed acceptance are independent evidence."""

    handoff: Handoff
    outcome: Outcome
    sent_at: datetime | None = None
    reason: Reason | None = None

    @classmethod
    def not_sent(cls, reason: Reason) -> _SendResult:
        return cls(Handoff.NOT_SENT, Outcome.NOT_SENT, reason=reason)


@dataclass
class PhaseBarrier:
    """Shared across adapters so even an earlier adapter can finish a write."""

    pending: int = 0
    write_at: datetime | None = None


class EntityAdapter(Adapter):
    """Explicit outlet roles. Only a separate, armed service binding can write."""

    snapshot_type = PermissionSnapshot

    def __init__(
        self,
        states: States,
        target: Target,
        sources: Mapping[str, str],
        *,
        connected_states: frozenset[str] = frozenset(),
        charging_states: frozenset[str] = frozenset(),
        inverted: bool = False,
        limit_unit: str | None = None,
        limit_scope: str | None = None,
        phases: int | None = None,
        voltage: int | None = None,
        control_scope: str | None = None,
        phase_values: tuple[str, str] = DEFAULT_PHASE_VALUES,
        phase_barrier: PhaseBarrier | None = None,
        max_age: Mapping[str, int] | None = None,
        services: Services | None = None,
        manual_guard: str | None = None,
        allow_manual: bool = False,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        if target.outlet is None:
            raise ValueError("Expected an outlet")
        for role, entity in sources.items():
            _entity(entity, *SOURCES["entities"].domains[role])
        errors = mapping_errors(
            sources,
            connected_states,
            charging_states,
            limit_scope,
            control_scope,
            phase_values,
        )
        if errors:
            raise ValueError(f"Invalid entity mapping: {errors}")
        if phases is not None and (
            "active_phases" in sources or "phase_control" in sources
        ):
            raise ValueError("Fixed phases conflict with phase mapping")
        if manual_guard is not None and manual_guard in sources.values():
            raise ValueError("Hand-over must be independent of mapped sources")
        self._max_age = dict(max_age or {})
        if any(
            role not in SOURCES["entities"].domains or type(age) is not int or age <= 0
            for role, age in self._max_age.items()
        ):
            raise ValueError("Invalid role or maximum age in seconds")
        super().__init__(
            _EntityHost(states, services),
            target,
            current=None,
            switch=None,
            power=None,
            allow_manual=allow_manual,
            manual_guard=manual_guard,
            clock=clock,
        )
        self._sources = dict(sources)
        self._connected_states = connected_states
        self._charging_states = charging_states
        self._inverted = inverted
        self._limit_unit = limit_unit
        self._limit_target = (
            Target(target.station, None) if limit_scope == "site" else target
        )
        self._phases = phases
        self._voltage = voltage
        self._phase_barrier = phase_barrier or PhaseBarrier()
        self._phase_values = dict(zip((1, 3), phase_values, strict=True))
        self._revisions: dict[Action, int] = {}
        self._last_plug: tuple[str, datetime] | None = None
        self._connected_since: datetime | None = None

    def connection_lost(self, state: State | None) -> bool:
        """Classify a queued status event using the same mapping as read()."""
        return (
            state is None
            or bool(state.attributes.get("restored"))
            or _status_flag(state, self._connected_states) is not True
        )

    def observe_disconnect(self) -> None:
        """Start a new context on the next connected read, even after recovery."""
        self._last_plug = None

    def _connection_start(self, plug: State | None) -> datetime | None:
        if plug is None:
            self.observe_disconnect()
            return None
        # A different connected mode can be an ordinary charging transition.
        # The same mode with a new last_changed implies an unseen transition.
        if self._last_plug is None or (
            plug.state == self._last_plug[0] and plug.last_changed != self._last_plug[1]
        ):
            self._connected_since = plug.last_changed
        self._last_plug = plug.state, plug.last_changed
        return self._connected_since

    def _fresh_states(self, now: datetime) -> tuple[dict[str, State], datetime | None]:
        fresh = {}
        deadlines = []
        for role, entity in self._sources.items():
            state = self._get(entity)
            stamp = _reported_at(state)
            if state is None or _value(state) is None or stamp is None:
                continue
            age = self._max_age.get(role, DEFAULT_MAX_AGE)
            elapsed = (now - stamp).total_seconds()
            if 0 <= elapsed <= age:
                fresh[role] = state
                remaining = age - int(elapsed)
                if remaining > 86400:
                    deadlines.append(now + timedelta(days=1))
                else:
                    deadlines.append(stamp + timedelta(seconds=age, microseconds=1))
            else:
                # A later report of the same value need not fire state_changed.
                retry = now + timedelta(seconds=min(age, 60))
                deadlines.append(stamp if now < stamp < retry else retry)
        return fresh, min(deadlines, default=None)

    def _limit(self, state: State | None, now: datetime) -> ReportedLimit | None:
        if state is None:
            return None
        unit = state.attributes.get("unit_of_measurement", self._limit_unit)
        if unit not in ("A", "W"):
            return None
        return _maximum(self._limit_target, self._sources["limit"], state, unit, now)

    def _active_phases(self, fresh: Mapping[str, State]) -> tuple[int | None, bool]:
        """Return the count and whether a phase change awaits a newer report."""
        sensor = self._sources.get("active_phases")
        if sensor is None:
            return self._phases, False
        state = fresh.get("active_phases")
        stamp = _reported_at(state)
        barrier = self._phase_barrier
        if barrier.pending or (
            barrier.write_at is not None
            and (stamp is None or stamp <= barrier.write_at)
        ):
            return None, True
        control = self._sources.get("phase_control")
        if control and control != sensor:
            # Include external changes, even after adapter recreation.
            changed = getattr(self._get(control), "last_changed", None)
            if not isinstance(changed, datetime) or changed.utcoffset() is None:
                return None, False
            if stamp is None or stamp <= changed:
                return None, True
        return self._phase_count(state, control=False), False

    def _phase_count(self, state: State | None, *, control: bool) -> int | None:
        if state is None:
            return None
        entity = self._sources["phase_control" if control else "active_phases"]
        if (
            control
            or entity == self._sources.get("phase_control")
            or entity.startswith(("switch.", "select."))
        ):
            for count, raw in self._phase_values.items():
                if entity.startswith("number."):
                    if _scaled(state.state, 1) == int(raw):
                        return count
                elif state.state == raw:
                    return count
            return None
        measured = _scaled(state.state, 1)
        return measured if measured in (1, 2, 3) else None

    def _factor(self, phases: int | None) -> int | None:
        if (
            type(phases) is int
            and phases in (1, 2, 3)
            and type(self._voltage) is int
            and self._voltage > 0
        ):
            return phases * self._voltage
        return None

    def _capabilities(
        self, current: CurrentRange | None, power: PowerRange | None, factor: int | None
    ) -> EntityCapabilities:
        actions: set[Action] = set()
        controls = self._sources if self._hass.services is not None else {}
        if "charge_control" in controls:
            actions.update((Action.START, Action.STOP))
        if "limit_control" in controls:
            actions.update((Action.LIMIT, Action.CLEAR))
        low = high = step = None
        if power:
            low = power.minimum_w
            high, step = power.maximum_w, power.step_w
        elif current and factor:
            low = _whole_watts(current.minimum_ma, factor)
            high = current.maximum_ma * factor // 1000
            if current.step_ma * factor % 1000 == 0:
                step = current.step_ma * factor // 1000
        if low is not None and high is not None and low > high:
            low = high = step = None
        return EntityCapabilities(
            frozenset(actions),
            min_power_w=low or None,
            max_power_w=high or None,
            power_step_w=step,
            current=current,
            power=power,
            phase_counts=(1, 3) if "phase_control" in controls else (),
        )

    def read(self) -> EntityReading:
        now = self._clock()
        fresh, refresh_at = self._fresh_states(now)
        plug = fresh.get("connected")
        connected = _status_flag(plug, self._connected_states)
        switch = fresh.get("charge_control")
        number = fresh.get("limit_control")
        phase = fresh.get("phase_control")
        active, unconfirmed = self._active_phases(fresh)
        if unconfirmed:
            poll_at = now + timedelta(seconds=REPORT_POLL_SECONDS)
            if refresh_at is None or poll_at < refresh_at:
                refresh_at = poll_at
        factor = self._factor(active)
        current = _range(number)
        if current and current.unit != "A":
            current = None
        # Mapped requests must be positive. Moving the origin by one step
        # preserves the grid for both current writes and watt conversion.
        if current and current.minimum_ma == 0:
            current = (
                replace(current, minimum_ma=current.step_ma)
                if current.step_ma <= current.maximum_ma
                else None
            )
        power = _power_range(number)
        if power and power.minimum_w == 0:
            power = (
                replace(power, minimum_w=power.step_w)
                if power.step_w <= power.maximum_w
                else None
            )
        control_ma = _scaled(_value(number), 1000) if current else None
        control_w = _scaled(_value(number), 1) if power else None
        if control_ma is not None and control_ma < 0:
            control_ma = None
        if control_w is not None and control_w < 0:
            control_w = None
        previous = self._identity
        base = self._context(
            None,
            connected,
            self._connection_start(plug if connected else None),
            frozenset(fresh.keys() & ENTITY_CONTROLS.keys()),
            current,
            power,
        )
        context = EntityContext(base.target, base.epoch, active_phases=active)
        if self._identity != previous:
            self._revisions.clear()
        meter = fresh.get("power")
        reported = None
        if meter:
            unit = meter.attributes.get("unit_of_measurement")
            if unit in ("W", "kW"):
                reported = _measured(meter.state, 1000 if unit == "kW" else 1)
        limit = self._limit(fresh.get("limit"), now)
        ma = None
        display_w: float | None = None
        if limit:
            if limit.unit is LimitUnit.WATT:
                display_w = limit.value
            else:
                if limit.target == self.target:
                    ma = limit.value
                if factor:
                    display_w = limit.value * factor / 1000
        snapshot = self.snapshot_type(
            context,
            self._capabilities(current, power, factor),
            now,
            connected=connected,
            enabled=_permission_flag(fresh.get("enabled"), self._inverted),
            charging=_status_flag(fresh.get("charging"), self._charging_states),
            current_limit_ma=ma,
            limits=(limit,) if limit else (),
        )
        return EntityReading(
            snapshot,
            adjustable_current=current,
            adjustable_power=power,
            profile_type=(
                ProfileType.AMPS if current else ProfileType.WATTS if power else None
            ),
            reported_power_w=reported,
            reported_limit_w=display_w,
            reported_energy_kwh=_energy_kwh(fresh.get("energy")),
            watts_per_amp=factor,
            control_enabled=_permission_flag(switch, self._inverted),
            control_ma=control_ma,
            confirmed_power_limit_w=control_w,
            phase_count_unconfirmed=unconfirmed,
            phase_setting=self._phase_count(phase, control=True),
            phase_control_state=phase.state if phase is not None else None,
            phase_updated_at=_reported_at(phase),
            status_updated_at=_reported_at(switch),
            limit_updated_at=_reported_at(number),
            power_source_at=self._source_stamp("meter", meter, now),
            read_at=now,
            refresh_at=refresh_at,
        )

    def _limit_write(
        self, reading: EntityReading, clear: bool, ma: int | None, watts: int | None
    ) -> _Write | Reason:
        current, power = reading.adjustable_current, reading.adjustable_power
        value: int | None
        if current:
            if reading.control_ma is None:
                return Reason.STALE_CONTEXT
            low, high, step = current.minimum_ma, current.maximum_ma, current.step_ma
            if watts is not None:
                factor = reading.watts_per_amp
                if factor is None:
                    if reading.phase_count_unconfirmed:
                        return Reason.PHASE_COUNT_UNCONFIRMED
                    return Reason.UNSUPPORTED
                if type(watts) is not int or watts * 1000 > high * factor:
                    return Reason.OUT_OF_RANGE
                ma = watts * 1000 // factor
            value = _floor_step(high if clear else ma or 0, low, high, step)
        elif power:
            if reading.confirmed_power_limit_w is None:
                return Reason.STALE_CONTEXT
            if ma is not None:
                return Reason.UNSUPPORTED
            value = _floor_step(
                power.maximum_w if clear else watts or 0,
                power.minimum_w,
                power.maximum_w,
                power.step_w,
            )
        else:
            return Reason.UNSUPPORTED
        if value is None:
            return Reason.OUT_OF_RANGE
        return _Write(
            "number",
            "set_value",
            {
                "entity_id": self._sources["limit_control"],
                "value": value / 1000 if current else value,
            },
            value,
            reading.profile_type,
        )

    def _plan(
        self,
        reading: EntityReading,
        context: Context,
        action: Action | None,
        ma: int | None,
        watts: int | None,
        phases: int | None,
    ) -> _Write | Reason:
        snapshot = reading.snapshot
        if phases is not None:
            role = "phase_control"
        elif action in (Action.START, Action.STOP):
            role = "charge_control"
        else:
            role = "limit_control"
        entity = self._sources.get(role)
        if not entity:
            return Reason.UNSUPPORTED
        if context != snapshot.context or snapshot.connected is not True:
            return Reason.STALE_CONTEXT
        data: dict[str, object] = {"entity_id": entity}
        if phases is not None:
            if type(phases) is not int or phases not in self._phase_values:
                return Reason.OUT_OF_RANGE
            if reading.phase_updated_at is None:
                return Reason.STALE_CONTEXT
            raw = self._phase_values[phases]
            domain = entity.split(".")[0]
            state = self._get(entity)
            if domain == "number":
                attrs = state.attributes if state else {}
                if any(key in attrs for key in ("min", "max", "step")):
                    low, high, step = (
                        _scaled(attrs.get(key), 1) for key in ("min", "max", "step")
                    )
                    if (
                        low is None
                        or high is None
                        or not step
                        or step < 0
                        or not low <= int(raw) <= high
                        or (int(raw) - low) % step
                    ):
                        return Reason.OUT_OF_RANGE
                data["value"] = int(raw)
                service = "set_value"
            elif domain == "select":
                options = state.attributes.get("options") if state else None
                if not isinstance(options, (list, tuple)) or raw not in options:
                    return Reason.UNSUPPORTED
                data["option"] = raw
                service = "select_option"
            else:
                service = "turn_" + raw
            return _Write(domain, service, data, phases)
        if role == "charge_control":
            if reading.control_enabled is None:
                return Reason.STALE_CONTEXT
            enable = action is Action.START
            service = "turn_on" if enable != self._inverted else "turn_off"
            return _Write("switch", service, data, enable)
        if reading.limit_updated_at is None:
            return Reason.STALE_CONTEXT
        return self._limit_write(reading, action is Action.CLEAR, ma, watts)

    async def _send(
        self,
        context: Context,
        action: Action | None,
        ma: int | None,
        watts: int | None,
        phases: int | None,
        *,
        command: Command | None = None,
        on_send: Callable[[Reading, int | None, datetime], None] | None = None,
    ) -> _SendResult:
        initial = self._plan(self.read(), context, action, ma, watts, phases)
        if isinstance(initial, Reason):
            return _SendResult.not_sent(initial)
        permission = self._permission()
        services = self._hass.services
        if permission is None or services is None:
            return _SendResult.not_sent(Reason.UNGUARDED)
        stream = Action.START if action in (Action.START, Action.STOP) else Action.LIMIT
        if command:
            if self._clock() >= command.expires_at:
                return _SendResult.not_sent(Reason.EXPIRED)
            if command.revision <= self._revisions.get(stream, 0):
                return _SendResult.not_sent(Reason.SUPERSEDED)
            self._revisions[stream] = command.revision
        async with self._lock:
            before = self.read()
            plan = self._plan(before, context, action, ma, watts, phases)
            if plan != initial:
                return _SendResult.not_sent(Reason.STALE_CONTEXT)
            if permission != self._permission():
                return _SendResult.not_sent(Reason.UNGUARDED)
            if command and self._revisions.get(stream) != command.revision:
                return _SendResult.not_sent(Reason.SUPERSEDED)
            sent = self._clock()
            if on_send:
                on_send(before, initial.expected, sent)
                if permission != self._permission():
                    return _SendResult.not_sent(Reason.UNGUARDED)
                final = self._plan(self.read(), context, action, ma, watts, phases)
                if final != initial:
                    return _SendResult.not_sent(Reason.STALE_CONTEXT)
            if command and sent >= command.expires_at:
                return _SendResult.not_sent(Reason.EXPIRED)
            if phases is not None:
                self._phase_barrier.pending += 1
            try:
                await services.async_call(
                    initial.domain, initial.service, initial.data, blocking=True
                )
            except Exception as err:
                # The entity may already have applied the change. Never retry.
                _LOGGER.warning(
                    "%s.%s failed with an unknown outcome: %s",
                    initial.domain,
                    initial.service,
                    type(err).__name__,
                )
                return _SendResult(Handoff.UNKNOWN, Outcome.UNKNOWN, sent)
            finally:
                if phases is not None:
                    # Even a shared entity can poll the old count during the call.
                    end = self._clock()
                    barrier = self._phase_barrier
                    barrier.write_at = max(barrier.write_at or end, end)
                    barrier.pending -= 1
            if command is not None:
                # The component keeps observing after dispatch. apply() has only
                # the immediate observation, judged by the very same window.
                from .verify import (
                    ObservationWindow,
                    Request,
                    Verdict,
                    sample_from_reading,
                )

                request = Request.for_entity(
                    before, sent, command.expires_at, initial.expected, action
                )
                window = ObservationWindow(request)
                after = self.read()
                window.observe(
                    sample_from_reading(after, for_action=request.action is not None)
                )
                now = self._clock()
                verdict = window.assess(now=now).verdict
                if now < command.expires_at and verdict is Verdict.CONFIRMED:
                    return _SendResult(Handoff.HA_COMPLETED, Outcome.ACCEPTED, sent)
            return _SendResult(Handoff.HA_COMPLETED, Outcome.UNKNOWN, sent)

    async def apply(self, command: Command) -> Result:
        result = await self._send(
            command.context, command.action, None, command.watts, None, command=command
        )
        return Result(command, result.outcome, result.sent_at, result.reason)

    def resolve_power_limit(
        self, ceiling_w: int, reading: Reading | None = None
    ) -> int | None:
        current = reading if reading is not None else self.read()
        if (
            not isinstance(current, EntityReading)
            or "limit_control" not in self._sources
        ):
            return None
        plan = self._limit_write(current, False, None, ceiling_w)
        if isinstance(plan, Reason):
            return None
        if plan.profile is ProfileType.AMPS:
            factor = current.watts_per_amp
            return _whole_watts(plan.expected, factor) if factor else None
        return plan.expected

    async def request_power_for_amps(
        self, context: Context, amps: int, *, ceiling_w: int | None = None
    ) -> Handoff:
        factor = self.read().watts_per_amp
        if not factor or type(amps) is not int or amps <= 0:
            return Handoff.NOT_SENT
        watts = amps * factor
        if ceiling_w is not None and (type(ceiling_w) is not int or watts > ceiling_w):
            return Handoff.NOT_SENT
        return await self.request_power(context, watts)

    async def request_phases(self, context: Context, phases: int) -> Handoff:
        return await self.dispatch(context, phases=phases)

    async def dispatch(
        self,
        context: Context,
        *,
        action: Action | None = None,
        ma: int | None = None,
        ceiling_w: int | None = None,
        phases: int | None = None,
        id_tag: str | None = None,
        on_send: Callable[[Reading, int | None, datetime], None] | None = None,
        on_refusal: Callable[[Reason], None] | None = None,
    ) -> Handoff:
        if (
            id_tag is not None
            or sum(v is not None for v in (action, ma, ceiling_w, phases)) != 1
            or (
                action is not None
                and (not isinstance(action, Action) or action is Action.LIMIT)
            )
        ):
            return Handoff.NOT_SENT
        result = await self._send(
            context, action, ma, ceiling_w, phases, on_send=on_send
        )
        if result.reason is not None and on_refusal is not None:
            on_refusal(result.reason)
        return result.handoff


def _ocpp_session_meta(
    state: State | None,
) -> tuple[str | None, object, bool, bool]:
    """Distinguish missing identity from invalid reports before comparing IDs."""
    if state is None or state.state == "unavailable":
        return None, None, False, False
    attrs = state.attributes
    tx = attrs.get("transaction_id")
    generation = attrs.get("charger_generation")
    present = "transaction_id" in attrs or "charger_generation" in attrs
    malformed = (
        tx is not None and (type(tx) not in (int, str) or not str(tx).strip())
    ) or (generation is not None and (type(generation) is not int or generation < 0))
    return (
        str(tx).strip() if tx is not None and not malformed else None,
        generation,
        present,
        malformed,
    )


def first_limit_pending(previous: State | None, state: State) -> bool:
    """True while an available session number still waits for its first limit.

    A number that loses an accepted value also becomes unknown. Only the step
    from unavailable, or a repeat for the same transaction, is a normal start.
    """
    if previous is None or previous.state not in ("unavailable", "unknown"):
        return False
    session, generation, _, malformed = _ocpp_session_meta(state)
    return (
        _available(state)
        and not malformed
        and session is not None
        and type(generation) is int
        and state.attributes.get("confirmed_current") is None
        and state.attributes.get("confirmed_power") is None
        and (
            previous.state == "unavailable"
            or _ocpp_session_meta(previous)[:2] == (session, generation)
        )
    )


_ACTIVE = ("charging", "occupied", "suspendedev", "suspendedevse")
_PLUG_PHASES = (*_ACTIVE, "preparing", "available", "finishing")


class OcppAdapter(Adapter):
    """lbbrhzn/ocpp connector status and session limit, never station maximum."""

    snapshot_type = OcppSnapshot

    def __init__(
        self,
        hass: HomeAssistant,
        target: Target,
        *,
        status: str,
        session_current: str | None = None,
        session_power: str | None = None,
        session_watts: SessionWatts | None = None,
        charge_control: str | None = None,
        power: str | None = None,
        limit_sensors: tuple[LimitSensor, ...] = (),
        allow_manual: bool = False,
        manual_guard: str | None = None,
        phases: int | None = None,
        profile_type: ProfileType | str | None = None,
        power_limit_required: bool = False,
        closed_sessions: frozenset[str] = frozenset(),
        on_session_closed: Callable[[str], None] | None = None,
        on_disconnect: Callable[[], frozenset[str]] | None = None,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        _entity(status, "sensor")
        if session_current is not None:
            _entity(session_current, "number")
        if session_power is not None:
            _entity(session_power, "number")
        super().__init__(
            hass,
            target,
            current=session_current,
            power_limit=session_power,
            switch=charge_control,
            power=power,
            limit_sensors=limit_sensors,
            allow_manual=allow_manual,
            manual_guard=manual_guard,
            phases=phases,
            profile_type=profile_type,
            power_limit_required=power_limit_required,
            clock=clock,
        )
        if any(binding.entity_id == status for binding in self._limit_sensors):
            raise ValueError("Connector status cannot be a limit source")
        self._status = status
        if session_watts is not None and (
            not isinstance(session_watts, SessionWatts)
            or not charge_control
            or self._profile_type is not ProfileType.WATTS
            or self._power_limit_required
        ):
            raise ValueError(
                "Native watts require charge control, W and no power number"
            )
        self._session_watts = session_watts
        self._observed_sessions: set[str] = set()
        self._closed = set(closed_sessions)
        self._on_closed = on_session_closed
        self._on_disconnect = on_disconnect
        self._overflow = False
        self._bound_targets: set[str] = set()
        self._last_phase: str | None = None
        self._last_generation: int | None = None
        self._live: tuple[str, int] | None = None
        self._paused: str | None = None
        self._interrupted = False

    def _session_address(self) -> tuple[str, int] | None:
        control = self._get(self._switch)
        binding = self._session_watts
        if binding is None or control is None or control.state != "on":
            return None
        attrs = control.attributes
        cpid, port = attrs.get("devid"), attrs.get("conn_id")
        available = getattr(self._hass.services, "has_service", None)
        if (
            not isinstance(cpid, str)
            or not cpid
            or cpid.strip() != cpid
            or type(port) is not int
            or port < 1
            or not callable(available)
            or not available("ocpp", "set_session_limit")
            or binding.matches(cpid, port) is not True
        ):
            return None
        return cpid, port

    def observe_status(self, state: str, previous: str | None = None) -> None:
        """Observe queued transitions even if the latest live state is newer."""
        state = state.lower()
        # A queued plug event can arrive after the next transaction started.
        # Repeated Preparing updates and plugs after a disconnect are not evidence
        # of another replug. Faults and reservations can mask a disconnect.
        prior = (previous or "").lower()
        if state not in _PLUG_PHASES:
            self._interrupted = True
        was_active = prior in _ACTIVE or (
            self._last_phase == "active"
            and prior not in ("available", "finishing", "preparing")
        )
        if state == "preparing" and was_active:
            if prior not in _ACTIVE:
                self._interrupted = True
            self._pause_or_disconnect()
            self._last_phase = state
        elif state in ("available", "finishing"):
            self.record_disconnect()
            self._last_phase = state

    def _reported_transaction(self) -> tuple[str | None, object]:
        """Only Charge Control reports the transaction while the car is paused.

        The session limits are unavailable then, so a value they still show
        may belong to a car that has left.
        """
        session, generation, _, _ = _ocpp_session_meta(self._get(self._switch))
        return session, generation

    def _pause_or_disconnect(self) -> None:
        """OCPP 2.x reports Preparing when the car pauses in one transaction.

        Keep that transaction only on a direct step from an active status.
        """
        live = self._live
        if (
            live is not None
            and not self._interrupted
            and live[0] not in self._closed
            and self._reported_transaction() == live
        ):
            self._paused = live[0]
            self._connection_epoch = None
        else:
            self.record_disconnect()

    def _check_paused(self, active: bool) -> None:
        """Retire a paused transaction as soon as it is no longer reported."""
        if self._paused is None:
            return
        reported = self._reported_transaction()
        if reported == self._live and not self._interrupted:
            if active:
                self._paused = None
        elif reported[0] in (None, self._paused):
            self.record_disconnect(self._paused)
        else:
            # The new transaction may already be known. Retire only the old one.
            self._connection_epoch = None
            self._retire(self._paused)
            self._observed_sessions.discard(self._paused)
            self._paused = None

    def record_disconnect(self, reported: str | None = None) -> None:
        """Invalidate the last profile even when the status callback was delayed."""
        self._connection_epoch = None
        self._start_until = None
        self._paused = None
        if self._on_disconnect is not None:
            self._closed.update(self._on_disconnect())
        for tx in (*self._observed_sessions, reported):
            if tx:
                self._retire(tx)
        self._observed_sessions.clear()

    def _retire(self, tx: str) -> None:
        if tx in self._closed:
            return
        if len(self._closed) >= 4096 or len(tx) > 128:
            self._overflow = True
        else:
            self._closed.add(tx)
        if self._on_closed:
            self._on_closed(tx)

    def _track_connection(
        self, state: str, generation: int | None, conflict: bool
    ) -> None:
        """A transaction may appear mid-connection, including after Preparing."""
        phase = "active" if state in _ACTIVE else state
        if (
            self._connection_epoch is None
            or conflict
            or phase not in ("preparing", "active")
            or (phase == "preparing" and self._last_phase != phase)
            or (
                self._last_generation is not None
                and generation != self._last_generation
            )
        ):
            self._connection_epoch = uuid4().hex
        # A telemetry gap breaks continuity but must not hide a later replug.
        if phase in ("active", "preparing", "available", "finishing"):
            self._last_phase = phase
        self._last_generation = generation

    def read(self) -> Reading:
        status = self._get(self._status)
        state = (_value(status) or "").lower()
        number = self._get(self._current)
        power_num = self._get(self._power_limit)
        cur_attrs = (
            number.attributes if number and number.state != "unavailable" else {}
        )
        pwr_attrs = (
            power_num.attributes
            if power_num and power_num.state != "unavailable"
            else {}
        )
        cur_session, cur_gen, cur_meta, cur_bad = _ocpp_session_meta(number)
        pwr_session, pwr_gen, pwr_meta, pwr_bad = _ocpp_session_meta(power_num)
        # Compare only valid fields. In Python, True == 1 and 3.0 == 3.
        meta_conflict = (
            cur_bad
            or pwr_bad
            or (
                cur_meta
                and pwr_meta
                and (cur_session != pwr_session or cur_gen != pwr_gen)
            )
        )
        if meta_conflict:
            session, generation = None, None
        elif pwr_meta:
            session, generation = pwr_session, pwr_gen
        else:
            session, generation = cur_session, cur_gen
        # Keep the generation through Preparing -> Charging while session
        # limit entities are unavailable. A conflicting source cannot grant control.
        control = self._get(self._switch)
        switch_tx, switch_gen, switch_meta, switch_bad = _ocpp_session_meta(control)
        fallback = False
        if switch_meta and control is not None:
            attrs = control.attributes
            if switch_bad or (
                generation is not None
                and "charger_generation" in attrs
                and generation != switch_gen
            ):
                meta_conflict = True
            elif not (cur_meta or pwr_meta) or (
                session is None
                and generation == switch_gen
                and not any(
                    state is not None and "transaction_id" in state.attributes
                    for state in (number, power_num)
                    if _value(state) is not None
                )
            ):
                if type(switch_gen) is int:
                    fallback = True
                    session, generation = switch_tx, switch_gen
                elif switch_tx is not None:
                    meta_conflict = True
            elif "transaction_id" in attrs and session != switch_tx:
                meta_conflict = True
            elif session is not None and session == switch_tx and generation is None:
                generation = switch_gen
        active = state in ("charging", "suspendedev", "suspendedevse")
        connected = (
            True
            if active or state == "occupied"
            else False
            if state == "available"
            else None
        )
        charging = (
            state == "charging"
            if active or state in ("available", "preparing", "finishing")
            else None
        )

        # Preparing can advance before or after the transaction arrives.
        # Preserve the epoch only on this forward status transition.
        connection: object = "preparing" if state == "preparing" else connected
        # A conflicting pair must never collapse to the same identity as idle.
        if meta_conflict:
            connection = (
                "conflict",
                cur_session,
                cur_gen,
                pwr_session,
                pwr_gen,
                connected,
            )
        stamps = [
            self._source_stamp(channel, item, self._clock())
            if _has_source_time(item)
            else _state_updated_at(item)
            for channel, item, present in (
                ("current", number, cur_session == session),
                ("power_limit", power_num, pwr_session == session),
                ("switch", control, fallback),
            )
            if session is not None and present and item is not None
        ]
        dated = [stamp for stamp in stamps if stamp is not None]
        transaction_at = (
            min(dated)
            if dated and len(dated) == len(stamps) and max(dated) <= self._clock()
            else None
        )
        valid_gen = generation if type(generation) is int and generation >= 0 else None
        # Status may advance before the numbers clear their old TxProfile.
        if state in ("available", "finishing"):
            for reported in (cur_session, pwr_session, switch_tx):
                self.record_disconnect(reported)
        elif state == "preparing" and self._last_phase == "active":
            self._pause_or_disconnect()
        if state not in _PLUG_PHASES:
            self._interrupted = True
        self._check_paused(state in _ACTIVE)
        if state in _ACTIVE:
            self._interrupted = False
            if session is not None and valid_gen is not None and not meta_conflict:
                self._live = (session, valid_gen)
        if connected or state == "preparing":
            for tx in (cur_session, pwr_session, switch_tx):
                if tx and tx not in self._observed_sessions:
                    if len(tx) > 128 or len(self._observed_sessions) >= 4096:
                        self._overflow = True
                    else:
                        self._observed_sessions.add(tx)
        if session in self._closed or self._overflow:
            meta_conflict = True
            transaction_at = None
        self._track_connection(state, valid_gen, meta_conflict)
        bound = (
            not meta_conflict
            and (active or state == "occupied")
            and session is not None
            and valid_gen is not None
            and status is not None
            and not status.attributes.get("restored")
        )
        # Shared context detects conflicts. Each target must prove membership itself.
        current_bound = (
            bound
            and cur_session == session
            and type(cur_gen) is int
            and not cur_attrs.get("restored")
            and not _invalid_purpose(number)
        )
        power_bound = (
            bound
            and pwr_session == session
            and not pwr_attrs.get("restored")
            and type(pwr_gen) is int
            and not _invalid_purpose(power_num, required=True)
        )
        # A loss of trust invalidates pending requests even if the same
        # transaction and generation reappear on the next observation.
        targets = {
            key
            for key, trusted in (("current", current_bound), ("power", power_bound))
            if trusted
        }
        if self._bound_targets - targets:
            self._identity = None
        self._bound_targets = targets
        if session is not None and (meta_conflict or (connected and not bound)):
            connection = ("untrusted", connection)
        native_watts = None
        address = None
        if self._session_watts is not None:
            address = self._session_address()
            if bound and address and switch_tx == session and switch_gen == valid_gen:
                native_watts = PowerRange(
                    self._session_watts.minimum_w, self._session_watts.maximum_w, 1
                )
            # OCPP's current slider need not reflect an action's TxProfile.
            current_bound = False
        # A forward transition must keep the same transaction, generation and outlet.
        if connection is True and self._identity == (
            session,
            generation,
            "preparing",
            address,
        ):
            self._identity = (session, generation, connection, address)
        context = self._context(session, generation, connection, address)
        return self._reading(
            context,
            connected,
            None,
            charging,
            number,
            cur_attrs.get("confirmed_current") if current_bound else None,
            limit_kind=CurrentLimitKind.ACCEPTED_SESSION_LIMIT
            if current_bound
            else None,
            adjustable=current_bound,
            can_start=(
                not meta_conflict
                and state in ("preparing", "occupied")
                and session is None
            ),
            can_stop=active or (state == "occupied" and session is not None),
            power_limit=power_num,
            power_limit_value=pwr_attrs.get("confirmed_power") if power_bound else None,
            power_adjustable=power_bound,
            native_watts=native_watts,
            status_state=status,
            charger_generation=valid_gen,
            transaction_at=transaction_at,
            transaction_conflict=meta_conflict,
            idle_since=status.last_changed if status and charging is False else None,
        )


class MatterAdapter(Adapter):
    """Matter EVSE. Bind the plug, supply and charge status independently."""

    snapshot_type = MatterSnapshot

    def __init__(
        self,
        hass: HomeAssistant,
        target: Target,
        *,
        plug: str,
        charging: str,
        supply: str,
        current_limit: str | None = None,
        power_limit: str | None = None,
        charge_control: str | None = None,
        power: str | None = None,
        limit_sensors: tuple[LimitSensor, ...] = (),
        allow_manual: bool = False,
        start_supported: bool = False,
        manual_guard: str | None = None,
        phases: int | None = None,
        profile_type: ProfileType | str | None = None,
        power_limit_required: bool = False,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        if manual_guard in (plug, charging, supply):
            raise ValueError("Hand-over must be independent of charging telemetry")
        for entity in (plug, charging, supply):
            _entity(entity, "binary_sensor")
        super().__init__(
            hass,
            target,
            current=current_limit,
            power_limit=power_limit,
            switch=charge_control,
            power=power,
            limit_sensors=limit_sensors,
            allow_manual=allow_manual,
            manual_guard=manual_guard,
            phases=phases,
            profile_type=profile_type,
            power_limit_required=power_limit_required,
            clock=clock,
        )
        self._plug, self._charging, self._supply = plug, charging, supply
        self._start_supported = start_supported is True

    def read(self) -> Reading:
        plug = self._get(self._plug)
        connected = _flag(plug)
        supply = self._get(self._supply)
        enabled = _flag(supply)
        charging_state = self._get(self._charging)
        charging = _flag(charging_state)
        current = self._hass.states.get(self._current) if self._current else None
        power_num = self._get(self._power_limit)
        restored = current is not None and bool(current.attributes.get("restored"))
        if restored:
            current = None
        context = self._context(
            None, connected, plug.last_changed if plug else None, restored
        )
        return self._reading(
            context,
            connected,
            enabled,
            charging,
            current,
            _value(current),
            limit_kind=CurrentLimitKind.USER_MAXIMUM,
            adjustable=connected is True and _value(current) is not None,
            can_start=self._start_supported
            and connected is True
            and enabled is False
            and charging is False,
            can_stop=enabled is True,
            power_limit=power_num,
            power_limit_value=_value(power_num),
            power_adjustable=connected is True and _value(power_num) is not None,
            status_state=supply,
            state_limits=True,
        )
