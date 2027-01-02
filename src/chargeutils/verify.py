"""Judge whether a manual request had its intended effect. Pure, no clock, no I/O.

HA completing a service call proves only that HA returned. This module keeps
four facts apart: HA reply, protocol acceptance, offered limit and measured
power. A re-read of the same old value is not evidence, and a verdict never
proves causality on its own.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from enum import StrEnum

from .home_assistant import (
    EntityContext,
    EntityReading,
    Handoff,
    HASnapshot,
    OcppSnapshot,
    PermissionSnapshot,
    ProfileType,
    Reading,
    _whole_watts,
)
from .model import Action, Context, Outcome, Snapshot, _aware


class Verdict(StrEnum):
    CONFIRMED = "confirmed"
    PENDING = "pending"
    NOT_CONFIRMED = "not_confirmed"
    CONTEXT_CHANGED = "context_changed"
    UNKNOWN = "unknown"


class ProtocolStatus(StrEnum):
    """Protocol-level acknowledgement, strictly distinct from an HA service reply."""

    ACCEPTED = "accepted"
    REJECTED = "rejected"
    UNKNOWN = "unknown"
    NOT_OBSERVED = "not_observed"
    NOT_SENT = "not_sent"


class PowerEvidence(StrEnum):
    """Classification of fresh measured power with verified source time."""

    WITHIN_LIMIT = "within_limit"
    ABOVE_LIMIT = "above_limit"
    CHARGING = "charging"
    IDLE = "idle"
    UNKNOWN = "unknown"


def protocol_status_from_outcome(outcome: Outcome) -> ProtocolStatus:
    """Map a guarded Charger.apply Outcome to ProtocolStatus."""
    return {
        Outcome.ACCEPTED: ProtocolStatus.ACCEPTED,
        Outcome.REJECTED: ProtocolStatus.REJECTED,
        Outcome.UNKNOWN: ProtocolStatus.UNKNOWN,
        Outcome.NOT_SENT: ProtocolStatus.NOT_SENT,
    }[outcome]


@dataclass(frozen=True)
class Sample:
    """One observation with explicit source timestamps and offered watt limit."""

    snapshot: Snapshot
    source_at: datetime | None = None
    updated_at: datetime | None = None
    power_source_at: datetime | None = None
    offered_power_w: int | None = None
    charger_generation: int | None = None
    changed_at: datetime | None = None
    transaction_at: datetime | None = None
    transaction_conflict: bool = False
    connection_epoch: str | None = None
    phase_setting: int | None = None
    phase_updated_at: datetime | None = None
    phase_count_unconfirmed: bool = False
    phase_control_state: str | None = None

    def __post_init__(self) -> None:
        for stamp in (
            self.source_at,
            self.updated_at,
            self.power_source_at,
            self.changed_at,
            self.transaction_at,
            self.phase_updated_at,
        ):
            if stamp is not None:
                _aware(stamp)
        if self.offered_power_w is not None and (
            type(self.offered_power_w) is not int or self.offered_power_w < 0
        ):
            raise ValueError("Offered power limit must be a non-negative integer")
        if self.charger_generation is not None and (
            type(self.charger_generation) is not int or self.charger_generation < 0
        ):
            raise ValueError("Charger generation must be a non-negative integer")


def sample_from_reading(reading: Reading, *, for_action: bool = False) -> Sample:
    """Convert a Home Assistant Reading into a Sample with explicit timestamps."""
    # A status event cannot date either limit. The selected number dates only
    # its own unit. Keep the meter timestamp independent of the context read.
    if isinstance(reading, EntityReading):
        # Only the actual write target can acknowledge a mapped request.
        # An independent site limit or permission sensor is display-only.
        return Sample(
            snapshot=replace(
                reading.snapshot,
                limits=(),
                current_limit_ma=reading.control_ma,
                enabled=reading.control_enabled,
                power_w=reading.reported_power_w,
            ),
            source_at=(
                reading.status_updated_at if for_action else reading.limit_updated_at
            ),
            offered_power_w=reading.confirmed_power_limit_w,
            power_source_at=reading.power_source_at,
            phase_setting=reading.phase_setting,
            phase_control_state=reading.phase_control_state,
            phase_updated_at=reading.phase_updated_at,
            phase_count_unconfirmed=reading.phase_count_unconfirmed,
        )
    watts = reading.profile_type is ProfileType.WATTS
    return Sample(
        snapshot=replace(
            reading.snapshot,
            observed_at=reading.read_at or reading.snapshot.observed_at,
            charging=reading.snapshot.charging if for_action else None,
            enabled=reading.snapshot.enabled if for_action else None,
            current_limit_kind=reading.snapshot.current_limit_kind
            if not for_action and reading.profile_type is ProfileType.AMPS
            else None,
            limits=(),
            current_limit_ma=(
                reading.snapshot.current_limit_ma
                if not for_action and reading.profile_type is ProfileType.AMPS
                else None
            ),
        ),
        source_at=reading.status_source_at if for_action else reading.limit_source_at,
        updated_at=(
            reading.status_updated_at if for_action else reading.limit_updated_at
        ),
        changed_at=reading.status_changed_at
        if for_action
        else reading.limit_changed_at,
        power_source_at=reading.power_source_at,
        offered_power_w=reading.confirmed_power_limit_w
        if watts and not for_action
        else None,
        charger_generation=reading.charger_generation,
        transaction_at=reading.transaction_at if for_action else None,
        transaction_conflict=reading.transaction_conflict,
        connection_epoch=reading.connection_epoch,
    )


@dataclass(frozen=True)
class Request:
    """The actual setpoint or switch operation handed to HA."""

    context: Context
    sent_at: datetime
    deadline: datetime
    action: Action | None = None
    milliamps: int | None = None
    watts: int | None = None
    prior_session_ids: frozenset[str] = frozenset()
    expected_session_id: str | None = None
    charger_generation: int | None = None
    baseline: Sample | Snapshot | None = None
    phases: int | None = None
    converted_w: int | None = None

    def __post_init__(self) -> None:
        _aware(self.sent_at)
        _aware(self.deadline)
        chosen = sum(
            item is not None
            for item in (self.action, self.milliamps, self.watts, self.phases)
        )
        if chosen != 1:
            raise ValueError("Set one action, current, power or phase count")
        if self.phases is not None and (
            type(self.phases) is not int or self.phases not in (1, 3)
        ):
            raise ValueError("Expected 1 or 3 phases")
        if self.action is not None and self.action not in (Action.START, Action.STOP):
            raise ValueError("Expected start or stop")
        if self.milliamps is not None and (
            type(self.milliamps) is not int or self.milliamps <= 0
        ):
            raise ValueError("Milliamps must be positive")
        if self.watts is not None and (type(self.watts) is not int or self.watts <= 0):
            raise ValueError("Watts must be positive")
        if self.converted_w is not None and (
            type(self.converted_w) is not int or self.converted_w <= 0
        ):
            raise ValueError("Converted watts must be positive")
        if self.deadline <= self.sent_at:
            raise ValueError("The deadline must follow the send time")
        if self.charger_generation is not None and (
            type(self.charger_generation) is not int or self.charger_generation < 0
        ):
            raise ValueError("Charger generation must be a non-negative integer")
        if (
            self.expected_session_id is not None
            and not self.expected_session_id.strip()
        ):
            raise ValueError("Expected session ID cannot be blank")

    @classmethod
    def for_entity(
        cls,
        before: EntityReading,
        sent_at: datetime,
        deadline: datetime,
        native: int | bool,
        action: Action | None,
        phases: int | None = None,
    ) -> Request:
        """Date the actual write target, including the native limit for clear."""
        operation = action if action in (Action.START, Action.STOP) else None
        ma = watts = converted = None
        if operation is None and phases is None:
            if before.adjustable_current:
                ma = native
                if before.watts_per_amp:
                    converted = _whole_watts(ma, before.watts_per_amp) or None
            else:
                watts = native
        return cls(
            before.snapshot.context,
            sent_at,
            deadline,
            action=operation,
            milliamps=ma,
            watts=watts,
            phases=phases,
            converted_w=converted,
            baseline=sample_from_reading(before, for_action=operation is not None),
        )


@dataclass(frozen=True)
class Assessment:
    """Separated evidence for one manual request."""

    verdict: Verdict
    ha_reply: Handoff | None
    protocol_acceptance: ProtocolStatus
    offered_limit_ma: int | None
    offered_limit_w: int | None
    measured_power_w: int | None
    power_evidence: PowerEvidence
    bound_context: Context | None = None


def _as_sample(item: Snapshot | Sample) -> Sample:
    # An HA read time (or a meter time) cannot date status or current.
    if isinstance(item, HASnapshot):
        return Sample(item)
    return (
        item if isinstance(item, Sample) else Sample(item, changed_at=item.observed_at)
    )


def _target_value(request: Request, sample: Sample) -> int | bool | None:
    if request.phases is not None:
        return sample.phase_setting
    if request.milliamps is not None:
        return sample.snapshot.current_limit_ma
    if request.watts is not None:
        return sample.offered_power_w
    if isinstance(sample.snapshot, PermissionSnapshot):
        return sample.snapshot.enabled
    if isinstance(sample.snapshot, OcppSnapshot):
        # _bind_start already checked session identity, generation and timing.
        # An idle or suspended connector cannot prove that a transaction ended.
        if (
            request.action is Action.START
            and request.context.session_id is None
            and sample.snapshot.context.session_id is not None
            and sample.snapshot.connected is True
        ):
            return True
        return None
    return sample.snapshot.charging


class ObservationWindow:
    """Fold chronological observations into bounded evidence for one dispatch."""

    def __init__(self, request: Request, pre: Sequence[Sample] = ()) -> None:
        self.request = request
        self.context: Context | None = request.context
        self._active_phases = (
            request.context.active_phases
            if isinstance(request.context, EntityContext)
            else None
        )
        self._generation = request.charger_generation
        self._prior = set(request.prior_session_ids)
        self._baseline = (
            None if request.baseline is None else _as_sample(request.baseline)
        )
        if self._baseline and self._baseline.snapshot.context.session_id is not None:
            self._prior.add(self._baseline.snapshot.context.session_id)
        for sample in pre:
            ctx = sample.snapshot.context
            if ctx.target == request.context.target and ctx.session_id is not None:
                self._prior.add(ctx.session_id)
            if ctx == request.context and (
                self._baseline is None
                or sample.snapshot.observed_at > self._baseline.snapshot.observed_at
            ):
                self._baseline = sample
        if self._baseline is not None and self._generation is None:
            self._generation = self._baseline.charger_generation
        self._connection_epoch = (
            self._baseline.connection_epoch if self._baseline else None
        )
        self._ocpp = bool(
            self._baseline and isinstance(self._baseline.snapshot, OcppSnapshot)
        )
        self._permission_switch = (
            type(self._baseline.snapshot)
            if self._baseline
            and isinstance(self._baseline.snapshot, PermissionSnapshot)
            else None
        )
        self._reset_evidence()

    def _reset_evidence(self) -> None:
        self._matched = False
        self._latest: Sample | None = None
        self._limit_time = self._power_time = self.request.sent_at
        self._power: int | None = None

    def _bind_switch_phases(self, sample: Sample, active: int | None) -> bool:
        baseline = self._baseline
        if (
            baseline is None
            or baseline.phase_count_unconfirmed
            or sample.phase_count_unconfirmed
            or sample.phase_setting != baseline.phase_setting
            or sample.phase_control_state != baseline.phase_control_state
        ):
            return False

        # Idle and unknown both read as None. START can gain a count once,
        # STOP can lose it once. Remember the transition for later samples.
        if active == self._active_phases:
            return True
        if self.request.action is Action.START:
            if self._active_phases is not None:
                return False
        elif active is not None:
            return False
        self._active_phases = active
        return True

    def _bind(self, sample: Sample) -> Context | None:
        req = self.request
        ctx = sample.snapshot.context
        if isinstance(ctx, EntityContext) and isinstance(req.context, EntityContext):
            if req.action is not None and not self._bind_switch_phases(
                sample, ctx.active_phases
            ):
                return None
            if req.phases is not None or req.action is not None:
                # Compare the rest of the dispatch context, including its epoch.
                ctx = replace(ctx, active_phases=req.context.active_phases)
        if sample.transaction_conflict or (
            self._connection_epoch is not None
            and sample.connection_epoch != self._connection_epoch
        ):
            return None
        if (
            self._permission_switch
            and type(sample.snapshot) is not self._permission_switch
        ):
            return None
        if isinstance(sample.snapshot, PermissionSnapshot):
            self._permission_switch = type(sample.snapshot)
        if isinstance(sample.snapshot, OcppSnapshot):
            self._ocpp = True
        if self._ocpp and not isinstance(sample.snapshot, OcppSnapshot):
            return None
        if req.expected_session_id is not None and ctx.session_id not in (
            None,
            req.expected_session_id,
        ):
            return None
        if (
            self._generation is not None
            and sample.charger_generation != self._generation
        ):
            return None
        if self._generation is None:
            self._generation = sample.charger_generation
        if (
            self._permission_switch
            or req.action is not Action.START
            or req.context.session_id is not None
        ):
            return ctx if ctx == req.context else None
        if ctx.target != req.context.target or sample.snapshot.connected is False:
            return None
        bound = self._bind_start(sample, ctx)
        if bound is not None and self._connection_epoch is None:
            self._connection_epoch = sample.connection_epoch
        return bound

    def _bind_start(self, sample: Sample, ctx: Context) -> Context | None:
        req = self.request
        if isinstance(sample.snapshot, OcppSnapshot):
            self._ocpp = True
            # Recheck the proof even after binding. A replay can keep the same ID.
            if ctx.session_id is None:
                if self.context != req.context:
                    return None
                return (
                    self.context
                    if ctx == req.context or self._connection_epoch is not None
                    else None
                )
            if (
                self._connection_epoch is None
                or sample.charger_generation is None
                or sample.transaction_at is None
                or not req.sent_at
                < sample.transaction_at
                <= sample.snapshot.observed_at
            ):
                return None
        if ctx == self.context:
            return ctx
        if self.context != req.context or ctx.session_id is None:
            return None
        if ctx.session_id in self._prior:
            return None
        return ctx

    def observe_transaction_end(
        self, context: Context, *, ended_at: datetime, observed_at: datetime
    ) -> None:
        """Accept only a positively identified end event from a trusted backend."""
        _aware(ended_at)
        _aware(observed_at)
        req = self.request
        if (
            self._ocpp
            and req.action is Action.STOP
            and context.session_id is not None
            and context == self.context == req.context
            and req.expected_session_id in (None, context.session_id)
            and req.sent_at < ended_at <= observed_at <= req.deadline
        ):
            self._matched = True
            self._limit_time = observed_at

    def observe(self, sample: Sample) -> None:
        req = self.request
        observed = sample.snapshot.observed_at
        if self.context is None or not req.sent_at < observed <= req.deadline:
            return
        context = self._bind(sample)
        if context != self.context:
            self.context = context
            self._reset_evidence()
        if context is None:
            return

        if context.session_id is None and (
            req.expected_session_id is not None
            or (req.action is Action.START and self._ocpp)
        ):
            return

        power_at = sample.power_source_at
        if (
            sample.snapshot.power_w is not None
            and power_at is not None
            and self._power_time < power_at <= observed
        ):
            self._power_time = power_at
            self._power = sample.snapshot.power_w

        value = _target_value(req, sample)
        if value is None:
            return
        # A bound transaction can begin while Occupied remains unchanged.
        transaction_start = (
            isinstance(sample.snapshot, OcppSnapshot)
            and req.action is Action.START
            and self._baseline is not None
            and self._baseline.snapshot.connected is True
            and self._baseline.snapshot.context == req.context
            and sample.snapshot.charging == self._baseline.snapshot.charging
        )
        stamp = sample.transaction_at if transaction_start else sample.source_at
        if req.phases is not None:
            stamp = sample.phase_updated_at
        if stamp is None:
            # Only a state transition can use last_changed. Attribute updates
            # never date a confirmed limit or a meter reading.
            previous = self._latest or self._baseline
            if previous and value == _target_value(req, previous):
                return
            stamp = sample.changed_at
        if stamp is None or not self._limit_time < stamp <= observed:
            return
        if (
            not transaction_start
            and sample.updated_at is not None
            and not (req.sent_at < sample.updated_at <= observed)
        ):
            return
        self._limit_time = stamp
        self._latest = sample
        expected = (
            req.milliamps or req.watts or req.phases or (req.action is Action.START)
        )
        self._matched = value == expected

    def _power_evidence(self) -> PowerEvidence:
        if self._power is not None:
            watts = self.request.watts or self.request.converted_w
            if watts is not None:
                if self._power <= watts:
                    return PowerEvidence.WITHIN_LIMIT
                return PowerEvidence.ABOVE_LIMIT
            if self.request.action is not None:
                return PowerEvidence.CHARGING if self._power > 0 else PowerEvidence.IDLE
        return PowerEvidence.UNKNOWN

    def assess(
        self,
        *,
        now: datetime,
        ha_reply: Handoff | None = None,
        protocol_acceptance: ProtocolStatus = ProtocolStatus.NOT_OBSERVED,
    ) -> Assessment:
        _aware(now)
        req = self.request
        if (
            ha_reply is Handoff.NOT_SENT
            or protocol_acceptance is ProtocolStatus.NOT_SENT
        ):
            verdict = Verdict.UNKNOWN
        elif self.context is None:
            verdict = Verdict.CONTEXT_CHANGED
        elif (
            ha_reply is Handoff.UNKNOWN or protocol_acceptance is ProtocolStatus.UNKNOWN
        ):
            verdict = Verdict.UNKNOWN
        elif protocol_acceptance is ProtocolStatus.REJECTED:
            verdict = Verdict.NOT_CONFIRMED
        elif self._matched and self._limit_time <= now:
            verdict = Verdict.CONFIRMED
        elif now < req.deadline:
            verdict = Verdict.PENDING
        elif self._latest is not None:
            verdict = Verdict.NOT_CONFIRMED
        else:
            verdict = Verdict.UNKNOWN

        latest = self._latest
        return Assessment(
            verdict=verdict,
            ha_reply=ha_reply,
            protocol_acceptance=protocol_acceptance,
            offered_limit_ma=(
                latest.snapshot.current_limit_ma if latest and req.milliamps else None
            ),
            offered_limit_w=latest.offered_power_w if latest and req.watts else None,
            measured_power_w=self._power,
            power_evidence=self._power_evidence(),
            bound_context=self.context if self.context != req.context else None,
        )


def _window(
    request: Request, samples: Sequence[Snapshot | Sample], now: datetime
) -> ObservationWindow:
    _aware(now)
    ordered = sorted(map(_as_sample, samples), key=lambda s: s.snapshot.observed_at)
    window = ObservationWindow(
        request, [s for s in ordered if s.snapshot.observed_at <= request.sent_at]
    )
    for sample in ordered:
        if sample.snapshot.observed_at > now:
            break
        window.observe(sample)
    return window


def bind_start_session(
    request: Request, samples: Sequence[Snapshot | Sample], *, now: datetime
) -> tuple[Context | None, bool]:
    """Bind at most one new, non-reused session after START."""
    context = _window(request, samples, now).context
    return context, context is None


def assess(
    request: Request,
    samples: Sequence[Snapshot | Sample],
    *,
    now: datetime,
    ha_reply: Handoff | None = None,
    protocol_acceptance: ProtocolStatus = ProtocolStatus.NOT_OBSERVED,
) -> Assessment:
    """Apply the same evidence rules to a batch as to live observations."""
    return _window(request, samples, now).assess(
        now=now, ha_reply=ha_reply, protocol_acceptance=protocol_acceptance
    )


def judge(
    request: Request, samples: Sequence[Snapshot | Sample], *, now: datetime
) -> Verdict:
    """Classify the observations inside the dispatch window."""
    return assess(request, samples, now=now).verdict
