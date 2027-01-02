# Home Assistant adapters

For the UI and per-outlet hand-over, see [Install the custom integration](installation.md).
The integration calls the library methods below when you enable manual controls.

These are Python adapters for a host integration running on the Home Assistant
event loop. They use `hass.states.get` and, with explicit opt-in,
`hass.services.async_call`. Installing the package alone creates no HA entities,
services or automations. There is no HACS component, discovery or network client.
The command-line simulator always runs independently.

## Read one outlet

Create a long-lived adapter for each physical outlet. The following examples
use placeholder entity IDs. Select the actual entities from the same device
and outlet in HA. The caller is responsible for matching their identity.

```python
from chargeutils.home_assistant import OcppAdapter, MatterAdapter
from chargeutils.model import Target

ocpp = OcppAdapter(
    hass,
    Target("garage", "1"),
    status="sensor.garage_status_connector",
    session_current="number.garage_session_current_limit",
    charge_control="switch.garage_charge_control",
    power="sensor.garage_power",
)

matter = MatterAdapter(
    hass,
    Target("driveway", "1"),
    plug="binary_sensor.driveway_plug",
    supply="binary_sensor.driveway_charging_enabled",
    charging="binary_sensor.driveway_charging",
    current_limit="sensor.driveway_user_maximum_charge_current",
    charge_control="switch.driveway_charging",
)

for adapter in (ocpp, matter):
    reading = adapter.read()
    state = reading.snapshot
    print(state.connected, state.enabled, state.charging, state.current_limit_ma)
    print(reading.adjustable_current, reading.reported_power_w)
```

The same snapshot is available through `await adapter.snapshot(adapter.target)`.
Each adapter addresses one outlet. Station targets are rejected. Recreating
an adapter invalidates earlier contexts.

| Role | OCPP | Matter EVSE |
| --- | --- | --- |
| Vehicle and charging state | Connector status. Suspended means connected without a positive charging flag. Preparing alone cannot prove connection. | Plug and charging binary sensors |
| Permission | Unknown. A transaction control switch does not establish permission. | Supply enabled binary sensor |
| Current | Confirmed session value with transaction ID and charger generation | User maximum current sensor, or an explicitly mapped writable number if available |
| Session identity | Reported transaction ID and observed generation | No inferred transaction ID. Plug transitions change the local context. |

A display-only power reading in W or kW appears as `reported_power_w`,
rounded up to a whole watt. Limits and setpoints are never rounded.
The stricter `snapshot.power_w` requires an ISO 8601 `source_timestamp` or
`measured_at` attribute with a UTC offset. The sample must fall within the
current context and no later than the read. If both attributes are present,
they must describe the same instant. An invalid or conflicting timestamp
leaves the measurement time unknown. HA state updates cannot date the sample.
Only a measurement taken after dispatch can show the effect of a command.

## Physical outlet activity

The existing `charging_activity` enum displays `Snapshot.charging_activity`.
Its entity ID and the `charging` binary sensor stay independent. The three
labels are Idle / Hvile, Charging / Oplader and Discharging / Aflader.
See the [checked protocol mapping](contract.md#outlet-activity).

- OCPP uses the connector's Power.Active.Import and Power.Active.Export.
  HA can combine two protocol versions in one status sensor. A bare
  Charging label without a direction-specific sample can leave activity
  unknown. Preparing remains ambiguous even with the plug display override.
- Matter EVSE can expose `evse_discharging_status` on V2X endpoints.
  Confirm the endpoint for each source on a multi-outlet device. Neither
  plug off nor both direction flags off proves idle in this HA projection.
  A generic Matter power sensor has no verified orientation.
- For existing HA entities, list exact comma-separated states under charging,
  idle and discharging. Leave the charging sensor blank to reuse the
  connection status. Include all three lists in the connected states when
  sharing one sensor. List disconnected states separately. Binary plug off
  confirms disconnect only on a binding that actually means unplugged.
- A mapped power sensor is display-only unless you declare `import` or
  `signed`. Only choose signed for an outlet meter with positive EV import,
  negative export and zero guaranteed to exclude both directions. Use a
  separate export role for a non-negative export channel. Never select
  station totals, targets or household net power.
- Existing entries keep their saved sources. To bind additional evidence,
  record your settings and add the outlet again with the desired sources.
  Undated watts may still display. Unknown states and old samples can now
  produce more unknown activity readings. Each reading expires on the
  coordinator's schedule even without a state change.

Loss of a required native binding makes the enum unavailable. Inconclusive
evidence and individual missing mapped inputs can leave the enum unknown.
No activity grants control.

## Manual service calls

By default, both manual request methods return `Handoff.NOT_SENT`.
For a user-operated control, explicitly pass `allow_manual=True` to the
constructor and name a hand-over entity. Check the entity mapping first. A request can affect a real
charger when the host connects to real devices.

```python
async def request_ten_amps(adapter):
    reading = adapter.read()
    limits = reading.adjustable_current
    if limits is None or not limits.permits(10_000):
        return "unavailable"
    return await adapter.request_current(reading.snapshot.context, 10_000)
```

- Also pass `manual_guard="input_boolean.<name>"` (`binary_sensor` or `switch`
  work too). It is required: without a guard nothing is sent. A request is sent
  only while that entity is live (not restored) and exactly `on`, checked
  before queueing and again under the lock. The guard cannot enable writes
  by itself. See [the physical test](physical-test.md).
- `chargeutils.verify.assess` and `judge` classify later readings against a
  `Request`, keeping HA reply, protocol acceptance, offered limit and measured
  power apart. Re-reading the same old value is not evidence. A legitimate
  new session created by `Action.START` is bound unambiguously before
  confirming; reconnects and reused transaction IDs report `context_changed`.
- `request_current` takes positive integer milliamps. It checks HA's current
  min, max and step, converts to the entity's A or mA unit and calls
  `number.set_value`. Set `profile_type="A"` or provide an explicit live A
  profile declaration. The display unit alone cannot enable current writes.
  Missing, conflicting or W-only profiles block current writes.
- `request_power(context, ceiling_w)` and `request_power_for_amps(context, amps)`
  on the legacy number path use nominal `W = A × phases × 230` and floor to whole-amp
  steps without ever exceeding the requested ceiling. OCPP requires a session
  W number with explicit `TxProfile` metadata. Matter has no OCPP profile
  metadata. Only map a Matter number if you have independently verified its
  scope and reset behavior. Never map a station maximum. Both paths refuse when
  `phases` (`1` or `3`) or `profile_type` (`"W"`) is unknown.
- `request_switch(context, Action.START)` and `Action.STOP` target the
  configured charge control switch. Check `snapshot.capabilities.actions`
  for currently available switch operations. These describe device capabilities
  even when manual writes are disabled.
- Requests recheck the observed context and capabilities under a per-adapter
  lock. `HA_COMPLETED` means the HA service returned. Only the charger can
  confirm acceptance. An exception yields `UNKNOWN` without retry and is logged.
  Errors from a start are logged by type only because they can quote the ID tag.
- The integration's buttons, numbers and **Manual control** switch raise
  `HomeAssistantError` with the reason when a request is refused. They also
  raise after an unknown outcome. Check the outlet before retrying that one.
- A manual call can still race with a session change after HA receives it.
  State polling can miss reconnects. Neither adapter offers guarded dispatch.
  The common `Charger.apply` path always returns `NOT_SENT`. Automated watt
  budgets require a backend capable of checking the session, revision and
  deadline at actual transmission.

### Native OCPP session watts

For installations with [ocpp.set_session_limit](https://github.com/lbbrhzn/ocpp/pull/2367),
the existing power request number can send an exact positive integer watt
limit to the current transaction. The option is off by default.

1. Select the matching OCPP Charge Control switch, the independent permission
   switch and profile W. Leave the session power number unbound.
2. Enter both local watt bounds in the outlet options. Use the supported range
   for this installation. Two zeros disable this route. Never use a station
   maximum as a session entity. A previously saved power number prevents
   switching to this route even when temporarily unavailable.
3. The normal manual control and handover checks still apply. The adapter
   requires the registered switch to report an active transaction and generation.
   Missing service, mismatched address, unsupported units or an out-of-range
   target cannot trigger a fallback. No start, pause or automatic retry is made.

The Python equivalent is `OcppAdapter(..., profile_type="W",
session_watts=SessionWatts(min_w, max_w, matches))`. The caller must check
the reported charger name and connector against an independent binding in
`matches(name, connector)`. Call `request_power(context, watts)`. Only
`devid`, `conn_id` and `limit_watts` go to the OCPP action. The caller
owns any conversion from amps, using local voltage, phase count and limits.
The amp conversion helper is disabled on this route.

HA service completion does not confirm the car's power draw. The OCPP
current slider can retain an earlier value and is excluded as evidence for
this route. Check the transaction schedule and independent meter readings.
The action selects its transaction at service handling time. A change between
the final CU check and service handling can still redirect a request. CU
does not enable unattended control.

### Mapping limits

**[lbbrhzn/ocpp v0.15.0](https://github.com/lbbrhzn/ocpp/blob/v0.15.0/custom_components/ocpp/number.py)**
uses a connector's Session Current Limit. The adapter reads `confirmed_current`
instead of the optimistic slider position. It requires a transaction and
charger generation on that number. The session power number must supply
its own transaction, generation and explicit `TxProfile` purpose. Each OCPP
confirmation attribute needs a fresh `source_timestamp` or `measured_at` to count as evidence.
A meter needs its own source time. For a state value such as Matter current
or charging status, a change from the baseline can use `last_changed` when
there is no source timestamp. An attribute-only update cannot establish this.
The component observes from dispatch through the 90-second deadline, including
events during the service call. It retains a bounded summary per request.

Keep station Maximum Current, default profiles and availability switches out
of the mapping. The adapter
never falls back to the station-wide [managed charge rate](https://github.com/lbbrhzn/ocpp/blob/v0.15.0/custom_components/ocpp/services.yaml).

**[Matter in HA Core 2026.12.2](https://github.com/home-assistant/core/blob/2026.12.2/homeassistant/components/matter/sensor.py#L1868-L1878)**
exposes the user maximum current as a sensor. Mapping a sensor can never
enable a write. The writable number scenario is a [proposed feature](https://github.com/home-assistant/core/pull/198697).
Start is disabled by default because the [2026.12.2 switch](https://github.com/home-assistant/core/blob/2026.12.2/homeassistant/components/matter/switch.py#L516-L525)
requests a zero maximum. Set `start_supported=True` only after verifying the
[fix](https://github.com/home-assistant/core/pull/198668) on the installed host.
No discharge control is provided.

## Switch operations and evidence

Use `adapter.request_operation(context, operation)` for explicit intent.
`request_switch`, existing button IDs and the simulator keep their original
start/stop names. The last manual request exposes `operation` on dispatch.

| Adapter | Start | Stop | Evidence |
| --- | --- | --- | --- |
| Matter | `ENABLE_CHARGING` | `DISABLE_CHARGING` | Fresh supply permission from the bound outlet |
| OCPP | `START_TRANSACTION` | `STOP_TRANSACTION` | A fresh new transaction on the same connection, or explicit evidence that the original transaction ended |

An operation for the wrong adapter returns `NOT_SENT`. The usual handover
and manual control checks still apply. A car can draw zero watts after a
successful start. A pause can leave the transaction open.

The current HA adapter cannot infer a confirmed OCPP stop from status alone.
Expect `unknown` at timeout or `context_changed` when identity is lost.
A backend with a trusted end event can call
`ObservationWindow.observe_transaction_end` with the original context,
event timestamp and receipt timestamp. Never derive such an event from a
missing entity, zero power, a switch change or a transaction ID alone.
Check the charger before retrying an inconclusive command.

## Reproduce the HA Core checks

Use a separate Python 3.14.2+ environment for this optional suite.

```sh
python -m pip install . pytest homeassistant==2026.12.2
python -m pytest integration_tests/ha_core.py
```

The [shared scenario](../integration_tests/ha_core.py) creates an isolated HA
state machine and service registry, registers recording handlers and supplies
synthetic states. It exercises OCPP, read-only Matter and a prospective
writable Matter number. It does not load either device integration or send
commands to hardware.

### Manual control and session identity

Enable manual control only after the handover guard is live. If the guard
changes or disappears, explicitly rearm control. Watt requests also require a
configured watt profile. An unsent request cannot be confirmed by a state change.

For OCPP, Chargeutils keeps transaction IDs from both session sources in
Home Assistant storage per config entry, including IDs from conflicting
reports. Closed IDs are also retained to reject stale profiles. A reused ID cannot confirm a new start. The history survives normal
restarts and reloads. A sudden power loss can interrupt a pending save.
Removing the entry deletes its history. Manual permission is never restored.

Tracking also runs in read-only mode to prevent replay after enabling control.
IDs are stored in clear text. Users with access to the last manual request
can read its bound transaction ID. Restrict access to HA, its storage and
backups. Exclude the sensor from Recorder if its history is unnecessary.
Removing the entry does not erase Recorder history or backups. Apply your
retention policy separately to both.

A disconnect retires every outstanding ID, including values seen only
in queued events or restored from a prior run. A delayed transition from
active charging to Preparing also retires the previous session, unless Charge
Control still reports the same open transaction. OCPP 2.x chargers report that
when the car pauses. Release 0.15.0 of the OCPP integration does not expose the
transaction on Charge Control, so there the session stays retired. The adapter
checks the live transaction sources both before queueing and at dispatch.

The history holds up to 4,096 distinct IDs of at most 128 characters each.
If a new ID exceeds either limit or the stored data has an invalid structure,
manual starts and limit changes are blocked (`session_history_full`). Monitoring and stop
requests remain available under their usual conditions.

For direct Python use, pass the pre-dispatch reading as
`baseline=sample_from_reading(before, for_action=True)` for START.
A new OCPP transaction alone cannot prove continuity. After observing a
disconnect, the adapter rejects the previous session's profile even if the
number entity still reports it when the next vehicle connects.

## One RFID tag per start

This experiment builds on [manual control](installation.md#manual-controls-in-020-beta1). It requires the
OCPP change for [#2317](https://github.com/lbbrhzn/ocpp/issues/2317).
The read-only Chargeutils release 0.1.0 cannot start a session.

Use the OCPP action directly if you only need a tag. Use the Chargeutils
action if you also want its outlet binding, handover checks and observation
of the start. Use **one** of these actions per session.

1. Read each card's exact ID from a known transaction. Ensure the OCPP
   authorization policy and the charger accept it.
2. Select the matching OCPP connector status and Charge Control switch in
   Chargeutils. Ensure the previous controller has yielded, the independent
   handover signal is on and manual control is armed.
3. In a trusted automation, select the vehicle before starting. Replace the
   example helper, start button and fictitious tags with your own values.
   An unknown vehicle stops the sequence.

```yaml
- variables:
    tags:
      Ford: "001ABC"
      Volvo: "002ABC"
      Third: "003ABC"
    car: "{{ states('input_select.vehicle_at_garage') }}"
- condition: template
  value_template: "{{ car in tags }}"
- action: chargeutils.start_transaction
  data: "{{ {'outlet': 'button.garage_start_charging', 'id_tag': tags[car]} }}"
```

Render the whole mapping to preserve numeric IDs such as "123456" and
"001234" as strings. Chargeutils refuses another start while the first
start is pending on the same adapter. Check the physical outlet before
retrying after a timeout, reload or restart. This protection is local to
the running adapter and cannot prevent commands from other controllers.

Treat tags as sensitive credentials. Use encrypted OCPP transport (WSS)
with certificate and hostname verification, authenticate the charger
separately and limit which accounts can edit or trigger the automation or
change its vehicle selector. An outlet ID cannot authenticate a charger.
Chargeutils does not configure or enforce transport security, charger
authentication or access to HA helpers. Protect HA backups, avoid real tags
in shared YAML, restrict access to traces and keep logs only as long as needed.

The action requires administrator privileges for direct user calls. It targets
one Chargeutils start button. The normal button still uses the default ID.
The tag is not stored in Chargeutils request attributes. HA traces, the OCPP
integration and charger logs may contain it. Do not publish real IDs.

If the action fails, check the charger before retrying. There is no automatic
fallback. Wait for the charger's StartTransaction and check its ID and the
wallbox app's attribution. Acceptance of a remote start does not prove that
the charger uses the supplied tag for accounting.
