"""One decision from an external planner, with explicit provenance and feedback."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from .checks import propose_limit
from .interfaces import Charger, EnergyManager
from .model import (
    Action,
    Budget,
    Command,
    Context,
    DeclinedBudget,
    Reason,
    Result,
    Snapshot,
    Target,
    _aware,
)


class Source(StrEnum):
    HSEM = "hsem"
    OPENEMS = "openems"
    EVCC = "evcc"


@dataclass(frozen=True)
class Supply:
    """Fixed AC topology supplied by the host. Only for a known, fixed conversion."""

    phases: int
    volts: int

    def __post_init__(self) -> None:
        if (
            type(self.phases) is not int
            or self.phases not in (1, 3)
            or type(self.volts) is not int
            or self.volts <= 0
        ):
            raise ValueError("Expected one or three phases and positive whole volts")

    def watts(self, amps: int) -> int:
        return amps * self.volts * self.phases


def _integer(raw: object) -> int:
    if type(raw) is int and raw >= 0:
        return raw
    if isinstance(raw, str) and re.fullmatch(r"0|[1-9][0-9]*", raw):
        return int(raw)
    raise ValueError("Expected a non-negative whole number")


@dataclass(frozen=True)
class Ceiling:
    source: Source
    watts: int
    detail: str
    valid_until: datetime | None = None


def hsem(state: str, attributes: Mapping[str, object], supply: Supply) -> Ceiling:
    """Decode a fresh HA current-limit sensor, never its schedule or target power."""
    if state in ("unknown", "unavailable", "0") or attributes.get("restored"):
        return Ceiling(Source.HSEM, 0, "no_permission")
    if attributes.get("unit_of_measurement") != "A":
        raise ValueError("HSEM requires a whole-amp sensor")
    expected = "single_phase" if supply.phases == 1 else "three_phase_balanced"
    if attributes.get("phase_topology") != expected:
        raise ValueError("Unknown, switchable or mismatched HSEM topology")
    return Ceiling(Source.HSEM, supply.watts(_integer(state)), "current_limit")


@dataclass(frozen=True)
class Message:
    """An individual MQTT delivery. The host supplies the receipt time."""

    topic: str
    payload: str
    received_at: datetime
    retained: bool

    def check(self, topic: str, now: datetime, max_age: timedelta) -> None:
        _aware(now)
        _aware(self.received_at)
        if self.topic != topic or self.retained is not False:
            raise ValueError("Wrong topic or retained message")
        if not timedelta(0) <= now - self.received_at < max_age:
            raise ValueError("Stale or future message")


def openems(
    message: Message, *, channel: str, now: datetime, max_age: timedelta
) -> Ceiling:
    """Mirror an explicitly selected ManagedEvcs limit for an offline comparison."""
    if not re.fullmatch(
        r"(?:[^/+#]+/)*edge/[^/+#]+/channel/[^/+#]+/SetChargePowerLimit", channel
    ):
        raise ValueError("Expected a ManagedEvcs SetChargePowerLimit channel")
    message.check(channel, now, max_age)
    return Ceiling(
        Source.OPENEMS,
        _integer(message.payload),
        "SetChargePowerLimit",
        message.received_at + max_age,
    )


def evcc(
    enable: Message,
    maximum: Message | None,
    supply: Supply,
    *,
    prefix: str,
    now: datetime,
    max_age: timedelta,
) -> Ceiling:
    """Decode two setters of an evcc custom charger for one outlet."""
    if not re.fullmatch(r"[^/+#]+(?:/[^/+#]+)*", prefix):
        raise ValueError("Expected a concrete MQTT prefix")
    enable.check(f"{prefix}/enable", now, max_age)
    if enable.payload == "false":
        return Ceiling(Source.EVCC, 0, "disabled", enable.received_at + max_age)
    if enable.payload != "true" or maximum is None:
        raise ValueError("An enabled evcc charger requires a current limit")
    maximum.check(f"{prefix}/maxcurrent", now, max_age)
    return Ceiling(
        Source.EVCC,
        supply.watts(_integer(maximum.payload)),
        "maxcurrent",
        min(enable.received_at, maximum.received_at) + max_age,
    )


def telemetry(source: Source, state: Snapshot) -> dict[str, object]:
    """Local projections for inspection. No network writes."""
    if source is Source.HSEM:
        return {"charger_power_w": state.power_w, "charging": state.charging}
    if source is Source.OPENEMS:
        return {"ActivePower": state.power_w}
    status = None
    if state.connected is False and state.charging is False:
        status = "A"
    elif state.connected is True and state.charging is not None:
        status = "C" if state.charging else "B"
    return {"status": status, "enabled": state.enabled, "power": state.power_w}


@dataclass(frozen=True)
class Feedback:
    decision: Result | DeclinedBudget
    observation: Snapshot | None


class ExternalManager:
    """One context-bound allocation. Create a new instance for a new decision."""

    def __init__(
        self, ceiling: Ceiling, context: Context, *, revision: int, expires_at: datetime
    ) -> None:
        self.ceiling = ceiling
        if ceiling.valid_until is not None:
            expires_at = min(expires_at, ceiling.valid_until)
        self.budget = Budget(context, revision, ceiling.watts, expires_at)
        self._used = False
        self.response: Feedback | None = None

    async def allocate(self, snapshot: Snapshot) -> Budget | None:
        if self._used:
            return None
        self._used = True
        return self.budget

    async def feedback(
        self, result: Result | DeclinedBudget, observation: Snapshot | None
    ) -> None:
        self.response = Feedback(result, observation)


async def negotiate(
    charger: Charger, target: Target, manager: EnergyManager, *, now: datetime
) -> Feedback | None:
    """Run a single decision. Never start, increase a low budget or bypass a guard."""
    _aware(now)
    initial = await charger.snapshot(target)
    budget = await manager.allocate(initial)
    if budget is None:
        return None
    current = await charger.snapshot(target)
    decision: DeclinedBudget | Result
    if (
        budget.context != initial.context
        or budget.context != current.context
        or budget.context.target != target
    ):
        decision = DeclinedBudget(budget, Reason.STALE_CONTEXT)
    elif budget.expires_at <= now:
        decision = DeclinedBudget(budget, Reason.EXPIRED)
    elif not current.capabilities.guarded_send:
        decision = DeclinedBudget(budget, Reason.UNGUARDED)
    elif budget.watts == 0:
        if Action.STOP not in current.capabilities.actions or target.outlet is None:
            decision = DeclinedBudget(budget, Reason.UNSUPPORTED)
        else:
            decision = await charger.apply(
                Command(budget.context, budget.revision, Action.STOP, budget.expires_at)
            )
    else:
        proposed = propose_limit(budget, current, now=now)
        decision = (
            proposed
            if isinstance(proposed, DeclinedBudget)
            else await charger.apply(proposed)
        )
    observation = await charger.snapshot(target)
    await manager.feedback(decision, observation)
    return Feedback(decision, observation)
