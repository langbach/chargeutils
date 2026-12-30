# Directional outlet power

The experimental [Python module](../src/chargeutils/directional.py) models
requests for one outlet. It does no I/O. Existing charge-only commands,
current limits in mA and adapters remain unchanged. Never translate a
directional request into a legacy charge-only command.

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
- Advance the revision whenever intent, permissions or limits change,
  including revocation and re-grant. Change the connection epoch on
  replug and track session identity. Discard pending requests on loss of
  authority. Never replay a previous start after reconnecting.
- Changing direction requires a separate stop, observed session closure,
  confirmed idle and a newly authorized start. There is no automatic
  reversal, pause or resume. The energy manager owns scheduling and
  decisions about vehicle reserves.
