"""One event-driven view per charging outlet, read-only until explicitly armed."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from homeassistant.const import STATE_UNAVAILABLE, Platform
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)

from .lib.home_assistant import (
    EntityAdapter,
    Handoff,
    MatterAdapter,
    OcppAdapter,
    ProfileType,
    SessionWatts,
    first_limit_pending,
)
from .lib.model import Action, Reason, Target
from .lib.sources import (
    DEFAULT_PHASE_VALUES,
    ENTITY_CONTROLS,
    SOURCES,
    matches,
    phase_errors,
)
from .lib.trace import Trace, TraceLog, best_effort
from .lib.verify import (
    ObservationWindow,
    PowerEvidence,
    ProtocolStatus,
    Request,
    Verdict,
    sample_from_reading,
)

DOMAIN = "chargeutils"
EVENT_REQUEST = f"{DOMAIN}_request"
PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
    Platform.SWITCH,
    Platform.BUTTON,
    Platform.NUMBER,
]
DEFAULT_VERIFY_TIMEOUT = timedelta(seconds=90)
_GUARD_RE = re.compile(r"(?:input_boolean|binary_sensor|switch)\.[a-z0-9_]+")


def valid_guard_entity(entity_id: object) -> bool:
    return isinstance(entity_id, str) and bool(_GUARD_RE.fullmatch(entity_id))


def valid_mapping(item: er.RegistryEntry | None, role: str) -> bool:
    return bool(
        item
        and not item.disabled
        and item.platform != DOMAIN
        and item.domain in SOURCES["entities"].domains[role]
    )


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class RequestRecord:
    """Visible summary of the latest manual request for one outlet."""

    kind: str
    ha_reply: Handoff
    protocol_acceptance: ProtocolStatus
    verdict: Verdict | None
    operation: str | None = None
    reason: str | None = None
    requested_watts: int | None = None
    sent_watts: int | None = None
    requested_ma: int | None = None
    sent_ma: int | None = None
    offered_limit_ma: int | None = None
    offered_limit_w: int | None = None
    measured_power_w: int | None = None
    power_evidence: PowerEvidence = PowerEvidence.UNKNOWN
    bound_session_id: str | None = None
    sent_at: datetime | None = None
    deadline: datetime | None = None
    trace: Trace | None = field(default=None, compare=False, repr=False)

    @property
    def state(self) -> str:
        if self.ha_reply is Handoff.NOT_SENT:
            return Handoff.NOT_SENT.value
        return self.verdict.value if self.verdict is not None else Verdict.UNKNOWN.value

    def as_attributes(self) -> dict[str, object]:
        return {
            "request_kind": self.kind,
            "trace_id": self.trace.trace_id if self.trace else None,
            "last_step": self.trace.last_step if self.trace else None,
            "operation": self.operation,
            "ha_reply": self.ha_reply.value,
            "protocol_acceptance": self.protocol_acceptance.value,
            "verdict": self.verdict.value if self.verdict is not None else None,
            "reason": self.reason,
            "requested_watts": self.requested_watts,
            "sent_watts": self.sent_watts,
            "requested_ma": self.requested_ma,
            **({"sent_ma": self.sent_ma} if self.sent_ma is not None else {}),
            "offered_limit_ma": self.offered_limit_ma,
            "offered_limit_w": self.offered_limit_w,
            "measured_power_w": self.measured_power_w,
            "power_evidence": self.power_evidence.value,
            "bound_session_id": self.bound_session_id,
            "sent_at": self.sent_at.isoformat() if self.sent_at is not None else None,
            "deadline": self.deadline.isoformat()
            if self.deadline is not None
            else None,
        }


def require_sent(record: RequestRecord) -> None:
    """Fail the caller's action unless Home Assistant completed the command."""
    if record.ha_reply is Handoff.NOT_SENT:
        raise HomeAssistantError(f"Request not sent: {record.reason}")
    if record.ha_reply is Handoff.REJECTED:
        raise HomeAssistantError("The mapped entity rejected the request.")
    if record.ha_reply is Handoff.UNKNOWN:
        raise HomeAssistantError(
            "Request sent with an unknown outcome. Check the outlet before retrying."
        )


MAX_SESSIONS = 4096


def _history_store(hass, entry):
    return Store(hass, 1, f"{DOMAIN}.sessions.{entry.entry_id}", private=True)


def trace_log(hass):
    return TraceLog(lambda record: hass.bus.async_fire(EVENT_REQUEST, record))


class Outlet(DataUpdateCoordinator):
    """Observe the selected registry IDs even when entity names change.

    Manual control is opt-in per outlet and always starts disarmed (read-only)
    after install, reload and restart.
    """

    def __init__(
        self,
        hass,
        entry,
        *,
        clock=_utcnow,
        verify_timeout: timedelta = DEFAULT_VERIFY_TIMEOUT,
    ):
        super().__init__(
            hass, logging.getLogger(__name__), name=entry.title, config_entry=entry
        )
        self.entry = entry
        self.spec = SOURCES[entry.data["backend"]]
        self.sources = dict(entry.data["sources"])
        self.mapped = entry.data["backend"] == "entities"
        opts = entry.options or {}
        if self.mapped and ENTITY_CONTROLS.keys().isdisjoint(self.sources):
            opts = {}
        self.preparing_connected = opts.get("preparing_connected") is True
        guard = opts.get("manual_guard")
        self.manual_configured = opts.get(
            "manual_enabled"
        ) is True and valid_guard_entity(guard)
        self.guard_entity_id: str | None = guard if self.manual_configured else None
        self.guard_id = opts.get("manual_guard_id")
        raw_ctrl = opts.get("control_sources") if self.manual_configured else None
        self.control_sources: dict[str, str] = (
            dict(raw_ctrl) if isinstance(raw_ctrl, dict) else {}
        )
        if self.mapped:
            self.control_sources = {
                role: uid
                for role, uid in self.sources.items()
                if role in ENTITY_CONTROLS and self.manual_configured
            }
        raw_phases = opts.get("phases") if self.manual_configured else None
        self.phases: int | None = (
            raw_phases if type(raw_phases) is int and raw_phases in (1, 3) else None
        )
        raw_profile = opts.get("profile_type") if self.manual_configured else None
        try:
            self.profile_type: ProfileType | None = (
                ProfileType(raw_profile) if isinstance(raw_profile, str) else None
            )
        except ValueError:
            self.profile_type = None
        self.session_watts = None
        if (
            self.manual_configured
            and self.spec.primary == "status"
            and "session_watts" in opts
        ):
            limits = opts["session_watts"]
            if (
                self.profile_type is not ProfileType.WATTS
                or "session_power" in self.all_sources
                or "charge_control" not in self.control_sources
                or not isinstance(limits, dict)
            ):
                raise ValueError("Invalid OCPP session watt configuration")
            self.session_watts = SessionWatts(
                limits.get("min"), limits.get("max"), self._matches_control
            )
        self.start_supported: bool = (
            self.manual_configured and opts.get("start_supported") is True
        )
        # Runtime-only arming: never restored across reload or restart.
        self.manual_armed: bool = False
        self._armed_since: datetime | None = None
        self._effective_guard: str | None = None
        self._clock = clock
        self._verify_timeout = verify_timeout
        self.ids: dict[str, str] = {}
        self.target: Target | None = None
        self.adapter: OcppAdapter | MatterAdapter | EntityAdapter | None = None
        self.unsubscribe = None
        self.traces = trace_log(hass)
        self.last_record: RequestRecord | None = None
        self._last_dispatch = None
        self._active_handoff: Handoff | None = None
        self._cancel_refresh = None
        self._cancel_expiry = None
        self._window: ObservationWindow | None = None
        self._tagged_address = None
        self._expired = False
        self._seen_sessions: set[str] = set()
        self._closed_sessions: set[str] = set()
        self._history = (
            _history_store(hass, entry) if entry.data["backend"] == "ocpp" else None
        )
        self._history_dirty = False
        self._history_full = False

    async def restore_sessions(self):
        if self._history is None:
            return
        saved = await self._history.async_load()
        if saved is None:
            return
        if (
            not isinstance(saved, dict)
            or not isinstance(saved.get("ids"), list)
            or len(saved["ids"]) > MAX_SESSIONS
            or not all(
                isinstance(s, str) and s == s.strip() and 0 < len(s) <= 128
                for s in saved["ids"]
            )
        ):
            self._history_full = True
            return
        self._seen_sessions.update(saved["ids"])
        closed = saved.get("closed", [])
        if (
            not isinstance(closed, list)
            or len(closed) > MAX_SESSIONS
            or not all(isinstance(s, str) and s in self._seen_sessions for s in closed)
        ):
            self._history_full = True
            return
        self._closed_sessions.update(closed)
        self._history_full = saved.get("full") is not False

    def _history_data(self):
        return {
            "ids": sorted(self._seen_sessions),
            "closed": sorted(self._closed_sessions),
            "full": self._history_full,
        }

    def _close_observed_sessions(self):
        """Retire queued and restored IDs once per disconnect, in one save."""
        if len(self._seen_sessions) == len(self._closed_sessions):
            return frozenset()
        retired = self._seen_sessions - self._closed_sessions
        self._closed_sessions.update(retired)
        self._save_history()
        return frozenset(retired)

    def _mark_closed(self, tx):
        self._remember(tx)
        if tx in self._seen_sessions and tx not in self._closed_sessions:
            self._closed_sessions.add(tx)
            self._save_history()

    def _remember(self, tx):
        if self._history is None or self._history_full or type(tx) not in (int, str):
            return
        session = str(tx).strip()
        if not session or session in self._seen_sessions:
            return
        # Never evict an ID and subsequently treat it as proof of a new START.
        if len(self._seen_sessions) >= MAX_SESSIONS or len(session) > 128:
            self._history_full = True
        else:
            self._seen_sessions.add(session)
        self._save_history()

    def _save_history(self):
        self._history_dirty = True
        data = self._history_data()
        self._history.async_delay_save(lambda: data, 0)

    async def flush_sessions(self):
        if self._history_dirty:
            await self._history.async_save(self._history_data())

    def _remember_sources(self):
        # Even conflicting, partial and restored reports rule out a fresh ID.
        for role in ("session_current", "session_power", "charge_control"):
            entity = self.ids.get(role)
            if entity and (state := self.hass.states.get(entity)):
                self._remember(state.attributes.get("transaction_id"))

    @property
    def all_sources(self) -> dict[str, str]:
        combined = dict(self.sources)
        if self.manual_configured:
            for role, uid in self.control_sources.items():
                if role not in combined:
                    combined[role] = uid
        return combined

    def _matches_control(self, cpid, port):
        from .tagged_start import matches_control

        registry = er.async_get(self.hass)
        switch_id = self.ids.get("charge_control")
        control = registry.async_get(switch_id) if switch_id else None
        return bool(
            control
            and not control.disabled
            and control.platform == "ocpp"
            and control.device_id == self.entry.data["device"]
            and control.id == self.control_sources.get("charge_control")
            and matches_control(self.hass, control, cpid, port)
        )

    def _resolve_guard(self, registry) -> str | None:
        if not self.manual_configured or not valid_guard_entity(self.guard_entity_id):
            return None
        item = registry.async_get(self.guard_entity_id)
        if (
            item is None
            or item.disabled
            or item.id != self.guard_id
            or item.platform == DOMAIN
            or (self.mapped and item.id in self.sources.values())
            or item.device_id == self.entry.data["device"]
        ):
            return None
        return self.guard_entity_id

    @property
    def phase_values(self):
        mapping = self.entry.data["mapping"]
        return tuple(mapping.get("phase_values", DEFAULT_PHASE_VALUES))

    def _resolve_sources(self, registry, primary):
        if self.mapped:
            ids = {
                role: item.entity_id
                for role, uid in self.sources.items()
                if valid_mapping(item := registry.async_get(uid), role)
            }
            # Older entries could have incompatible feedback and control labels.
            for role in phase_errors(ids, self.phase_values):
                del ids[role]
            return ids
        anchor = registry.async_get(self.sources[primary])
        ids = {}
        watched = self.all_sources
        # Keep tracking IDs without granting control or adding a sensor.
        saved = self.entry.options.get("control_sources")
        if (
            primary == "status"
            and not self.manual_configured
            and isinstance(saved, dict)
        ):
            for role in ("session_power", "charge_control"):
                if isinstance(uid := saved.get(role), str):
                    watched.setdefault(role, uid)
        for role, uid in watched.items():
            item = registry.async_get(uid)
            if (
                item
                and item.device_id == self.entry.data["device"]
                and item.platform == self.entry.data["backend"]
                and not item.disabled
                and anchor
                and matches(item, role, anchor)
            ):
                ids[role] = item.entity_id
        return ids

    @callback
    def bind(self, event=None):
        registry = er.async_get(self.hass)
        primary = self.spec.primary
        ids = self._resolve_sources(registry, primary)
        effective_guard = self._resolve_guard(registry)
        if (
            event is not None
            # A source can be disabled and enabled before either callback runs.
            and event.data.get("entity_id")
            not in {*self.ids.values(), self._effective_guard}
            and self.ids == ids
            and self._effective_guard == effective_guard
        ):
            return
        if event is not None:
            # Fail closed if underlying entities or guard registration changed.
            self.manual_armed = False
        self.close()
        self.ids = ids
        self._effective_guard = effective_guard
        self.target = target = Target(self.entry.data["device"], self.sources[primary])
        self.adapter = None
        allow = (
            self.manual_armed and self.manual_configured and effective_guard is not None
        )
        if self.mapped:
            mapping = self.entry.data["mapping"]
            self.adapter = EntityAdapter(
                self.hass.states,
                target,
                ids,
                connected_states=frozenset(mapping["connected_states"]),
                charging_states=frozenset(mapping["charging_states"]),
                idle_states=frozenset(mapping.get("idle_states", ())),
                discharging_states=frozenset(mapping.get("discharging_states", ())),
                disconnected_states=frozenset(mapping.get("disconnected_states", ()))
                if "connected" in ids
                else frozenset(),
                power_kind=mapping.get("power_kind"),
                inverted=mapping["inverted"],
                limit_unit=mapping["limit_unit"],
                limit_scope=mapping["limit_scope"],
                phases=mapping["phases"],
                voltage=mapping["voltage"],
                control_scope=mapping.get("control_scope"),
                phase_values=self.phase_values,
                max_age=mapping.get("max_age"),
                services=self.hass.services if self.manual_configured else None,
                manual_guard=effective_guard,
                allow_manual=allow,
                clock=lambda: self._clock(),
            )
        elif primary in ids and self.spec.required <= ids.keys():
            if primary == "status":
                self.adapter = OcppAdapter(
                    self.hass,
                    target,
                    allow_manual=allow,
                    manual_guard=effective_guard,
                    phases=self.phases,
                    profile_type=self.profile_type,
                    closed_sessions=frozenset(self._closed_sessions),
                    on_session_closed=self._mark_closed,
                    on_disconnect=self._close_observed_sessions,
                    power_limit_required="session_power" in self.all_sources,
                    session_watts=self.session_watts
                    if "charge_control" in ids
                    else None,
                    clock=lambda: self._clock(),
                    **{
                        k: v
                        for k, v in ids.items()
                        if k in self.all_sources or k == "session_power"
                    },
                )
            elif {"supply", "charging"} <= ids.keys():
                self.adapter = MatterAdapter(
                    self.hass,
                    target,
                    allow_manual=allow,
                    start_supported=self.start_supported,
                    manual_guard=effective_guard,
                    phases=self.phases,
                    profile_type=self.profile_type,
                    power_limit_required="power_limit" in self.all_sources,
                    clock=lambda: self._clock(),
                    **ids,
                )
        if self.adapter:
            self.adapter.traces = self.traces
        tracked = list(dict.fromkeys(ids.values()))
        if effective_guard and effective_guard not in tracked:
            tracked.append(effective_guard)
        if tracked:
            self.unsubscribe = async_track_state_change_event(
                self.hass, tracked, self.refresh_states
            )
        self.refresh_states()

    @callback
    def set_manual_armed(self, armed: bool) -> None:
        """Arm or disarm manual writes until reload or restart."""
        can_arm = (
            self.manual_configured
            and self.adapter is not None
            and self._effective_guard is not None
            and self._resolve_guard(er.async_get(self.hass)) == self._effective_guard
            and self.adapter.yielding()
        )
        guard = self.hass.states.get(self._effective_guard) if can_arm else None
        if self.adapter and self.manual_armed and not self._same_handover():
            self.adapter.set_manual(False)
        self.manual_armed = bool(armed) and guard is not None
        self._armed_since = guard.last_changed if self.manual_armed else None
        if self.adapter is not None:
            self.adapter.set_manual(self.manual_armed)
        self.async_set_updated_data(self.data)

    @callback
    def close(self):
        if self._cancel_refresh:
            self._cancel_refresh()
            self._cancel_refresh = None
        self._invalidate_window()
        self.manual_armed = False
        self._armed_since = None
        if self.adapter is not None:
            self.adapter.set_manual(False)
        self.adapter = None
        if self.unsubscribe:
            self.unsubscribe()
            self.unsubscribe = None

    def _invalidate_window(self):
        if self._window and self.last_record:
            self.last_record = replace(
                self.last_record,
                verdict=Verdict.CONTEXT_CHANGED,
                bound_session_id=None,
                offered_limit_ma=None,
                offered_limit_w=None,
                measured_power_w=None,
                power_evidence=PowerEvidence.UNKNOWN,
            )
            if self.last_record.trace:
                self.last_record.trace.assessment = None
        self._stop_observing("context_changed")

    def _stop_observing(self, detail="superseded"):
        if self._window and self._active_handoff and self.last_record:
            trace = self.last_record.trace
            if trace:
                trace.finish(detail=detail, verdict=self.last_record.verdict)
        if self._cancel_expiry is not None:
            self._cancel_expiry()
            self._cancel_expiry = None
        self._active_handoff = None
        self._window = None
        self._tagged_address = None
        self._expired = False

    def _evaluate(self, now):
        if self._window is None or self.last_record is None:
            return
        if now >= self._window.request.deadline:
            self._expired = True
        assessment = self._window.assess(
            now=now, ha_reply=self._active_handoff or Handoff.UNKNOWN
        )
        if self.last_record.trace:
            self.last_record.trace.assessment = assessment
        bound = assessment.bound_context
        self.last_record = replace(
            self.last_record,
            ha_reply=assessment.ha_reply or Handoff.UNKNOWN,
            protocol_acceptance=assessment.protocol_acceptance,
            verdict=assessment.verdict,
            offered_limit_ma=assessment.offered_limit_ma,
            offered_limit_w=assessment.offered_limit_w,
            measured_power_w=assessment.measured_power_w,
            power_evidence=assessment.power_evidence,
            bound_session_id=bound.session_id if bound else None,
        )
        # A late HA reply can still classify the frozen window. observe()
        # accepts no further evidence past the deadline or a context change.
        if self._active_handoff is not None and (
            self._expired or assessment.verdict is Verdict.CONTEXT_CHANGED
        ):
            self._stop_observing("deadline" if self._expired else "context_changed")

    @callback
    def evaluate_last_request(self) -> RequestRecord | None:
        self._evaluate(self._clock())
        self.async_set_updated_data(self.data)
        return self.last_record

    def _same_handover(self):
        guard = (
            self.hass.states.get(self._effective_guard)
            if self._effective_guard
            else None
        )
        return (
            guard is not None
            and guard.last_changed == self._armed_since
            and self.adapter is not None
            and self.adapter.yielding()
        )

    def _lost_context(self, event):
        """Check queued transitions even if the live state has since recovered."""
        if event is None or "new_state" not in event.data:
            return False
        source = event.data.get("entity_id")
        if not source:
            return False
        reported = event.data["new_state"]
        if source == self._effective_guard:
            # A live loss disarms in refresh_states. Invalidate stale evidence
            # when a queued loss was already masked by a subsequent recovery.
            return self._same_handover() and (
                reported is None
                or reported.state != "on"
                or bool(reported.attributes.get("restored"))
            )
        current = self.hass.states.get(source)
        if self.mapped:
            if source == self.ids.get("connected"):
                lost = self.adapter.connection_lost
                return lost(reported) or lost(current)
            return source in (self.ids.get(role) for role in ENTITY_CONTROLS) and (
                reported is None
                or reported.state in ("unknown", "unavailable")
                or reported.attributes.get("restored")
            )
        if source == self.ids.get("charge_control"):
            for key in ("old_state", "new_state"):
                if state := event.data.get(key):
                    self._remember(state.attributes.get("transaction_id"))
        if self._tagged_address and source == self.ids.get("charge_control"):
            if any(
                not state
                or state.state in ("unknown", "unavailable")
                or state.attributes.get("restored")
                or tuple(
                    state.attributes.get(k)
                    for k in ("devid", "conn_id", "charger_generation")
                )
                != self._tagged_address
                or type(state.attributes.get("conn_id")) is not int
                or type(state.attributes.get("charger_generation")) is not int
                for state in (reported, current)
            ):
                return True
        if source in (self.ids.get("status"), self.ids.get("plug")):
            if reported and isinstance(self.adapter, OcppAdapter):
                previous = event.data.get("old_state")
                self.adapter.observe_status(
                    reported.state, previous.state if previous else None
                )
            return (
                reported is None
                or current is None
                or reported.attributes.get("restored")
                or reported.state in ("unknown", "unavailable")
                or reported.state != current.state
            )
        if source not in (
            self.ids.get("charge_control")
            if isinstance(self.adapter, OcppAdapter)
            else None,
            self.ids.get("session_power"),
            self.ids.get("session_current"),
        ):
            return False
        for key in ("old_state", "new_state"):
            if state := event.data.get(key):
                self._remember(state.attributes.get("transaction_id"))
        if (
            reported is None
            or reported.state == "unavailable"
            or reported.attributes.get("restored")
        ):
            return True
        if reported.state == "unknown" and (
            source == self.ids.get("charge_control")
            or not first_limit_pending(event.data.get("old_state"), reported)
        ):
            return True
        attrs = reported.attributes
        return current is None or any(
            type(attrs.get(key)) is not type(current.attributes.get(key))
            or attrs.get(key) != current.attributes.get(key)
            for key in ("transaction_id", "charger_generation")
        )

    @callback
    def refresh_states(self, event=None):
        # A delayed timer must not extend the evidence collection period.
        if self._window and self._clock() > self._window.request.deadline:
            self._evaluate(self._clock())
        if self._lost_context(event):
            if not self._expired:
                self._invalidate_window()
            self.set_manual_armed(False)
        if self.manual_armed and not self._same_handover():
            self.set_manual_armed(False)
        reading = self.adapter.read() if self.adapter else None
        if reading is not None:
            if self._cancel_refresh:
                self._cancel_refresh()
                self._cancel_refresh = None
            if reading.refresh_at:
                delay = (reading.refresh_at - self._clock()).total_seconds()
                # Identical reports advance last_reported without a state change.
                if self.mapped and self._window and not self._expired:
                    delay = min(delay, 1)
                self._cancel_refresh = async_call_later(
                    self.hass, max(0.01, delay), self._expire_sources
                )
            self._remember_sources()
            if self._window is not None and not self._expired:
                self._window.observe(
                    sample_from_reading(
                        reading, for_action=self._window.request.action is not None
                    )
                )
                self._evaluate(self._clock())
        self.async_set_updated_data(reading)

    @callback
    def _expire_sources(self, _now):
        self._cancel_refresh = None
        self.refresh_states()

    def arm(self) -> None:
        """Arm for the user, or say why manual control stays off."""
        self.set_manual_armed(True)
        if not self.manual_armed:
            # STOP leaves out the reasons that only concern new sessions.
            _, refusal = self._gate_refusal(self.data, Action.STOP, None, None)
            assert refusal is not None
            raise HomeAssistantError(f"Manual control not armed: {refusal[1]}")

    def _gate_refusal(
        self, reading, action, phases, ceiling_w
    ) -> tuple[bool | None, tuple[Reason, str] | None]:
        """Return the guard state and any refusal from the same check."""
        if not self.manual_configured or self.adapter is None:
            return False, (Reason.UNGUARDED, "not_configured")
        if action is not Action.STOP and self._history_full:
            # This refusal precedes permission checks. Diagnostics must not
            # invalidate the hand-over or replace the refusal with a read error.
            try:
                guard_on = self.adapter.guard_started_at() is not None
            except (Exception, asyncio.CancelledError):
                guard_on = None
            return guard_on, (Reason.UNGUARDED, "session_history_full")
        if not self.adapter.yielding():
            return False, (Reason.UNGUARDED, "guard_not_on")
        if not self.manual_armed:
            return True, (Reason.UNGUARDED, "manual_disabled")
        if reading is None:
            return True, (Reason.UNSUPPORTED, "unavailable")
        if not self.mapped:
            if phases is not None:
                return True, (Reason.UNSUPPORTED, "unsupported")
            if ceiling_w is not None and self.profile_type is not ProfileType.WATTS:
                detail = self._unsupported_detail(reading, ceiling_w, None)
                return True, (Reason.UNSUPPORTED, detail)
        return True, None

    def _unsupported_detail(self, reading, ceiling_w, milliamps):
        """Explain an unsupported unit using the reading that led to refusal."""
        if self.mapped:
            if (
                ceiling_w is not None
                and reading.adjustable_current
                and not reading.watts_per_amp
            ):
                return "unknown_phases"
        elif ceiling_w is not None:
            if self.session_watts is None and self.phases not in (1, 3):
                return "unknown_phases"
            if self.profile_type is None or reading.profile_type is None:
                return "unknown_profile_type"
            if (
                self.profile_type is not ProfileType.WATTS
                or reading.profile_type is not ProfileType.WATTS
            ):
                return "not_watt_profile"
            if reading.adjustable_power is None:
                return "no_session_power"
        elif milliamps is not None:
            if reading.profile_type is ProfileType.WATTS:
                return "watt_only_profile"
            if reading.adjustable_current is None:
                return "not_adjustable"
        return Reason.UNSUPPORTED.value

    async def async_request_switch(
        self, action: Action, *, caller="api"
    ) -> RequestRecord:
        return await self._request(action.value, action=action, caller=caller)

    async def async_request_phases(self, phases: int, *, caller="api") -> RequestRecord:
        return await self._request(f"phases_{phases}", phases=phases, caller=caller)

    async def async_request_power(
        self, ceiling_w: int, *, caller="api", original=None
    ) -> RequestRecord:
        return await self._request(
            "power",
            ceiling_w=ceiling_w,
            caller=caller,
            original=original,
        )

    async def async_request_current(
        self, milliamps: int, *, caller="api", original=None
    ) -> RequestRecord:
        return await self._request(
            "current",
            milliamps=milliamps,
            caller=caller,
            original=original,
        )

    def new_trace(self, **fields):
        trace = Trace(self.traces, self.entry.data["backend"])
        trace.receive(self.target, **fields)
        return trace

    @best_effort
    def _trace_translation(self, trace, original, milliamps, ceiling_w):
        if original:
            trace.step(
                "translation",
                value=original[0],
                unit=original[1],
                milliamps=milliamps,
                watts=ceiling_w,
            )

    async def _request(
        self,
        kind: str,
        *,
        caller="api",
        original=None,
        trace=None,
        id_tag=None,
        valid_target=None,
        phases: int | None = None,
        action: Action | None = None,
        ceiling_w: int | None = None,
        milliamps: int | None = None,
    ) -> RequestRecord:
        trace = trace or self.new_trace(
            caller=caller,
            action=action,
            ma=milliamps,
            watts=ceiling_w,
            phases=phases,
            original=original,
            tagged=id_tag is not None,
        )
        with trace.abort_on_error():
            self._trace_translation(trace, original, milliamps, ceiling_w)
            # Do not let a later re-arm authorize work received in a stale lease.
            if self.manual_armed and not self._same_handover():
                self.set_manual_armed(False)
            adapter = self.adapter
            self._remember_sources()
            reading = adapter.read() if adapter else None
            if reading:
                trace.check(reading)
            requested_w = ceiling_w if type(ceiling_w) is int else None
            requested_ma = milliamps if type(milliamps) is int else None
            window = None
            dispatched = None
            history_blocked = False

            def on_send(before, native_limit, sent_at):
                nonlocal window, dispatched, history_blocked
                # A new transaction can precede its HA state callback while queued.
                self._remember_sources()
                history_blocked = action is not Action.STOP and self._history_full
                # A registry mutation can precede its callback while the service waits.
                registry = er.async_get(self.hass)
                primary = self.spec.primary
                if (
                    adapter is not self.adapter
                    or (valid_target is not None and not valid_target())
                    or history_blocked
                    or not self._same_handover()
                    or self._resolve_guard(registry) != self._effective_guard
                    or self._resolve_sources(registry, primary) != self.ids
                ):
                    self.set_manual_armed(False)
                    return
                self._stop_observing()
                deadline = sent_at + self._verify_timeout
                if self.mapped:
                    request = Request.for_entity(
                        before,
                        sent_at,
                        deadline,
                        native_limit,
                        action,
                        phases,
                    )
                else:
                    request = Request(
                        context=before.snapshot.context,
                        sent_at=sent_at,
                        deadline=deadline,
                        action=action,
                        milliamps=requested_ma,
                        watts=native_limit,
                        prior_session_ids=frozenset(self._seen_sessions)
                        if action is Action.START
                        else frozenset(),
                        charger_generation=before.charger_generation,
                        baseline=sample_from_reading(
                            before,
                            for_action=action is not None,
                        ),
                    )
                operation = request.action
                window = self._window = ObservationWindow(request)
                if id_tag is not None:
                    self._tagged_address = adapter._start_address()
                dispatched = self._last_dispatch = self.last_record = RequestRecord(
                    kind=kind,
                    trace=trace,
                    operation=adapter.snapshot_type.operation_for(operation).value
                    if operation is not None
                    else None,
                    ha_reply=Handoff.UNKNOWN,
                    protocol_acceptance=ProtocolStatus.NOT_OBSERVED,
                    verdict=Verdict.UNKNOWN,
                    requested_watts=requested_w,
                    requested_ma=requested_ma,
                    sent_watts=request.watts or request.converted_w,
                    sent_ma=request.milliamps if self.mapped else None,
                    sent_at=sent_at,
                    deadline=request.deadline,
                )

                @callback
                def expire(_now):
                    if self._window is window:
                        self._cancel_expiry = None
                        with trace.abort_on_error():
                            self._evaluate(max(self._clock(), request.deadline))
                        self.async_set_updated_data(self.data)

                self._cancel_expiry = async_call_later(
                    self.hass,
                    self._verify_timeout.total_seconds(),
                    expire,
                )

            guard_on, refusal = self._gate_refusal(reading, action, phases, ceiling_w)

            def on_refusal(reason, decision):
                nonlocal refusal
                detail = reason.value
                if reason is Reason.UNSUPPORTED and decision is not None:
                    detail = self._unsupported_detail(decision, ceiling_w, milliamps)
                elif reason is Reason.UNGUARDED and history_blocked:
                    detail = "session_history_full"
                refusal = reason, detail

            gate = {
                "manual_configured": self.manual_configured,
                "guard": self._effective_guard,
                "guard_on": guard_on,
                "armed": self.manual_armed,
                "history_full": self._history_full,
                "profile": self.profile_type,
            }
            if refusal is not None:
                step = (
                    "translation"
                    if refusal[0] is Reason.UNSUPPORTED and reading is not None
                    else "gate"
                )
                trace.refuse(refusal[0], step, **gate)
                handoff = Handoff.NOT_SENT
            else:
                trace.step("gate", **gate)
                try:
                    handoff = await adapter.dispatch(
                        reading.snapshot.context,
                        action=action,
                        ma=milliamps,
                        ceiling_w=ceiling_w,
                        id_tag=id_tag,
                        on_send=on_send,
                        _trace=trace,
                        _observe=True,
                        phases=phases,
                        on_refusal=on_refusal,
                    )
                except (Exception, asyncio.CancelledError):
                    if window is not None and self._window is window:
                        self._stop_observing()
                        self.async_set_updated_data(self.data)
                    raise
            if handoff is Handoff.NOT_SENT:
                assert refusal is not None
                record = RequestRecord(
                    kind=kind,
                    trace=trace,
                    ha_reply=handoff,
                    protocol_acceptance=ProtocolStatus.NOT_OBSERVED,
                    verdict=None,
                    requested_watts=requested_w,
                    requested_ma=requested_ma,
                    reason=refusal[1],
                )
                trace.handoff = handoff
                trace.finish(detail=record.reason)
                # A refusal cannot interrupt a service call still in progress.
                if adapter is self.adapter and (
                    self._window is window
                    or (
                        self._tagged_address is None
                        and self._active_handoff is not None
                        and not (
                            self._window
                            and self._window.request.action is Action.START
                            and action is Action.START
                        )
                    )
                ):
                    self._stop_observing()
                    self._last_dispatch = None
                    self.last_record = record
                    self.async_set_updated_data(self.data)
                return record

            # An early return from on_send disarms the adapter, forcing NOT_SENT.
            assert window is not None
            trace.observe(window.request)
            if window is not self._window:
                trace.assessment = None
                trace.finish(detail="context_changed", verdict=Verdict.CONTEXT_CHANGED)
                # The outlet was closed or rebound while HA was responding.
                assert dispatched is not None
                result = replace(
                    dispatched,
                    ha_reply=handoff,
                    verdict=Verdict.CONTEXT_CHANGED,
                )
                if self._last_dispatch is dispatched:
                    self.last_record = result
                    self.async_set_updated_data(self.data)
                return result
            self._active_handoff = handoff
            if self.mapped:
                self.refresh_states()
            result = self.evaluate_last_request()
            assert result is not None
            return result


class OutletEntity(CoordinatorEntity):
    """Keep unknown values distinct from a missing source and from zero."""

    _attr_has_entity_name = True

    def __init__(self, outlet, key, role):
        super().__init__(outlet)
        self.role = role
        self._attr_translation_key = key
        entry = outlet.entry
        self._attr_unique_id = f"{entry.unique_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.unique_id)},
            name=entry.title,
        )

    @property
    def available(self):
        if self.coordinator.data is None:
            return False
        if self.coordinator.mapped:
            # Missing inputs are unknown independently of the other roles.
            return True
        for role in {
            self.role,
            self.coordinator.spec.primary,
        }:
            entity = self.coordinator.ids.get(role)
            state = self.hass.states.get(entity) if entity else None
            if (
                not state
                or state.state == STATE_UNAVAILABLE
                or state.attributes.get("restored")
            ):
                return False
        return True


async def _async_reload_entry(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)


async def async_setup(hass, config):
    from .tagged_start import register

    register(hass)
    return True


async def async_setup_entry(hass, entry):
    if entry.data["backend"] == "simulator":
        from .virtual import VirtualOutlet

        outlet = entry.runtime_data = VirtualOutlet(hass, entry)
        await hass.config_entries.async_forward_entry_setups(entry, [Platform.SENSOR])
        outlet.register()
        return True
    outlet = entry.runtime_data = Outlet(hass, entry)
    await outlet.restore_sessions()
    outlet.bind()
    entry.async_on_unload(outlet.close)
    entry.async_on_unload(
        hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, outlet.bind)
    )
    entry.async_on_unload(entry.add_update_listener(_async_reload_entry))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass, entry):
    if entry.data["backend"] == "simulator":
        return await hass.config_entries.async_unload_platforms(
            entry, [Platform.SENSOR]
        )
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        entry.runtime_data.close()
        await entry.runtime_data.flush_sessions()
    return unloaded


async def async_remove_entry(hass, entry):
    if entry.data["backend"] == "ocpp":
        await _history_store(hass, entry).async_remove()
