# Charging contract · draft 1.1

See [Directional outlet power](directional-power.md) for the experimental
Python API for charging and discharging.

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
| charging | The original backend charging flag, including unknown. |
| charging_activity | Read-only direction or idle for one outlet, when established. |
| reportable_activity | Supported read values in capabilities, empty by default. |
| power_w | Signed active power at the target. Import is positive. |
| current_limit_ma | Reported limit in milliamps. Reading grants no write access. |
| min_power_w / max_power_w | Bounds for a positive import limit in whole watts. |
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

## Outlet activity

Draft 1.1 adds optional `Snapshot.charging_activity` and the immutable
`Capabilities.reportable_activity`. Old constructors retain their defaults.
`ChargingActivity` lives in `model`. Its values are `idle` (neither flow),
`charging` (into the EV) and `discharging` (out of the EV). Use Python
`None` for insufficient evidence and always for station targets. A supported
value can be unknown now. Support comes from configured outlet bindings,
independent of actions and current availability. No new control is implied.
The `chargeutils.sim.v1` wire format excludes both additions.

### Checked inputs

Each row describes the input **alone**. A dash means `None`. Raw protocol
states and HA projections have different information content. Only use
states from the current outlet and transaction where applicable.

| Input | Activity or limitation | Source |
| --- | --- | --- |
| OCPP 1.6 ChargePointStatus · Available | idle on confirmed unplug | O1, E |
| Charging | —, no explicit import guarantee | O1, H1 |
| SuspendedEV, SuspendedEVSE | —, no export exclusion | O1, H1 |
| Preparing, Finishing | —, ambiguous transitions | O1, H1 |
| Reserved, Unavailable, Faulted | — | O1 |
| OCPP 2.0.1 ConnectorStatus · Available | — without confirmed unplug | O2 |
| Occupied | —, occupancy only | O2, H2 |
| Reserved, Unavailable, Faulted | — | O2 |
| OCPP 2.0.1 ChargingState · Charging | —, flow without explicit sign | T |
| Idle | idle, no connection in the quoted definition | T |
| EVConnected | —, connection only | T |
| SuspendedEV, SuspendedEVSE | —, no import, export unresolved | T |
| HA Status.Connector · Available | idle under CU's unplug binding | H1, H2, E |
| HA Charging | —, requires directional confirmation | H1, H2, T |
| HA Preparing | —, includes Occupied and EVConnected | H2 |
| HA suspended, finishing, reserved, unavailable or faulted | — | H1, H2 |
| Matter EVSE State · NotPluggedIn | idle | M, Z |
| PluggedInNoDemand | —, no demand alone cannot exclude export | M, Z |
| PluggedInDemand | idle, EVSE prevents flow | M, Z |
| PluggedInCharging | charging | M, Z |
| PluggedInDischarging | discharging | M, Z |
| SessionEnding, Fault | — | M, Z |
| SupplyState · Disabled, ChargingEnabled, DischargingEnabled | — | M, Z |
| DisabledError, DisabledDiagnostics, Enabled | —, permission only | M, Z |
| HA evse_plug off | —, includes SessionEnding and Fault | B |
| HA evse_plug on | —, includes both directions | B |
| HA evse_charging_status on | charging with current plug | B |
| HA evse_discharging_status on | discharging with current plug | B |
| Either or both HA direction flags off | —, lossy and asynchronous | B |
| HA evse_supply_state | —, charging permission | B |
| evcc A, B, C or no status | —, lossy projection | E |
| IEC 61851 pilot A through F | —, no verified pilot mapping | E |

Source keys identify the following upstream revisions and files.

- O1 · `lorenzodonini/ocpp-go` at `b22429c`,
  `ocpp1.6/core/status_notification.go`, and `mobilityhouse/ocpp` at
  `636562e`, `ocpp/v16/enums.py` (ChargePointStatus and Measurand).
- O2 · `lorenzodonini/ocpp-go` at `b22429c`,
  `ocpp2.0.1/availability/status_notification.go`, and `mobilityhouse/ocpp` at
  `636562e`, `ocpp/v201/enums.py` and
  `ocpp/v201/schemas/StatusNotificationRequest.json` (ConnectorStatusEnumType).
- T · `lorenzodonini/ocpp-go` at `b22429c`,
  `ocpp2.0.1/transactions/transaction_event.go`, and `mobilityhouse/ocpp` at
  `636562e`, `ocpp/v201/enums.py` and
  `ocpp/v201/schemas/TransactionEventRequest.json` (ChargingStateEnumType).
- H1 · `lbbrhzn/ocpp` at `2d78542`,
  `custom_components/ocpp/ocppv16.py` (StatusNotification) and
  `custom_components/ocpp/sensor.py` (connector metrics). StatusNotification
  calls `_zero_flow_measurands` at line 2519, which can synthesize zeroes
  for import and export (`custom_components/ocpp/chargepoint.py` lines 1772–1785).
- H2 · `lbbrhzn/ocpp` at `2d78542`, `custom_components/ocpp/ocppv201.py`
  functions `_connector_status_v16`, `_charging_state_v16` and TransactionEvent
  handling. Idle falls back to known occupancy at the connector. HA has no
  separate raw state here.
- M, Z · `project-chip/connectedhomeip` at `8f454b1`,
  `data_model/1.5/clusters/EnergyEVSE.xml` (state summaries) and
  `src/app/zap-templates/zcl/data-model/chip/energy-evse-cluster.xml`
  (StateEnum and SupplyStateEnum).
- B · `home-assistant/core` at `b4267f3`,
  `homeassistant/components/matter/binary_sensor.py` (EnergyEvse mappings).
  The discharge flag requires V2X. `homeassistant/components/matter/sensor.py`
  exposes no lossless EVSE State sensor.
- E · `evcc-io/evcc` at `a6e1043`, `api/api.go` (Status) and
  `charger/ocpp/connector_core.go` (statusClass and OnStatusNotification).
  The comment at line 70 interprets Available as an unplugged cable.
  A merges Available and Unavailable. B merges Preparing, both suspensions
  and Finishing. C denotes Charging. No IEC 61851 text was supplied.
  CU never decodes pilot states from evcc.

### Resolution and time

1. Require a current outlet connection or confirmed disconnect. Discard
   prior-connection samples and reject conflicting transaction or generation
   metadata. Keep display overrides, permission, profiles and intent out.
2. Reject contradictory evidence, including simultaneous active directions,
   flow on disconnect, explicit no-import with import, and charging with
   measured zero import. An expired sample cannot veto newer evidence.
3. Accept an explicit direction or positive directional watts. Use finite
   W or kW and test sign before rounding. A negative import-only channel is
   invalid. Only explicitly oriented EV meters can establish direction.
4. Accept idle on confirmed disconnect, an explicit idle mapping, matching
   zero import and export at the same instant, or a guaranteed two-way
   meter at zero. Independent off flags cannot prove coherent no-transfer.
5. Otherwise leave activity unknown. Reread immediately before use.
   `HASnapshot.observed_at` cannot date all fields. `Reading.activity_sources`
   gives the role, entity, observation time and expiry when known.
   `Reading.refresh_at` schedules the next evaluation, including partial
   expiry. Keep display watts independent.

Native dated inputs expire at 60 seconds exclusive. Undated native flags
require live state with contact loss signalled. All activity meters require
an offset-aware `source_timestamp` or `measured_at`. If both are present
they must agree. HA change and report times cannot date physical samples.
Only combine simultaneous meter samples after the latest outlet transition.

## Existing Home Assistant entities

The `entities` backend binds one outlet. Only the connection source is
required. A binary sensor supplies a boolean. For a status sensor, the user
lists the exact states that mean connected and, separately, charging. A
known state outside a list means false for the original flags. For activity
the optional `idle_states`, `charging_states` and `discharging_states` are
disjoint and case-sensitive. Unlisted states supply no activity evidence.
For a shared status include all three in `connected_states`. Use explicit
`disconnected_states` for unplug. A mapped `power` requires `power_kind`
of `import` or `signed` for activity. Signed requires mutually exclusive
flows with positive import and no masking at zero. `export_power` is a
separate non-negative channel. A switch or binary sensor can
report charging permission. The inversion setting applies to both the
permission reading and the enable switch.

Each role has its own maximum age in seconds (default 900). Use HA's
`last_reported`, falling back to `last_updated`. Missing, undated, future,
restored, unknown, unavailable and expired inputs give unknown readings.
HA refreshes the display at expiry even without a state change. A report
time dates the HA state. Check both report and sample age for mapped meters,
including both boundaries from zero to the role limit.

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
  sensor or number reports the count directly. An unmapped mode such as
  automatic gives no count. A budget never switches phases.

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

An unmapped action returns `not_sent` with `unsupported`. A changed context
returns `stale_context`. A raised service call returns `rejected`. A completed
call returns `accepted` only if a newer report from the actual control
entity shows the sent value in the same context before expiry. Otherwise
`apply` returns `unknown`. For manual requests, `Handoff.HA_COMPLETED`
describes only the service call. Both paths use the same observation
window. The mapped context includes the active phase count. Only an
explicit phase request may change that count during confirmation. A
display-only meter dropping out leaves the connection intact. HA can
confirm a later report and records power evidence separately. A setting cannot
establish actual charging or sustained enforcement.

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
| unknown | The send attempt has an uncertain result. Reconcile before retrying. |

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

## Request traces

A request gets one `trace_id` at entry. The same trace follows the request
through any conversion, queueing, final checks, service call and observation
window. In Python, read `adapter.traces.records` from oldest to newest.
Each record is a JSON-compatible dictionary. Each outlet keeps up to 50
finished records in memory. The simulators also trace their `apply` calls.

The record has `backend`, `steps`, `last_step`, `outcome`, `reason`, `detail`,
`ha_reply`, `protocol_status`, `verdict` and `power_evidence`. Null means
that the fact was unavailable or the step did not apply. Zero and false
are values. Each step has its own `at` time in UTC. The separate source
times below come from the readings the verifier used.

- **request** records the caller, action, original value and unit, target,
  and any supplied context epoch, revision and expiry. `target.station`
  and `target.outlet` are binding identifiers. `outlet_kind` identifies an
  EVSE or connector. Chargeutils never parses a registry ID as a physical
  port number. A tagged start first identifies the selected button and
  resolves the target in a separate **target** step.
- **context** shows the checked epoch, connection, permission to charge,
  profile unit and charger generation when known. **gate** shows the
  configured manual control, hand-over entity, live permission and arming
  as checked. An early refusal can precede a read. Checks can repeat after
  waiting for the lock and after a dispatch callback.
- **translation**, **range** and **rounding** show the inputs and results
  of each conversion. These include the configured voltage, phase count,
  watts per amp, minimum, maximum, step, switch inversion or phase map.
  A mapped amp range uses mA internally. Its HA number receives A.
  **ordering** covers a deadline or an earlier request losing its turn.
- **call** gives the HA domain, service and selected data fields, including
  the entity ID or the OCPP station and connector (`devid`, `conn_id`) when
  supplied. `ocpp_intent` uses OCPP 1.6 message names for the requested
  operation. `matter_command` or `attribute` describes the Matter EVSE
  operation. HA owns the wire exchange. A call records an attempt only.
  An unsent request ends at the refusing step with a `Reason` and no call.
  `detail` can give a more specific explanation from the outlet.
- **answer** records completion, a timeout or a sanitized exception.
  `apply` records the actual result's `Outcome`. For manual requests,
  `ha_reply` records the handoff. A completed HA service call leaves
  `outcome` at `unknown`, even when a later reading confirms the setting.
  CU discards the raw service response. `protocol_status` follows the
  verifier's `protocol_acceptance`. For these HA calls it is `not_observed`.
- **observation** gives the actual setpoint, send time and deadline.
  **confirmation** shows the verifier's reading, value and `source_at`,
  plus `measured_power_w` and its own `power_source_at`. The `Verdict`
  describes the setting or switch. `PowerEvidence` describes the meter.
  A changed context discards evidence. A direct Python handoff without
  an observation window ends at the answer. No extra reads are made.
- **cancelled** marks an interrupted request. **error** records a local
  exception such as a failed read. A request interrupted after a call
  can have an unknown outcome.

The HA outlet closes its trace when observation ends, including expiry,
replacement or a context change. A late reply can classify a frozen window.
A replacement can leave a pending verdict. Each finished trace produces one
`chargeutils_request` event. A refusal during another request has its own
trace even when the sensor must keep showing the active request.

Trace delivery is best effort. CU masks ID tags, selects only known service
fields and discards raw replies. Sensitive exceptions retain their type
only. Keep credentials out of outlet names, caller labels and phase labels.
