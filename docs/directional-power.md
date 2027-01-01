# Directional outlet power

The experimental [Python module](../src/chargeutils/directional.py) models
requests for one outlet. It does no I/O. Existing charge-only commands,
current limits in mA and adapters remain unchanged. Never translate a
directional request into a legacy charge-only command.

Pass `charging_activity` to `Snapshot` when constructing `OutletPower`.
The experimental wrapper now exposes a read-only property. Its separate
constructor argument has been removed. The old import of `ChargingActivity`
still refers to the same enum in `model`. Reassess the outlet and permission
from fresh authoritative inputs before dispatch.

## Phase 1 · immediate control

The energy manager decides when to send a request and chooses the limits.
CU validates each request immediately before dispatch. The expiry rejects
a delayed request. It does not schedule a stop or expire a running session.
Time windows, energy budgets and deadlines belong to a later phase.

`PowerCapabilities` resolves the most restrictive profile of the vehicle,
charger and installation. Each defaults to charge-only. For example, an
export-capable vehicle and charger can be limited to home use.

```python
from chargeutils.directional import PowerCapabilities, PowerProfile

capabilities = PowerCapabilities(
    vehicle=PowerProfile.V2G,
    charger=PowerProfile.V2G,
    installation=PowerProfile.V2H,
)
assert capabilities.effective is PowerProfile.V2H
```

- G2V blocks discharge starts and target changes.
- V2H additionally caps discharge by `home_demand_w`, the current non-negative
  net household demand excluding this outlet. Use `None` if missing or stale.
  Missing demand blocks new discharge and target changes.
- V2G permits export subject to the supplied discharge ceiling. The EMS
  accounts for other flows at the connection point when choosing that ceiling.

Direction-specific adapter capabilities, exact watt steps, limits and
permission still apply. A target above a ceiling is rejected without
rounding. The EMS must monitor changing demand, update its assessment and
send a new target or stop. A single check cannot enforce continuous zero
export. Keep a guarded stop available for an existing session even if
discharge permission is revoked. No physical adapter gains discharge
support from selecting a [simulator profile](simulator.md#select-a-power-profile).

## One direction per request

An energy manager chooses a direction and a positive whole-watt magnitude.
For example, given an idle outlet with explicit discharge permission and
a compatible adapter, a 2 kW discharge request looks like this.

```python
from datetime import timedelta
from chargeutils.directional import EnergyDirection, PowerEnvelope

limits = PowerEnvelope(max_charge_w=5000, max_discharge_w=2000)
# The controller includes limits in the outlet assessment.
direction = EnergyDirection.DISCHARGE
request = outlet.start(direction=direction, target_w=2000)
reason = request.blocked_by(current, now=now, max_age=timedelta(seconds=10))
```

Here, `current` is a fresh authoritative assessment of the outlet and
`now` is timezone-aware. A reason blocks the request. A result of `None`
means only that the checks passed. A future adapter must guard the send
against intervening changes and verify the outcome separately.

Once a matching session has been observed, use the new assessment to
construct each subsequent request and check it again before dispatch.

```python
reduce_power = active.set_target(direction=direction, target_w=1000)
stop = active.stop(direction=direction)
```

## Controller responsibilities

- Build each assessment from coherent readings for one outlet. Positive
  measured watts flow into the vehicle and negative watts flow out.
  Keep missing power as `None`. Use `idle`, `charging` or `discharging`
  only with evidence. A false charging flag alone cannot establish idle.
  Preserve HA unknown and unavailable separately at the integration boundary.
  Both yield `None` for activity when there is no reliable observation.
- Supply effective capabilities independently for each direction. Omit an
  unsupported direction. Start requires a connected idle outlet, no open
  session, explicit permission for that direction and an adapter able to
  enforce the limit from the start. Targets must match the direction's
  range and step (multiples from zero). No rounding is performed.
- Each ceiling independently constrains starts and target changes.
  Zero blocks both in that direction. A change to zero sends nothing
  by itself. To end an active transfer, request a stop for its session.
  A stop remains possible at zero or with missing power telemetry.
- Advance the revision whenever intent, capabilities, demand, permissions or limits change,
  including revocation and re-grant. Change the connection epoch on
  replug and track session identity. Discard pending requests on loss of
  authority. Never replay a previous start after reconnecting.
- Changing direction requires a separate stop, observed session closure,
  confirmed idle and a newly authorized start. There is no automatic
  reversal, pause or resume. The energy manager owns scheduling and
  decisions about vehicle reserves.
