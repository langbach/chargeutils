"""Directional outlet requests and pure checks. No transport or automatic resume."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from .checks import _outside
from .model import Action, Capabilities, Context, Reason, Snapshot, _aware, _positive


class PowerProfile(StrEnum):
    G2V = "g2v"
    V2H = "v2h"
    V2G = "v2g"


@dataclass(frozen=True, kw_only=True)
class PowerCapabilities:
    """Maximum supported use at each boundary, independent of start permission."""

    vehicle: PowerProfile = PowerProfile.G2V
    charger: PowerProfile = PowerProfile.G2V
    installation: PowerProfile = PowerProfile.G2V

    def __post_init__(self) -> None:
        if not all(
            isinstance(p, PowerProfile)
            for p in (self.vehicle, self.charger, self.installation)
        ):
            raise ValueError("Expected explicit power profiles")

    @property
    def effective(self) -> PowerProfile:
        profiles = (self.vehicle, self.charger, self.installation)
        if PowerProfile.G2V in profiles:
            return PowerProfile.G2V
        if PowerProfile.V2H in profiles:
            return PowerProfile.V2H
        return PowerProfile.V2G


class ChargingActivity(StrEnum):
    IDLE = "idle"
    CHARGING = "charging"
    DISCHARGING = "discharging"


class EnergyDirection(StrEnum):
    CHARGE = "charge"
    DISCHARGE = "discharge"


@dataclass(frozen=True, kw_only=True)
class PowerEnvelope:
    """Independent whole-watt ceilings. Neither grants authority."""

    max_charge_w: int
    max_discharge_w: int

    def __post_init__(self) -> None:
        for value in (self.max_charge_w, self.max_discharge_w):
            if type(value) is not int or value < 0:
                raise ValueError("Expected non-negative whole watts")

    def ceiling(self, direction: EnergyDirection) -> int:
        if direction is EnergyDirection.CHARGE:
            return self.max_charge_w
        if direction is EnergyDirection.DISCHARGE:
            return self.max_discharge_w
        raise ValueError("Expected an explicit energy direction")


@dataclass(frozen=True, kw_only=True)
class DirectionCapabilities(Capabilities):
    """Effective actions and watt range for one direction at this outlet."""

    bounded_start: bool = False

    def __post_init__(self) -> None:
        super().__post_init__()
        if not isinstance(self.actions, frozenset) or any(
            not isinstance(a, Action) for a in self.actions
        ):
            raise ValueError("Expected an immutable set of actions")


@dataclass(frozen=True, kw_only=True)
class OutletPower:
    """A fresh assessment for one outlet. Missing activity is unknown."""

    snapshot: Snapshot
    charging_activity: ChargingActivity | None
    envelope: PowerEnvelope
    revision: int
    expires_at: datetime
    charge: DirectionCapabilities | None = None
    discharge: DirectionCapabilities | None = None
    start_allowed: EnergyDirection | None = None
    capabilities: PowerCapabilities = PowerCapabilities()
    # Instantaneous allowance supplied by the EMS, excluding this outlet.
    home_demand_w: int | None = None

    @property
    def discharge_ceiling_w(self) -> int:
        profile = self.capabilities.effective
        if profile is PowerProfile.G2V or self.discharge is None:
            return 0
        ceiling = min(self.envelope.max_discharge_w, self.discharge.max_power_w or 0)
        if profile is PowerProfile.V2H:
            return min(ceiling, self.home_demand_w or 0)
        return ceiling

    def __post_init__(self) -> None:
        _positive(self.revision)
        _aware(self.expires_at)
        if not isinstance(self.capabilities, PowerCapabilities):
            raise ValueError("Missing power capabilities")
        if self.home_demand_w is not None and (
            type(self.home_demand_w) is not int or self.home_demand_w < 0
        ):
            raise ValueError("Expected non-negative household demand in whole watts")
        if any(
            c is not None and not isinstance(c, DirectionCapabilities)
            for c in (self.charge, self.discharge)
        ):
            raise ValueError("Expected direction-specific capabilities")
        if self.snapshot.context.target.outlet is None:
            raise ValueError("Expected an outlet")
        if self.start_allowed is not None and not isinstance(
            self.start_allowed, EnergyDirection
        ):
            raise ValueError("Expected a direction for start permission")
        if self.charging_activity is not None and not isinstance(
            self.charging_activity, ChargingActivity
        ):
            raise ValueError("Expected an explicit charging activity")

    def start(self, *, direction: EnergyDirection, target_w: int) -> "PowerRequest":
        return PowerRequest(
            self.snapshot.context,
            self.revision,
            self.expires_at,
            Action.START,
            direction,
            target_w,
        )

    def set_target(
        self, *, direction: EnergyDirection, target_w: int
    ) -> "PowerRequest":
        return PowerRequest(
            self.snapshot.context,
            self.revision,
            self.expires_at,
            Action.LIMIT,
            direction,
            target_w,
        )

    def stop(self, *, direction: EnergyDirection) -> "PowerRequest":
        return PowerRequest(
            self.snapshot.context,
            self.revision,
            self.expires_at,
            Action.STOP,
            direction,
        )


@dataclass(frozen=True)
class PowerRequest:
    """Intent only. Never pass this to a legacy charge-only adapter."""

    context: Context
    revision: int
    expires_at: datetime
    requested_action: Action
    direction: EnergyDirection
    target_w: int | None = None

    def __post_init__(self) -> None:
        _positive(self.revision)
        _aware(self.expires_at)
        if self.context.target.outlet is None:
            raise ValueError("Expected an outlet")
        if not isinstance(self.direction, EnergyDirection):
            raise ValueError("Expected an explicit energy direction")
        if self.requested_action is Action.STOP:
            if self.target_w is not None:
                raise ValueError("Stop takes no target")
        elif (
            self.requested_action is Action.START
            or self.requested_action is Action.LIMIT
        ):
            if self.target_w is None:
                raise ValueError("Start and limit require a watt target")
            _positive(self.target_w)
        else:
            raise ValueError("Unsupported directional action")

    def blocked_by(
        self, current: OutletPower, *, now: datetime, max_age: timedelta
    ) -> Reason | None:
        """Recheck against authoritative input immediately before dispatch."""
        _aware(now)
        state = current.snapshot
        if self.context != state.context:
            return Reason.STALE_CONTEXT
        if self.revision != current.revision:
            return Reason.SUPERSEDED
        # Compare instants even when a local clock repeats an hour.
        now = now.astimezone(UTC)
        if now >= min(
            self.expires_at.astimezone(UTC), current.expires_at.astimezone(UTC)
        ):
            return Reason.EXPIRED
        if (
            max_age <= timedelta(0)
            or not timedelta(0) <= now - state.observed_at.astimezone(UTC) < max_age
        ):
            return Reason.STALE_CONTEXT
        importing = self.direction is EnergyDirection.CHARGE
        caps = current.charge if importing else current.discharge
        if caps is None or self.requested_action not in caps.actions:
            return Reason.UNSUPPORTED
        if caps.guarded_send is not True:
            return Reason.UNGUARDED
        expected = (
            ChargingActivity.CHARGING if importing else ChargingActivity.DISCHARGING
        )
        activity = current.charging_activity
        if self.requested_action is Action.STOP:
            if activity not in (expected, ChargingActivity.IDLE, None):
                return Reason.STALE_CONTEXT
            # A zero budget or missing power reading must not suppress a protective stop.
            return None if self.context.session_id is not None else Reason.STALE_CONTEXT
        if not importing and current.capabilities.effective is PowerProfile.G2V:
            return Reason.UNSUPPORTED
        if state.connected is not True:
            return Reason.STALE_CONTEXT
        if state.power_w is not None and type(state.power_w) is not int:
            return Reason.STALE_CONTEXT
        if self.requested_action is Action.START:
            if caps.bounded_start is not True:
                return Reason.UNSUPPORTED
            if current.start_allowed is not self.direction:
                return Reason.UNGUARDED
            if (
                self.context.session_id is not None
                or activity is not ChargingActivity.IDLE
            ):
                return Reason.STALE_CONTEXT
            if state.charging is True or state.power_w not in (None, 0):
                return Reason.STALE_CONTEXT
        else:
            if self.context.session_id is None or activity is not expected:
                return Reason.STALE_CONTEXT
            if state.charging is not None and state.charging is not importing:
                return Reason.STALE_CONTEXT
            if (
                state.power_w is not None
                and state.power_w != 0
                and (state.power_w > 0) != importing
            ):
                return Reason.STALE_CONTEXT
        watts = self.target_w
        if (
            caps.min_power_w is None
            or caps.max_power_w is None
            or caps.power_step_w is None
        ):
            return Reason.UNSUPPORTED
        if (
            watts is None
            or watts > current.envelope.ceiling(self.direction)
            or (not importing and watts > current.discharge_ceiling_w)
            or _outside(watts, caps)
        ):
            return Reason.OUT_OF_RANGE
        return None
