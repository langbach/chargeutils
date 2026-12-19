# Energy manager experiments

Choose one controller per outlet. These experiments translate a single
decision into a budget, attempt it on a guarded simulator and return a
measurement. They do not connect a live charger to a running control loop.

| Source | Input | Feedback | Scope tested |
| --- | --- | --- | --- |
| HSEM v7.2.0 | Current-limit sensor in A | Charging state and measured W | Upstream Python sensor, synthetic coordinator cycle |
| OpenEMS 2026.12.0 | ManagedEvcs limit in W | Local ActivePower projection | MQTT channel replay with a real broker, no Edge runtime |
| evcc 0.321.1 | Custom charger enable and maxcurrent setters | Status, enabled and power | evcc binary, local broker and simulator in both directions |

## Run one cycle

```sh
evchargectl negotiate hsem < examples/planners/hsem.json
evchargectl negotiate openems < examples/planners/openems.json
evchargectl negotiate evcc < examples/planners/evcc.json
```

The [sample files](../examples/planners) are fixtures. The CLI treats the
input as arriving now, uses a 30-second window and creates a fresh simulator.
Choose `--profile matter` to test whole-amp steps. For AC inputs, the default
is three phases at 230 V per phase. Conversion assumes balanced load and
unity power factor. These are simulation settings. The caller must know the
actual topology before interpreting amps as watts.

The [Python API](../src/chargeutils/energy.py) binds one ceiling to a context,
revision and expiry. The manager returns the budget once. The controller reads
again after allocation and keeps the command result separate from the next
observation. An MQTT deadline is capped by the oldest contributing message.
The host owns monotonic revisions, ordering, timeout policy and renewal.
Messages must belong to the same decision and outlet. A host must discard
cached inputs on disconnect, disable or session change.

Zero requests a guarded stop. A positive ceiling never starts charging.
The draft declines an infeasible positive budget and reports actual draw.
**A refusal can leave the previous draw in place.** For example, a 3,000 W
request at a 4,140 W minimum needs the caller to consider pausing. Expiry
does not release an existing limit. A one-shot replay has no watchdog.

Both HA adapters decline automatic dispatch, including stop, because standard
HA service calls cannot enforce the final session and revision check. The
manual HA methods are never a fallback for an automated budget.

### HSEM

Use the [live current ceiling](https://github.com/woopstar/hsem/blob/v7.2.0/docs/ev-surplus-charging-automation.md).
Zero, unknown, unavailable and restored values withhold permission. The
schedule and calculated power do not grant permission. The CLI fixture
selects the primary sensor. The Python decoder accepts a sensor selected
by the host. A fixed phase count must match the sensor topology.
Switchable phases require additional information. The host must enforce
sample freshness and detect a missing sensor. Feedback is available to the
host without writing to HSEM diagnostic sensors.

### OpenEMS

The [ManagedEvcs channel](https://github.com/OpenEMS/openems/blob/2026.12.0/io.openems.edge.evcs.api/src/io/openems/edge/evcs/api/ManagedEvcs.java)
is SetChargePowerLimit, in whole watts. The default example subscribes to
`edge/edge0/channel/evcs0/SetChargePowerLimit`. Verify the channel is actually
exported by your [Edge MQTT controller](https://github.com/OpenEMS/openems/blob/2026.12.0/io.openems.edge.controller.api.mqtt/readme.adoc).
The receiver ignores other channels by rejecting mismatched topics. It rejects
a retained delivery on subscription. A subsequent live publication can be
used, even if the broker also stores it for future subscribers. A global
lastUpdate cannot refresh an older decision. The experiment never writes
to Edge or republishes its setpoint. A native OpenEMS EVCS driver is outside
this experiment.

### evcc

The [custom charger](https://github.com/evcc-io/evcc/blob/0.321.1/assets/js/components/Config/defaultYaml/customCharger.yaml)
uses two separate MQTT setters. A fresh false enable overrides the current.
A true enable requires a matching, fresh whole-amp maximum. Feedback maps
disconnected, connected and charging to A, B and C respectively. Missing
facts remain unknown. The [loopback test](../integration_tests/evcc_mqtt.py)
includes the evcc configuration, uses a temporary database and keeps the
publisher alive until both commands arrive. The simulator is already
charging at the start of this test.

## Optional upstream tests

For HSEM, use Python 3.14.2+ and a checkout of woopstar/hsem at v7.2.0.
Set HSEM_ROOT to its root. Only the sensor and its dependencies are needed.

```sh
python -m pip install . pytest homeassistant==2026.12.2 'numpy>=2,<3' 'scipy>=1.14,<2'
PYTHONPATH="$HSEM_ROOT" python -m pytest integration_tests/hsem_sensor.py integration_tests/ha_core.py
```

For the MQTT tests use a separate Python 3.13 environment with Mosquitto 2
and evcc 0.321.1 on PATH. The tests launch temporary loopback brokers.

```sh
python -m pip install . pytest pytest-asyncio amqtt==0.12.2
python -m pytest integration_tests/evcc_mqtt.py integration_tests/openems_mqtt.py
```
