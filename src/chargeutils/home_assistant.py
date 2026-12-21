"""In-process Home Assistant adapters. No HA imports or automatic registration."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, DecimalException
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
    Outcome,
    Reason,
    ReportedLimit,
    Result,
    Snapshot,
    Target,
)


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


def _range(state: State | None) -> CurrentRange | None:
    if state is None or state.state == "unavailable":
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


class Handoff(StrEnum):
    NOT_SENT = "not_sent"
    HA_COMPLETED = "ha_completed"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Reading:
    snapshot: Snapshot
    adjustable_current: CurrentRange | None
    reported_power_w: int | None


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
    ) -> None:
        if target.outlet is None:
            raise ValueError("An explicit outlet is required")
        if current is not None:
            _entity(current, "sensor", "number")
        if switch is not None:
            _entity(switch, "switch")
        if power is not None:
            _entity(power, "sensor")
        bound = {current, power, switch}
        self._limit_sensors = tuple(limit_sensors)
        for binding in self._limit_sensors:
            if binding.target not in (target, Target(target.station, None)):
                raise ValueError(
                    "Limit source is outside the configured outlet or station"
                )
            if binding.entity_id in bound:
                raise ValueError("Limit sources must be distinct")
            bound.add(binding.entity_id)
        self.target = target
        self._hass = hass
        self._current = current
        self._switch = switch
        self._power = power
        self._manual = allow_manual is True
        self._lock = asyncio.Lock()
        self._identity: tuple[object, ...] | None = None
        self._since = datetime.now(UTC)

    def _get(self, entity: str | None) -> State | None:
        return self._hass.states.get(entity) if entity else None

    def _context(self, session: str | None, *identity: object) -> Context:
        key = (session, *identity)
        if key != self._identity:
            self._epoch = uuid4().hex
            self._identity = key
            self._since = datetime.now(UTC)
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
            observed_at = _limit_time(current, now)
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
    ) -> Reading:
        now = datetime.now(UTC)
        ma = None
        if current is not None and current.state != "unavailable":
            unit = current.attributes.get("unit_of_measurement")
            if unit in ("A", "mA"):
                ma = _scaled(value, 1000 if unit == "A" else 1)
        if ma is None or ma < 0:
            ma = None
            limit_kind = None
        observations = self._reported_limits(context, current, ma, limit_kind, now)
        actions = set[Action]()
        switch = _flag(self._get(self._switch))
        if switch is False and can_start:
            actions.add(Action.START)
        if switch is True and can_stop:
            actions.add(Action.STOP)
        limits = (
            _range(current)
            if adjustable and self._current and self._current.startswith("number.")
            else None
        )
        power = self._get(self._power)
        watts = None
        reported = None
        if power and _value(power) is not None:
            source = power.attributes.get("source_timestamp")
            unit = power.attributes.get("unit_of_measurement")
            if unit in ("W", "kW"):
                reported = _scaled(power.state, 1000 if unit == "kW" else 1)
            if isinstance(source, str) and reported is not None:
                try:
                    timestamp = datetime.fromisoformat(source)
                except ValueError:
                    pass
                else:
                    if (
                        timestamp.utcoffset() is not None
                        and self._since <= timestamp <= now
                    ):
                        watts = reported
                        now = timestamp
        snapshot = Snapshot(
            context,
            Capabilities(frozenset(actions)),
            now,
            connected,
            enabled,
            charging,
            watts,
            current_limit_ma=ma,
            current_limit_kind=limit_kind,
            limits=observations,
        )
        return Reading(snapshot, limits, reported)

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
        elif command.expires_at <= datetime.now(UTC):
            reason = Reason.EXPIRED
        elif command.action not in state.capabilities.actions:
            reason = Reason.UNSUPPORTED
        return Result(command, Outcome.NOT_SENT, reason=reason)

    async def request_current(self, context: Context, milliamps: int) -> Handoff:
        """Explicit manual current request. Never convert a watt budget to amps."""
        return await self._request(context, None, milliamps)

    async def request_switch(self, context: Context, action: Action) -> Handoff:
        if action is not Action.START and action is not Action.STOP:
            raise ValueError("Expected start or stop")
        return await self._request(context, action, None)

    async def _request(
        self, context: Context, action: Action | None, ma: int | None
    ) -> Handoff:
        if not self._manual:
            return Handoff.NOT_SENT
        async with self._lock:
            reading = self.read()
            if reading.snapshot.context != context:
                return Handoff.NOT_SENT
            data: dict[str, object]
            if action is None:
                limits = reading.adjustable_current
                if not limits or ma is None or not limits.permits(ma):
                    return Handoff.NOT_SENT
                domain, service = "number", "set_value"
                data = {
                    "entity_id": self._current,
                    "value": ma / 1000 if limits.unit == "A" else ma,
                }
            else:
                if action not in reading.snapshot.capabilities.actions:
                    return Handoff.NOT_SENT
                domain, service = (
                    "switch",
                    "turn_on" if action is Action.START else "turn_off",
                )
                data = {"entity_id": self._switch}
            try:
                await self._hass.services.async_call(
                    domain, service, data, blocking=True
                )
            except Exception:
                # A service error can occur after transmission. Never retry implicitly.
                return Handoff.UNKNOWN
            return Handoff.HA_COMPLETED


class OcppAdapter(Adapter):
    """lbbrhzn/ocpp connector status and session current, never station maximum."""

    def __init__(
        self,
        hass: HomeAssistant,
        target: Target,
        *,
        status: str,
        session_current: str | None = None,
        charge_control: str | None = None,
        power: str | None = None,
        limit_sensors: tuple[LimitSensor, ...] = (),
        allow_manual: bool = False,
    ) -> None:
        _entity(status, "sensor")
        if session_current is not None:
            _entity(session_current, "number")
        super().__init__(
            hass,
            target,
            current=session_current,
            switch=charge_control,
            power=power,
            limit_sensors=limit_sensors,
            allow_manual=allow_manual,
        )
        if any(binding.entity_id == status for binding in self._limit_sensors):
            raise ValueError("Connector status cannot be a limit source")
        self._status = status

    def read(self) -> Reading:
        status = self._get(self._status)
        state = (_value(status) or "").lower()
        number = self._get(self._current)
        attrs = number.attributes if number and number.state != "unavailable" else {}
        tx = attrs.get("transaction_id")
        session = (
            str(tx)
            if isinstance(tx, (int, str))
            and not isinstance(tx, bool)
            and str(tx).strip()
            else None
        )
        generation = attrs.get("charger_generation")
        active = state in ("charging", "suspendedev", "suspendedevse")
        connected = (
            True
            if active or state == "occupied"
            else False
            if state == "available"
            else None
        )
        charging = state == "charging" if active or state == "available" else None
        bound = (
            (active or state == "occupied")
            and session is not None
            and type(generation) is int
            and generation >= 0
            and status is not None
            and not status.attributes.get("restored")
            and not attrs.get("restored")
            # In 0.15 only default profiles declare a purpose. If a source
            # declares either alias, all supplied values must agree.
            and all(
                attrs[key] == "TxProfile"
                for key in ("profile_purpose", "charging_profile_purpose")
                if key in attrs
            )
        )
        # A loss of trust invalidates pending requests even if the same
        # transaction and generation reappear on the next observation.
        context = self._context(session, generation, connected, bound)
        return self._reading(
            context,
            connected,
            None,
            charging,
            number,
            attrs.get("confirmed_current") if bound else None,
            limit_kind=CurrentLimitKind.ACCEPTED_SESSION_LIMIT if bound else None,
            adjustable=bound,
            can_start=state in ("preparing", "occupied") and session is None,
            can_stop=active or (state == "occupied" and session is not None),
        )


class MatterAdapter(Adapter):
    """Matter EVSE. Bind the plug, supply and charge status independently."""

    def __init__(
        self,
        hass: HomeAssistant,
        target: Target,
        *,
        plug: str,
        charging: str,
        supply: str,
        current_limit: str | None = None,
        charge_control: str | None = None,
        power: str | None = None,
        limit_sensors: tuple[LimitSensor, ...] = (),
        allow_manual: bool = False,
        start_supported: bool = False,
    ) -> None:
        for entity in (plug, charging, supply):
            _entity(entity, "binary_sensor")
        super().__init__(
            hass,
            target,
            current=current_limit,
            switch=charge_control,
            power=power,
            limit_sensors=limit_sensors,
            allow_manual=allow_manual,
        )
        self._plug, self._charging, self._supply = plug, charging, supply
        self._start_supported = start_supported is True

    def read(self) -> Reading:
        plug = self._get(self._plug)
        connected = _flag(plug)
        enabled = _flag(self._get(self._supply))
        charging = _flag(self._get(self._charging))
        current = self._get(self._current)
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
        )
