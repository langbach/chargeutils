"""One bounded, JSON-safe account of a request across dispatch and observation."""

from __future__ import annotations

import asyncio
import logging
import math
import re
from collections import deque
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from functools import wraps
from typing import TYPE_CHECKING, ParamSpec
from uuid import uuid4

from .directional import PowerRequest
from .model import Action, Command, Context, Outcome, Reason, Snapshot, Target

if TYPE_CHECKING:
    from .home_assistant import Handoff, Reading
    from .verify import Assessment, Request

_LOGGER = logging.getLogger("chargeutils")
_P = ParamSpec("_P")
_MASK = "***"
_SENSITIVE = re.compile(
    r"password|passwd|secret|bearer|auth|token|id.?tag|api.?key|://|[\r\n]",
    re.I,
)


def best_effort(func: Callable[_P, None]) -> Callable[_P, None]:
    """Isolate telemetry failures, including custom logging and event handlers."""

    @wraps(func)
    def guarded(*args: _P.args, **kwargs: _P.kwargs) -> None:
        with suppress(Exception, asyncio.CancelledError):
            func(*args, **kwargs)

    return guarded


def _safe(value: object) -> object:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):
        return _MASK if _SENSITIVE.search(value) else str(value)
    if isinstance(value, Mapping):
        return {
            str(k): _MASK if _SENSITIVE.search(str(k)) else _safe(v)
            for k, v in value.items()
        }
    if type(value) in (bool, int) or (type(value) is float and math.isfinite(value)):
        return value
    return None


def error_text(error: BaseException, *, private: bool = False) -> str:
    """Never interpolate payloads, identifiers, credentials or arbitrary reprs."""
    name = type(error).__name__
    if not private and len(error.args) == 1 and type(error.args[0]) is str:
        message = error.args[0]
        if re.fullmatch(r"[a-zA-Z ]{1,100}", message) and not _SENSITIVE.search(
            message
        ):
            return f"{name}: {message}"
    return name


class TraceLog:
    """Owned by the outlet, so adapter rebinds retain the same history."""

    def __init__(
        self, publish: Callable[[dict[str, object]], None] | None = None
    ) -> None:
        self.records: deque[dict[str, object]] = deque(maxlen=50)
        self.publish = publish

    @best_effort
    def append(self, record: dict[str, object]) -> None:
        self.records.append(record)
        if self.publish:
            self.publish(deepcopy(record))


@dataclass
class Trace:
    log: TraceLog
    backend: str
    trace_id: str | None = field(default=None, init=False)
    steps: list[dict[str, object]] = field(default_factory=list, init=False)
    reason: Reason | None = None
    assessment: Assessment | None = None
    handoff: Handoff | None = None
    finished: bool = False

    @contextmanager
    def abort_on_error(self) -> Iterator[None]:
        """Close a failed request while preserving its original exception."""
        try:
            yield
        except asyncio.CancelledError:
            self.interrupted()
            raise
        except Exception as error:
            self.aborted(error)
            raise

    @property
    def last_step(self) -> str | None:
        return str(self.steps[-1]["step"]) if self.steps else None

    @best_effort
    def step(self, step: str, **details: object) -> None:
        if self.finished:
            return
        entry = {
            "step": step,
            "at": datetime.now(UTC).isoformat(),
            **{k: _safe(v) for k, v in details.items()},
        }
        self.steps.append(entry)
        _LOGGER.debug("request %s %s", self.trace_id, entry)

    @best_effort
    def receive(
        self,
        target: Target | None = None,
        *,
        context: Context | None = None,
        caller: str = "api",
        action: Action | None = None,
        ma: int | None = None,
        watts: int | None = None,
        phases: int | None = None,
        original: tuple[float, str] | None = None,
        command: Command | PowerRequest | None = None,
        direction: str | None = None,
        operation: str | None = None,
        tagged: bool = False,
    ) -> None:
        self.trace_id = uuid4().hex
        if isinstance(command, Command | PowerRequest):
            context = command.context
            if isinstance(command, Command):
                action, watts = command.action, command.watts
            else:
                action = command.requested_action
                direction, watts = command.direction, command.target_w
        else:
            command = None
        if isinstance(context, Context):
            target = context.target
        else:
            context = None
        value: float | None
        unit: str | None
        if isinstance(original, tuple) and len(original) == 2:
            value, unit = original
        elif phases is not None:
            value, unit = phases, "phases"
        elif ma is not None:
            value, unit = ma, "mA"
        elif watts is not None:
            value, unit = watts, "W"
        else:
            value, unit = None, None
        intent = action or operation
        if intent is None:
            if phases is not None:
                intent = "set_phases"
            elif unit is not None:
                intent = Action.LIMIT
        self.step(
            "request",
            backend=self.backend,
            caller=caller,
            target=asdict(target) if isinstance(target, Target) else None,
            outlet_kind={"ocpp": "connector", "matter": "evse"}.get(self.backend),
            epoch=context.epoch if context else None,
            action=intent,
            value=value if type(value) in (int, float) else None,
            unit=unit,
            milliamps=ma,
            ceiling_w=watts,
            phases=phases,
            revision=command.revision if command else None,
            expires_at=command.expires_at if command else None,
            tagged=tagged,
            direction=direction,
        )

    @best_effort
    def check(self, reading: Reading, **details: object) -> None:
        self.snapshot(
            reading.snapshot,
            guarded_send=reading.snapshot.capabilities.guarded_send,
            profile=reading.profile_type,
            generation=reading.charger_generation,
            **details,
        )

    @best_effort
    def snapshot(self, snap: Snapshot, **details: object) -> None:
        if snap.charging_activity is not None:
            details["charging_activity"] = snap.charging_activity
        self.step(
            "context",
            epoch=snap.context.epoch,
            connected=snap.connected,
            enabled=snap.enabled,
            station=snap.context.target.station,
            outlet=snap.context.target.outlet,
            **details,
        )

    @best_effort
    def refuse(
        self, reason: Reason, step: str | None = None, **details: object
    ) -> None:
        self.reason = reason
        stages = {
            Reason.UNGUARDED: "gate",
            Reason.STALE_CONTEXT: "context",
            Reason.OUT_OF_RANGE: "range",
            Reason.UNSUPPORTED: "translation",
        }
        self.step(step or stages.get(reason, "ordering"), reason=reason, **details)

    @best_effort
    def call(
        self, domain: str, service: str, data: dict[str, object], **details: object
    ) -> None:
        # Project only CU's own service fields. Never retain the caller's dict.
        allowed = {"entity_id", "option", "value", "devid", "conn_id", "limit_watts"}
        safe = {k: v for k, v in data.items() if k in allowed}
        if "id_tag" in data:
            safe["id_tag"] = _MASK
        self.step("call", domain=domain, service=service, data=safe, **details)

    @best_effort
    def answer(self, result: object = None) -> None:
        """A completed service call says nothing about the raw payload."""
        self.step("answer", result="completed")

    @best_effort
    def failed(self, error: BaseException, *, private: bool = False) -> None:
        self.step(
            "answer",
            result="timeout" if isinstance(error, TimeoutError) else "exception",
            error=error_text(error, private=private),
        )

    @best_effort
    def aborted(self, error: Exception) -> None:
        # A failed read or callback is not an answer from the integration.
        if self.finished:
            return
        self.assessment = None
        attempted = any(s["step"] == "call" for s in self.steps)
        self.step("error", error=error_text(error, private=True))
        self.finish(Outcome.UNKNOWN if attempted else Outcome.NOT_SENT)

    @best_effort
    def interrupted(self) -> None:
        if self.finished:
            return
        self.assessment = None
        attempted = any(s["step"] == "call" for s in self.steps)
        self.step("cancelled")
        self.finish(Outcome.UNKNOWN if attempted else Outcome.NOT_SENT)

    @best_effort
    def observe(self, request: Request) -> None:
        self.step(
            "observation",
            sent_at=request.sent_at,
            deadline=request.deadline,
            action=request.action,
            milliamps=request.milliamps,
            watts=request.watts,
            converted_w=request.converted_w,
            phases=request.phases,
        )

    @best_effort
    def finish(
        self,
        outcome: Outcome | None = None,
        *,
        detail: str | None = None,
        verdict: str | None = None,
    ) -> None:
        if self.finished:
            return
        from .home_assistant import Handoff
        from .verify import ProtocolStatus

        if outcome is None:
            # HA completion alone gives no affirmative backend acknowledgement.
            if self.handoff is Handoff.NOT_SENT:
                outcome = Outcome.NOT_SENT
            elif self.handoff is Handoff.REJECTED:
                outcome = Outcome.REJECTED
            else:
                outcome = Outcome.UNKNOWN
        assessment = self.assessment
        protocol = ProtocolStatus.NOT_OBSERVED if self.handoff is not None else None
        power = "unknown"
        if assessment:
            protocol = assessment.protocol_acceptance
            verdict = assessment.verdict
            power = assessment.power_evidence
            self.step(
                "confirmation",
                reading=assessment.reading,
                value=assessment.value,
                source_at=assessment.source_at,
                measured_power_w=assessment.measured_power_w,
                power_source_at=assessment.power_source_at,
                verdict=verdict,
                power_evidence=power,
                detail=detail,
            )
        elif verdict is not None:
            self.step("confirmation", verdict=verdict, detail=detail)
        self.finished = True
        record: dict[str, object] = {
            "trace_id": self.trace_id,
            "backend": self.backend,
            "steps": self.steps,
            "last_step": self.last_step,
            "outcome": str(outcome),
            "reason": _safe(self.reason),
            "detail": _safe(detail),
            "protocol_status": _safe(protocol),
            "ha_reply": _safe(self.handoff),
            "verdict": _safe(verdict),
            "power_evidence": str(power),
        }
        self.log.append(record)
        first = self.steps[0] if self.steps else {}
        target = first.get("target")
        if target is None:
            for step in self.steps:
                if step["step"] == "target":
                    if "station" in step:
                        target = {"station": step["station"], "outlet": step["outlet"]}
                    elif "entity_id" in step:
                        target = step["entity_id"]
        _LOGGER.info(
            "request %s %s caller=%s action=%s value=%s unit=%s target=%s "
            "last_step=%s outcome=%s reason=%s verdict=%s power=%s",
            self.trace_id,
            self.backend,
            first.get("caller"),
            first.get("action"),
            first.get("value"),
            first.get("unit"),
            target,
            self.last_step,
            outcome,
            self.reason,
            verdict,
            power,
        )
