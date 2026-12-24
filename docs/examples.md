# Using Chargeutils with a planner

A cheap hour starts at 02:00. At 02:05 the planner still requests charging.
The car is connected, but the charger reports a suspended session and 0 W.
A notification can tell you to check the car. Starting a second controller
would make it harder to work out why it paused.

Chargeutils 0.1.0 reads the outlet through the OCPP or Matter integration
already connected to Home Assistant. It needs no credentials for your planner.
The examples combine entities in HA or use a local simulator.

## Compatibility

| Source | What you can use | Limits of the evidence |
| --- | --- | --- |
| HA OCPP 0.15 | Vehicle connected, charging, optional reported power in W and session limit in A | Live idle check on a Huawei SCharger-22KT-S0. Session behaviour tested with simulated sources. |
| Matter EVSE | Plug, charging, supply enabled, optional power in W and user current limit in A | Synthetic HA tests. Confirm the endpoint for each source on a multi-outlet device. |
| EV Smart Charging | Compare a planner request with the outlet state | Notification example using HA states |
| EMHASS | Compare the published EV schedule with reported power | History card with a configurable load index |
| evcc | Replay an enable and current request against the simulator | No live charger connection through Chargeutils |

[Install one outlet](installation.md) and open its device page. Replace the
`garage` IDs in each YAML file with your actual Chargeutils entity IDs.
Names vary by language and by outlet. If you change chargers, check the
mapping again. Missing data should stay unknown or unavailable.

## 1. Check a planned window

[Copy the automation YAML](../examples/plan-without-charging.yaml) into the YAML
editor of a new HA automation. Choose the [EV Smart Charging](https://github.com/jonasbkarlsson/ev_smart_charging)
request sensor for the same car. The example uses its default name,
`sensor.ev_smart_charging_charging`.

The automation checks once, five minutes after the request turns on. It
creates one persistent notification if the vehicle has been connected and
charging has been off for the full five minutes. It stays silent if either
reading is missing. A late plug-in or an HA restart can skip the check.
The planner's keep-on option, the vehicle's own timer and its battery target
can all explain a pause. Check those before treating the message as a fault.

For a second outlet, duplicate the automation and change the three entity
IDs and the notification ID. Keep one controller responsible for each outlet.

## 2. Compare planned and reported power

[Copy the history card YAML](../examples/planned-and-reported-power.yaml) into
a manual dashboard card. Select the [EMHASS published deferrable load](https://emhass.readthedocs.io/en/stable/publish_data.html)
that represents the EV. Index 0 is an example. Check that both sensors
report watts and that Recorder keeps their history.

If EMHASS schedules 6,900 W and the outlet reports 4,140 W, the gap is
2,760 W at that point. Compare timestamps and check the vehicle's demand.
A reported value may be stale. This chart cannot prove that the charger
applied a limit, that a particular phase is safe or that solar supplied the car.

## 3. Replay an evcc budget offline

After the [local Python setup](../README.md#try-the-simulator-locally), run
this from the repository root.

```sh
evchargectl negotiate evcc --profile matter < examples/planners/evcc.json
```

The [fixture](../examples/planners/evcc.json) contains the equivalent of
[evcc's enable and maxcurrent outputs](https://docs.evcc.io/en/user-defined-devices/).
The simulator assumes three phases at 230 V. For 10 A, expect
`budget_w` of 6900, `outcome` of `accepted` and `evidence` of `within_limit`.
This command needs neither a broker nor a charger. See the [energy experiments](energy.md)
for the separate MQTT replay and its limits.

## Where control belongs

Manual controls are available for supervised testing in
[0.2.0-beta.1](installation.md#manual-controls-in-020-beta1).
They are outside 0.1.0. Automatic regulation remains a design goal.
An OCPP charger can require a session limit in watts even when HA exposes a
current control in amperes. Never substitute a station maximum for a session limit.
