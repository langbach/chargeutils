"""In-process Home Assistant adapters. No HA imports or automatic registration."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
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

_LOGGER = logging.getLogger(__name__)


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


def _source_time(state: State | None) -> datetime | None:
    if state is None:
        return None
    source = state.attributes.get("source_timestamp")
    if not isinstance(source, str):
        return None
    try:
        timestamp = datetime.fromisoformat(source)
    except ValueError:
        return None
    return timestamp if timestamp.utcoffset() is not None else None


def _changed_at(state: State | None) -> datetime | None:
    """Only for values carried by the state itself, never a confirmed_* attribute."""
    if state is None or _value(state) is None or "source_timestamp" in state.attributes:
        return None
    changed = state.last_changed
    return changed if changed.utcoffset() is not None else None


def _state_updated_at(state: State | None) -> datetime | None:
    if state is None:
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


class StartEvidence(StrEnum):
    """Observations since sending an OCPP start, including during the call."""

    IDLE = "idle"
    SESSION = "session"
    GAP = "gap"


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
    plugged: bool | None = None
    plugged_since: datetime | None = None
    cable_epoch: str | None = None
    evse_suspended: bool = False
    finishing: bool = False
    phases: int | None = None

    @property
    def watts_per_amp(self) -> int | None:
        return amps_to_watts(1, phases=self.phases)

    @property
    def applied_ma(self) -> int | None:
        if self.profile_type is ProfileType.WATTS:
            if self.confirmed_power_limit_w is None or not self.watts_per_amp:
                return None
            return self.confirmed_power_limit_w * 1000 // self.watts_per_amp
        return self.snapshot.current_limit_ma

    @property
    def maximum_ma(self) -> int | None:
        return self.setting_ma(None)

    def setting_ma(self, ceiling_ma: int | None) -> int | None:
        """Highest supported positive setting within the ceiling, if any."""
        current = self.adjustable_current
        if current:
            ma = current.maximum_ma
            if ceiling_ma is not None:
                ma = min(ma, ceiling_ma)
            ma -= (ma - current.minimum_ma) % current.step_ma
            return ma if current.permits(ma) else None
        power = self.adjustable_power
        if power and self.watts_per_amp:
            watts = power.maximum_w
            if ceiling_ma is not None:
                watts = min(watts, ceiling_ma // 1000 * self.watts_per_amp)
            value = watt_limit_for_ceiling(watts, phases=self.phases, power_range=power)
            if value is not None:
                return value // self.watts_per_amp * 1000
        return None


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


class MatterSnapshot(HASnapshot):
    """Matter controls permission to charge, independently of demand."""

    @classmethod
    def operation_for(cls, action: Action) -> Operation:
        if action is Action.START:
            return Operation.ENABLE_CHARGING
        if action is Action.STOP:
            return Operation.DISABLE_CHARGING
        raise ValueError("Expected start or stop")


@dataclass(frozen=True)
class LimitSensor:
    """Explicit read-only binding to a maximum, never to measured consumption."""

    entity_id: str
    target: Target

    def __post_init__(self) -> None:
        _entity(self.entity_id, "sensor")


def _limit_time(state: State, now: datetime) -> datetime | None:
    raw = state.attributes.get("source_timestamp")
    if not isinstance(raw, str):
        return None
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return stamp if stamp.utcoffset() is not None and stamp <= now else None


def _sensor_limit(
    binding: LimitSensor, state: State | None, now: datetime
) -> ReportedLimit | None:
    if state is None or state.attributes.get("restored"):
        return None
    unit = state.attributes.get("unit_of_measurement")
    if unit not in ("A", "mA", "kW", "W"):
        return None
    value = _scaled(_value(state), 1000 if unit in ("A", "kW") else 1)
    if value is None or value < 0:
        return None
    return ReportedLimit(
        target=binding.target,
        value=value,
        unit=LimitUnit.WATT if unit in ("W", "kW") else LimitUnit.MILLIAMPERE,
        meaning=LimitMeaning.REPORTED_MAXIMUM,
        source=binding.entity_id,
        observed_at=_limit_time(state, now),
    )


class Adapter:
    """Bind one outlet. Only explicitly enabled, human-initiated requests can write."""

    snapshot_type = HASnapshot

    def __init__(
        self,
        hass: HomeAssistant,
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
        self._start_evidence: StartEvidence | None = None
        self._resume_from: Reading | None = None
        self._resume_address: tuple[str, int, int] | None = None
        self._cable_epoch: str | None = None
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
            self._resume_from = None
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
        status_state: State | None = None,
        charger_generation: int | None = None,
        state_limits: bool = False,
        plugged_since: datetime | None = None,
        transaction_at: datetime | None = None,
        transaction_conflict: bool = False,
        idle_since: datetime | None = None,
    ) -> Reading:
        now = self._clock()
        status = (_value(status_state) or "").lower()
        plugged = connected
        if isinstance(self, OcppAdapter):
            if status in ("preparing", "finishing"):
                plugged = True
            if plugged is not True:
                self._cable_epoch = None
                self._resume_from = None
            elif self._cable_epoch is None:
                self._cable_epoch = uuid4().hex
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
                measured_at = stamp or power.last_changed
                if measured_at < idle_since:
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
            plugged=plugged,
            plugged_since=plugged_since,
            cable_epoch=context.epoch if state_limits else self._cable_epoch,
            evse_suspended=status == "suspendedevse",
            finishing=status == "finishing",
            phases=self._phases,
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
            self._resume_from = None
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
        """Return the W = A * phases * 230 setpoint for ceiling_w, or None if refused."""
        current_reading = reading if reading is not None else self.read()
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
        """Explicit W path (W = A * phases * 230 <= ceiling_w). Never sends amps."""
        return await self.dispatch(context, ceiling_w=ceiling_w)

    async def request_power_for_amps(
        self, context: Context, amps: int, *, ceiling_w: int | None = None
    ) -> Handoff:
        """Convert whole amps to W = A * phases * 230 and send over the W path."""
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
        if (
            not switch
            or switch.state != "off"
            or switch.attributes.get("transaction_id", False) is not None
        ):
            return None
        return self._outlet_address(switch)

    @staticmethod
    def _outlet_address(switch: State) -> tuple[str, int, int] | None:
        attrs = switch.attributes
        cpid, port, generation = (
            attrs.get("devid"),
            attrs.get("conn_id"),
            attrs.get("charger_generation"),
        )
        if (
            not isinstance(cpid, str)
            or not cpid
            or cpid.strip() != cpid
            or type(port) is not int
            or port < 1
            or type(generation) is not int
            or generation < 0
        ):
            return None
        return cpid, port, generation

    def owns_resume(self, before: Reading) -> bool:
        """Only the same uninterrupted handover can reuse a controlled stop."""
        return self._resume_from is before

    @property
    def start_evidence(self) -> StartEvidence | None:
        return self._start_evidence

    @property
    def start_reserved(self) -> bool:
        return self._start_in_flight or (
            self._start_until is not None and self._clock() < self._start_until
        )

    async def dispatch(
        self,
        context: Context,
        *,
        action: Action | None = None,
        ma: int | None = None,
        ceiling_w: int | None = None,
        id_tag: str | None = None,
        hold: bool = False,
        limit_amps: int | None = None,
        limit_watts: int | None = None,
        resume_from: Reading | None = None,
        still_valid: Callable[[Reading], bool] | None = None,
        on_send: Callable[[Reading, int | None, datetime], None] | None = None,
    ) -> Handoff:
        """Register the actual setpoint and baseline synchronously under the lock."""
        if sum(x is not None for x in (action, ma, ceiling_w)) + hold != 1:
            return Handoff.NOT_SENT
        if hold and not isinstance(self, OcppAdapter):
            return Handoff.NOT_SENT
        permission = self._permission()
        if permission is None:
            return Handoff.NOT_SENT
        starting = action is Action.START and isinstance(self, OcppAdapter)
        sequence = self._start_sequence
        limited = limit_amps is not None or limit_watts is not None
        if limited and (
            not starting or (limit_amps is not None and limit_watts is not None)
        ):
            return Handoff.NOT_SENT
        if resume_from is not None and not (
            isinstance(self, OcppAdapter) and (limited or action is Action.STOP)
        ):
            return Handoff.NOT_SENT
        if starting and self.start_reserved:
            return Handoff.NOT_SENT
        address = None
        if id_tag is not None and (
            not starting
            or not isinstance(id_tag, str)
            or not 1 <= len(id_tag) <= 20
            or not id_tag.isprintable()
            or id_tag.strip() != id_tag
        ):
            return Handoff.NOT_SENT
        if id_tag is not None or limited:
            address = self._start_address()
            if address is None:
                return Handoff.NOT_SENT

        def eligible(live: Reading) -> bool:
            if live.snapshot.context != context:
                return False
            current, power = live.adjustable_current, live.adjustable_power
            if hold:
                return bool(
                    (current and current.minimum_ma == 0)
                    or (power and power.minimum_w == 0)
                )
            if ceiling_w is not None:
                return self.resolve_power_limit(ceiling_w, live) is not None
            if ma is not None:
                return bool(current and current.permits(ma))
            if resume_from is not None:
                if (
                    live.cable_epoch is None
                    or live.cable_epoch != resume_from.cable_epoch
                    or live.charger_generation != resume_from.charger_generation
                    or live.transaction_conflict
                ):
                    return False
                if starting:
                    if (
                        self._resume_from is not resume_from
                        or context.session_id is not None
                    ):
                        return False
                elif (
                    not live.evse_suspended
                    or context != resume_from.snapshot.context
                    or context.session_id is None
                ):
                    return False
            if limited:
                if limit_amps is not None:
                    if (
                        type(limit_amps) is not int
                        or limit_amps <= 0
                        or live.profile_type is not ProfileType.AMPS
                    ):
                        return False
                elif (
                    type(limit_watts) is not int
                    or limit_watts <= 0
                    or live.profile_type is not ProfileType.WATTS
                    or self._profile_type is not ProfileType.WATTS
                    or not live.watts_per_amp
                    or limit_watts % live.watts_per_amp
                ):
                    return False
                if resume_from is not None and live.finishing:
                    return True
            return (
                action is Action.START or action is Action.STOP
            ) and action in live.snapshot.capabilities.actions

        # A queued request must be eligible both before and after the wait.
        if not eligible(self.read()):
            return Handoff.NOT_SENT
        async with self._lock:
            if permission != self._permission():
                # Manual control was disabled or the outlet was not handed over.
                return Handoff.NOT_SENT
            if (
                starting
                and resume_from is not None
                and (
                    self._start_address() != address or address != self._resume_address
                )
            ):
                # The queued destination disappeared or changed. A restored
                # address alone cannot prove this is still the same plug-in.
                self._resume_from = None
                return Handoff.NOT_SENT
            reading = self.read()
            # A request queued before another start cannot outlive its reservation.
            if starting and self._start_sequence != sequence:
                return Handoff.NOT_SENT
            if still_valid is not None and not still_valid(reading):
                return Handoff.NOT_SENT
            if not eligible(reading):
                return Handoff.NOT_SENT
            watts = None
            data: dict[str, object]
            if hold:
                domain, service = "number", "set_value"
                entity = self._current
                if reading.adjustable_power:
                    watts = 0
                    entity = self._power_limit
                data = {"entity_id": entity, "value": 0}
            elif ceiling_w is not None:
                watts = self.resolve_power_limit(ceiling_w, reading)
                if watts is None or self._power_limit is None:
                    return Handoff.NOT_SENT
                domain, service = "number", "set_value"
                data = {"entity_id": self._power_limit, "value": watts}
            elif action is None:
                limits = reading.adjustable_current
                if not limits or ma is None or not limits.permits(ma):
                    return Handoff.NOT_SENT
                domain, service = "number", "set_value"
                data = {
                    "entity_id": self._current,
                    "value": ma / 1000 if limits.unit == "A" else ma,
                }
            elif address is not None:
                if (
                    self._start_address() != address
                    or reading.charger_generation is None
                ):
                    return Handoff.NOT_SENT
                domain, service = "ocpp", "start_transaction"
                data = {"devid": address[0], "conn_id": address[1]}
                if id_tag is not None:
                    data["id_tag"] = id_tag
                if limit_amps is not None:
                    data["limit_amps"] = limit_amps
                if limit_watts is not None:
                    watts = limit_watts
                    data["limit_watts"] = watts
            else:
                domain, service = (
                    "switch",
                    "turn_on" if action is Action.START else "turn_off",
                )
                data = {"entity_id": self._switch}
            if on_send is not None:
                on_send(reading, watts, self._clock())
            if on_send is not None or still_valid is not None:
                # A public callback can synchronously change HA state.
                live = self.read()
                if (
                    (address is not None and self._start_address() != address)
                    or not eligible(live)
                    or live.adjustable_current != reading.adjustable_current
                    or live.adjustable_power != reading.adjustable_power
                    or live.snapshot.capabilities != reading.snapshot.capabilities
                ):
                    return Handoff.NOT_SENT
            if permission != self._permission():
                return Handoff.NOT_SENT
            if action is Action.STOP:
                self._resume_from = resume_from
                control = self._get(self._switch)
                self._resume_address = (
                    self._outlet_address(control) if control else None
                )
                self._start_evidence = None
            if starting:
                self._start_evidence = StartEvidence.IDLE
                self._start_in_flight = True
                self._start_sequence += 1
                # Reserve the attempt under the dispatch lock, including ambiguous
                # service failures. Never retain the ID tag in the adapter.
                self._start_until = self._clock() + timedelta(seconds=90)
            try:
                await self._hass.services.async_call(
                    domain, service, data, blocking=True
                )
            except Exception as err:
                # A service error can occur after transmission. Never retry implicitly.
                # A start error can quote the ID tag, so log only its type.
                _LOGGER.warning(
                    "%s.%s failed with an unknown outcome: %s",
                    domain,
                    service,
                    type(err).__name__
                    if action is Action.START
                    else f"{type(err).__name__}: {err}",
                )
                return Handoff.UNKNOWN
            finally:
                if starting:
                    self._start_in_flight = False
            return Handoff.HA_COMPLETED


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


_SESSION_STATES = ("charging", "suspendedev", "suspendedevse")
_ACTIVE = (*_SESSION_STATES, "occupied")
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

    def _observe_start(self, state: str, prior: str = "") -> None:
        if self._start_evidence is None:
            return
        if state not in _PLUG_PHASES or (prior and prior not in _PLUG_PHASES):
            self._start_evidence = StartEvidence.GAP
        elif self._start_evidence is StartEvidence.IDLE and (
            state in _SESSION_STATES
            or prior in _SESSION_STATES
            or _flag(self._get(self._switch))
            or any(
                _ocpp_session_meta(self._get(entity))[0]
                for entity in (self._switch, self._current, self._power_limit)
            )
        ):
            self._start_evidence = StartEvidence.SESSION
        else:
            return
        # Revoke even a retry already queued on the dispatch lock.
        self._resume_from = None

    def observe_status(self, state: str, previous: str | None = None) -> None:
        """Observe queued transitions even if the latest live state is newer."""
        state = state.lower()
        # A queued plug event can arrive after the next transaction started.
        # Repeated Preparing updates and plugs after a disconnect are not evidence
        # of another replug. Faults and reservations can mask a disconnect.
        prior = (previous or "").lower()
        self._observe_start(state, prior)
        if state not in _PLUG_PHASES:
            self._interrupted = True
            self._cable_epoch = None
            self._resume_from = None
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
            self._retire_sessions(None, unplugged=state == "available")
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
            self._retire_sessions(None)

    def _check_paused(self, active: bool) -> None:
        """Retire a paused transaction as soon as it is no longer reported."""
        if self._paused is None:
            return
        reported = self._reported_transaction()
        if reported == self._live and not self._interrupted:
            if active:
                self._paused = None
        elif reported[0] in (None, self._paused):
            self._retire_sessions(self._paused)
        else:
            # The new transaction may already be known. Retire only the old one.
            self._connection_epoch = None
            self._retire(self._paused)
            self._observed_sessions.discard(self._paused)
            self._paused = None

    def record_disconnect(self, reported: str | None = None) -> None:
        """Invalidate the last profile even when the status callback was delayed."""
        self._retire_sessions(reported, unplugged=True)

    def _retire_sessions(
        self, reported: str | None, *, unplugged: bool = False
    ) -> None:
        # Finishing retires the profile, but the cable can still be in.
        if unplugged:
            self._cable_epoch = None
            self._resume_from = None
        if unplugged or self._start_evidence is StartEvidence.SESSION:
            # The start was used, or its car has left.
            self._start_until = None
        self._connection_epoch = None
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
        self._observe_start(state)
        active = state in _SESSION_STATES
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
        if connected and self._identity == (session, generation, "preparing"):
            self._identity = (session, generation, connected)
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
            if "source_timestamp" in item.attributes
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
                self._retire_sessions(reported, unplugged=state == "available")
        elif state == "preparing" and self._last_phase == "active":
            self._pause_or_disconnect()
        if state not in _PLUG_PHASES:
            self._interrupted = True
        self._check_paused(state in _ACTIVE)
        if state in _ACTIVE:
            self._interrupted = False
            if session is not None and valid_gen is not None and not meta_conflict:
                self._live = (session, valid_gen)
                if (
                    self._resume_from
                    and self._resume_from.snapshot.context.session_id != session
                ):
                    self._resume_from = None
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
        context = self._context(session, generation, connection)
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
            plugged_since=plug.last_changed if plug else None,
        )
