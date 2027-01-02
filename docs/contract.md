# Charging contract · draft 1

See [Directional outlet power](directional-power.md) for the experimental Python API for charging and discharging.

## Ownership and scope

A station has one or more outlets. A target with `outlet=None` explicitly
addresses the station. A shared station ceiling and an outlet ceiling can
coexist. Neither may clear the other. Start and stop are outlet operations.
The draft assumes a single writer per station. Arbitration among several
controllers remains open.

The [interfaces](../src/chargeutils/interfaces.py) use structural typing.
Adapters need no shared base class. The controller reads a snapshot and can
operate from local user intent alone. With an energy manager, it passes the
snapshot to `allocate`, checks the proposed budget, and returns a command
result or a `DeclinedBudget` and an optional reading through `feedback`.
The `propose_limit` helper accepts only exact positive watt limits. It declines
zero and out-of-range values so the caller can decide how to proceed. No new proposal
(`None`) leaves existing limits alone.

## Facts and units

| Field | Meaning |
| --- | --- |
| connected | A vehicle is plugged into this outlet. |
| enabled | The charger permits charging. |
| charging | The charger reports charging activity. |
| power_w | Signed active power at the target. Import is positive. |
| current_limit_ma | Reported current limit in milliamps. Reading it grants no write access. |
| min_power_w / max_power_w | Known feasible bounds for a positive import limit in whole watts. |
| power_step_w | Whole watt step when known. Mapped numbers use their native origin. |
| observed_at | Time of the observation at source, with UTC offset. |

A reported current limit can have different meanings. The optional
`current_limit_kind` distinguishes a user setting (`user_maximum`) from a
charger-accepted setting for the current transaction (`accepted_session_limit`).
Neither indicates measured current or the effective limit after other profiles
are applied. A missing kind leaves the meaning unspecified. Older clients can
continue to display `current_limit_ma`. When binding the Matter adapter directly,
map its current input to the EVSE user maximum, as the HA configuration flow does.

Missing facts are `None`. Preserve zero and false. Only combine readings
that refer to the same context and observation time. Omit a power reading
when its source time is uncertain. Station power must cover the whole station.
A negative reading does not imply discharge control.

Adapters advertise supported actions explicitly. An adapter with read access
alone returns an empty action set. An adapter exposing amps must know the
phase configuration, voltage and supported steps before it can offer a watt
limit that respects the ceiling. Decline an unsupported conversion. Never
round up past a budget.

## Existing Home Assistant entities

The `entities` backend binds one outlet. Only the connection source is
required. A binary sensor supplies a boolean. For a status sensor, the user
lists the exact states that mean connected and, separately, charging. A
known state outside a list means false. A switch or binary sensor can
report charging permission. The inversion setting applies to both the
permission reading and the enable switch.

Each role has its own maximum age in seconds (default 900). Use HA's
`last_reported`, falling back to `last_updated`. Missing, undated, future,
restored, unknown, unavailable and expired inputs give unknown readings.
HA refreshes the display at expiry even without a state change. A report
time dates the HA state. It cannot date an independent meter sample.

The optional read role `limit` produces one reported maximum in whole mA or
W. The configured unit applies only when the source omits the unit. A site
maximum has `outlet=None`. Only an outlet maximum in A can populate
`Snapshot.current_limit_ma`. Display conversion preserves scope. Separate
meters supply `reported_power_w` and `reported_energy_kwh`. The composite
snapshot leaves `power_w` unknown. The observation window can compare a
meter sample with the sent ceiling when it has a fresh source timestamp.

### Optional controls

- `charge_control` adds start and stop. These enable and disable permission.
  It may be the same switch as `enabled`.
- `limit_control` adds limit and clear. The flow and adapter require explicit
  `control_scope="outlet"`. A site reading can coexist with a different
  writable outlet number. A site number cannot occupy both roles.
- `active_phases` reports the number of phases. `phase_control` advertises
  `phase_counts=(1, 3)` and allows an explicit `request_phases`. Map each
  count to a number, a select option or the on/off state of a switch. When
  both roles share the entity the mapping also decodes its state.
  A separate switch or select uses the same labels. A separate numeric
  sensor or number reports 1, 2 or 3 active phases directly. An unmapped
  mode such as automatic gives no count. A budget never switches phases.

The control number supplies its own unit (A or W), min, max and step.
`EntityCapabilities.current` uses mA and `.power` uses whole W. The reading
exposes the same ranges as `adjustable_current` and `adjustable_power`.
The watt fields also describe an amp range when conversion is possible.
For mapped numbers the step starts at the native minimum. Reject a request
outside the range before rounding down. Clear requests the highest legal
step on this number. It can raise the limit. No site setting changes.

For an amp number, a watt ceiling requires the user's voltage per phase
and either a fresh phase count or a fixed count. At 230 V on three phases,
7 kW allows 10 A with a 1 A step (6.9 kW). With an unknown phase count the
same request is unsupported. Direct amp requests and native W numbers do
not require conversion.

### Dispatch and confirmation

In Python the state-only constructor stays read-only. Writing requires a
service registry, an independent live hand-over entity and manual arming.
HA provides the registry only after the user opts in. Loss of hand-over
or reload revokes arming. A request requires a connected vehicle and a
fresh control target. The adapter checks the context, permission lease
and setpoint again under the dispatch lock. For `apply` it also orders
revisions per stream and checks the exclusive deadline. The local boundary
is the HA service call. HA cannot enforce a revision at the charger, so
`guarded_send` stays false for automatic budget proposals.

Direct callers of `EntityAdapter` must call `observe_disconnect()` for each
connection loss that `read()` may miss, before the next read or command.
Use `connection_lost(state)` to classify queued status events. A transition
between connected modes alone keeps the context.

An unmapped action returns `not_sent` with `unsupported`. A changed context
returns `stale_context`. A watt request that needs an amp conversion returns
`not_sent` with `phase_count_unconfirmed` while waiting for phase feedback.
During this wait the kW number keeps its last known range and step, with
an unknown value. An in-range `number.set_value` call raises an error.
Home Assistant exposes this reason in the `last_request` attributes and
as the `detail` of the `refusal` step in its `trace`.
After every phase write, including a failed or cancelled call, the
`active_phases` report must be strictly newer than the latest call end.
This also applies when control and feedback share an entity and the requested
value appears during the call. A separate sensor must also report after
`phase_control.last_changed` to cover external changes. Retry after the
next phase report or request amps directly. The wait survives a reload or
rebind of the outlet. It is kept in memory only, so a Home Assistant restart
or removing the outlet clears it; manual control then starts disarmed, and
restored states are not read as feedback.

If the service call raises, the entity may already
have applied the change. Both the handoff and the verification verdict
remain `unknown`, even with matching feedback. The adapter does not retry.
After a completed call, `apply` returns `accepted` only if a newer report
from the control entity shows the sent value in the same context before
expiry. Otherwise `apply` returns `unknown`. For manual requests,
`Handoff.HA_COMPLETED` describes only the service call. Both paths use the
same observation window. The mapped context includes the active phase
count. The count must stay fixed during limit confirmation. After a phase
change, wait for the newer `active_phases` report before sending START or
STOP. A request sent earlier cannot be confirmed, even if the report arrives
during verification. The raw `phase_control` state must stay unchanged
during START and STOP confirmation. Switching from `auto` to `eco` changes
the context even when neither mode maps to a count. START may gain an
active count once and STOP may lose it once.

A display-only meter dropping out leaves the connection intact. HA can
confirm a later report and records power evidence separately.
A setting cannot establish actual charging or sustained enforcement.

## Decisions and dispatch

1. The backend issues an opaque context epoch. Change it on reconnect,
   session turnover, or loss of identity, even when a transaction ID is reused.
   A station epoch covers station-level state. Outlet sessions have their own epochs.
2. A budget is a ceiling on imported watts. Zero requests no import. A controller
   may propose a supported stop or report infeasibility to the caller. A 3,000 W
   budget cannot authorize a 4,140 W minimum. Deciding whether to pause or switch
   phases is outside this draft. A budget alone never starts charging.
3. The writer orders revisions per target, epoch and stream. Limit and clear
   share one stream. Start and stop share another. The example uses a single
   budget stream and copies its revision. In production the writer must serialize
   manual and external decisions, discard stale proposals and prevent duplicate
   dispatch. Independent protocol profiles stay outside this managed stream.
4. Immediately before transmission, compare the authoritative context,
   revision, capabilities and clock under the same serialization boundary
   as dispatch. The caller supplies the latest revision for that stream.
   `blocked_by` is a pure check. It cannot lock a queue, deduplicate a request,
   detect an offline charger or enforce a deadline remotely.
5. The deadline is exclusive. Never send a queued request at or after expiry.
   Expiry does not undo a delivered command. A controller must arrange a
   backend-supported expiry or a separate reconciliation policy for temporary
   limits. An adapter unable to enforce the requested guarantees must decline.

## Outcomes and evidence

| Outcome | What the caller knows |
| --- | --- |
| not_sent | Dispatch was refused. Inspect the reason. |
| accepted | The backend received an affirmative acknowledgement. |
| rejected | The backend received an explicit refusal. |
| unknown | A send was attempted and its result is uncertain. Reconcile before retrying. |

`sent_at` records the transmission attempt. `observe_limit` checks one fresh
post-send reading from the same context for an accepted limit, before expiry.
It returns `within_limit`, `above_limit` or `unknown`. A fresh reading of
zero is compatible with a ceiling even if the car is idle. Verification of
sustained enforcement, settling time and meter tolerance remains open.

## What to test with adapters

- [OCPP](https://github.com/lbbrhzn/ocpp/discussions/2321) · can an obsolete
  write or clear be cancelled at the actual send point?
- [Matter EVSE](https://github.com/home-assistant/core/pull/198697) · distinguish
  an exposed current sensor from writable control. Can the adapter determine
  whether a session changed while waiting?
- Two outlets · keep one station budget while replacing a single outlet limit.
  Check a timeout, a reused transaction ID and a stale meter sample.

The draft models charging only. Export control, persistent scheduling, a production
wire format and transport-specific guarantees require separate decisions.

## Multiple reported limits

`Snapshot.limits` is a tuple of independent observations. It defaults to empty.
The existing current fields still describe the primary source. Additional
observations never replace it, authorize a command or change the v1 simulator
format. There is no implicit minimum across units, targets or times.

Each `ReportedLimit` records a target, a non-negative integer value in mA or W,
a meaning, a source and a lifetime. Zero is a value. A missing reading is
omitted. A session setting carries the full context including its generation.
A timed limit requires an exclusive expiry. A session limit can also expire
before its session ends. Expiry describes the setting, independently of any
command deadline. Check expiry and freshness before using a reading. The
collection is descriptive and retains historical observations.

The source timestamp is optional and independent of the snapshot timestamp.
An undated value may be displayed but cannot confirm a recent command. The
adapter never substitutes HA state-change time for source time. An accepted
session setting does not establish the effective ceiling or measured power.

### Read-only Python example

```python
from chargeutils.home_assistant import LimitSensor, OcppAdapter
from chargeutils.model import Target

adapter = OcppAdapter(
    hass,
    Target("garage", "1"),
    status="sensor.garage_status_connector",
    session_current="number.garage_session_current_limit",
    limit_sensors=(LimitSensor("sensor.garage_station_limit", Target("garage", None)),),
)
limits = adapter.read().snapshot.limits
```

The example assumes the host has verified the station and explicitly mapped a
separate sensor reporting its maximum. The caller must verify each source and
its physical scope. An HA device ID alone cannot establish that relationship.
Use only maximum-setting sensors. An ordinary meter can have identical units.
The adapter accepts A, mA, kW and W when exactly representable in mA or W.
The additional sensors have unknown lifetime and confer no write access.
Use non-sensitive source identifiers. Keep credentials and RFID tags out of
source names and snapshots.

Bindings are optional in Python. The packaged HA configuration flow continues
to select the original sources. It neither discovers nor subscribes to extra
sensors automatically. Hosts using the Python API must refresh on changes.
