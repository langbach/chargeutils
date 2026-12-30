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
| power_step_w | Positive integer step from zero in watts, when known. |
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
