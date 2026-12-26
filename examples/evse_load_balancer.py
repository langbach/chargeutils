"""Copy into the load balancer's chargers package. For simulated HA only."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta

from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)

from chargeutils.control import ControlState, OutletControl
from chargeutils.home_assistant import MatterAdapter, OcppAdapter
from chargeutils.model import Target
from chargeutils.sources import CONTROL_DOMAINS, SOURCES, matches

from ..const import CHARGER_DOMAIN_OCPP, Phase
from ..ha_device import HaDevice
from .charger import Charger, PhaseMode

_BACKENDS = {CHARGER_DOMAIN_OCPP: OcppAdapter, "matter": MatterAdapter}


class ChargeutilsCharger(HaDevice, Charger):
    current_change_settle_time = 1

    def __init__(self, hass, config_entry, device_entry):
        HaDevice.__init__(self, hass, device_entry)
        Charger.__init__(self, hass, config_entry, device_entry)
        self._hass = hass
        self._data = config_entry.data
        self._station = device_entry.id
        self._phases = tuple(Phase)
        self._unsub = []

    @staticmethod
    def is_charger_device(device):
        return any(domain in _BACKENDS for domain, _ in device.identifiers)

    def _bindings(self):
        self.refresh_entities()
        entries = self.entities
        if isinstance(entries, Mapping):
            entries = entries.values()
        entries = [item for item in entries if not item.disabled]
        (primary,) = (
            item
            for item in entries
            if item.platform in _BACKENDS
            and matches(item, SOURCES[item.platform].primary, item)
        )
        backend = primary.platform
        spec = SOURCES[backend]
        bindings = {}
        for role in (spec.domains | CONTROL_DOMAINS[backend]).keys() - {"power"}:
            candidates = [
                item.entity_id for item in entries if matches(item, role, primary)
            ]
            # Matter also reports a writable limit as a sensor.
            numbers = [item for item in candidates if item.startswith("number.")]
            candidates = numbers or candidates
            if len(candidates) > 1 or (not candidates and role in spec.required):
                raise ValueError(f"Expected one {role} on {self._station}")
            if candidates:
                bindings[role] = candidates[0]
        return backend, bindings

    async def async_setup(self):
        backend, bindings = self._bindings()
        guard = self._data.get("handover_entity")
        if backend == "matter":
            bindings["start_supported"] = True
        self._adapter = _BACKENDS[backend](
            self._hass,
            Target(self._station, "1"),
            **bindings,
            profile_type=self._data.get("profile_type", "A"),
            phases=self._data.get("phases"),
            manual_guard=guard,
            allow_manual=bool(guard),
        )
        self._control = OutletControl(self._adapter)
        if backend == CHARGER_DOMAIN_OCPP:
            # Preserve plug transitions even between two timer ticks.
            self._unsub.append(
                async_track_state_change_event(
                    self._hass, [bindings["status"]], self._observe_status
                )
            )
        self._unsub.append(
            async_track_time_interval(self._hass, self._tick, timedelta(seconds=1))
        )

    async def _observe_status(self, event):
        before = event.data.get("old_state")
        after = event.data.get("new_state")
        self._adapter.observe_status(
            after.state if after else "unavailable", before.state if before else None
        )

    async def _tick(self, now: datetime) -> None:
        await self._control.step()

    async def async_unload(self):
        self._adapter.set_manual(False)
        self._control.set_ceiling(None)
        for unsubscribe in self._unsub:
            unsubscribe()
        self._unsub.clear()

    def set_phase_mode(self, mode: PhaseMode, phase: Phase | None = None) -> None:
        self._phases = (phase,) if phase is not None else tuple(Phase)

    def has_synced_phase_limits(self) -> bool:
        return True

    async def set_current_limit(self, limit: dict[Phase, int]) -> None:
        if self._unsub:
            self._control.set_ceiling(min(limit.values()) * 1000)
            await self._control.step()

    def _limits(self, ma: int | None) -> dict[Phase, int] | None:
        return None if ma is None else dict.fromkeys(self._phases, ma // 1000)

    def get_current_limit(self) -> dict[Phase, int] | None:
        view = self._control.view
        if view.state in (
            ControlState.APPLYING,
            ControlState.HELD,
            ControlState.RESUMING,
        ):
            return self._limits(view.ceiling_ma)
        if view.applied_ma is None and view.ceiling_ma is None:
            # The balancer needs a value before it can send its first limit.
            return self._limits(view.maximum_ma)
        return self._limits(view.applied_ma)

    def get_max_current_limit(self) -> dict[Phase, int] | None:
        return self._limits(self._control.view.maximum_ma)

    def car_connected(self) -> bool:
        return self._control.view.plugged is True

    def can_charge(self) -> bool:
        return (
            self.car_connected()
            and self._adapter.yielding()
            and self._adapter.allow_manual
            and self._control.view.state is not ControlState.BLOCKED
        )

    def is_charging(self) -> bool:
        return self._control.view.charging is True
