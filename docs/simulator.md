# Simulator guide

Each CLI pipeline is an independent experiment on one connected outlet.
There is no network access or persistent state. Use a single Python
`Simulator` instance for a sequence of state changes. Independent invocations
of `apply` cannot detect a replay across processes.

## Virtual outlet in Home Assistant

In a development build of the custom integration, add **Chargeutils →
Bidirectional simulator**. Confirm once. One **Chargeutils Simulator**
device appears with two sensors. The activity enum reports `idle`,
`charging` or `discharging`. Its attributes include connection, session ID,
both ceilings and the direction currently authorized to start. Power to
vehicle is signed in watts. Keep these synthetic readings out of physical
energy accounting and automations that control real loads.

### Select a power profile

The simulator starts in `g2v` with zero demand. While idle, use
`chargeutils.simulate_configure` to select a profile and set
`home_demand_w`, the static residual demand excluding this outlet.
The HA preset sets vehicle, charger and installation to the same profile.
Omitting either setting preserves it. Stop before changing either setting.
A reload returns to the defaults.

All profiles support charging. With 1,000 W of household demand, a 2,000 W
discharge ceiling and explicit start permission where supported, these
outcomes apply to separate start attempts from idle.

| Profile | Discharge 1,000 W | Discharge 2,000 W |
| --- | --- | --- |
| `g2v` | Unsupported | Unsupported |
| `v2h` | Grid flow 0 W | Rejected, exceeds household demand |
| `v2g` | Grid flow 0 W | Grid flow −1,000 W (export) |

The activity sensor exposes `profile`, `home_demand_w`, `grid_w` (positive
import), `discharge_ceiling_w` and `last_request`. The latter reports the
last start, target change or stop submitted to the simulator, with outcome
and reason. A schema error never reaches the simulator.

### Run a V2H session

The following admin actions exist only while the simulator is loaded.
They act exclusively on the single virtual outlet. They accept no entity,
device or station target. Each row represents a separate call in order.

| HA action | Data | Expected power |
| --- | --- | ---: |
| `chargeutils.simulate_configure` | `{profile: v2h, home_demand_w: 2000, max_charge_w: 5000, max_discharge_w: 2000, start_allowed: charge}` | 0 W |
| `chargeutils.simulate_start` | `{direction: charge, target_w: 5000}` | +5,000 W |
| `chargeutils.simulate_set_target` | `{direction: charge, target_w: 1600}` | +1,600 W |
| `chargeutils.simulate_stop` | `{direction: charge}` | 0 W |
| `chargeutils.simulate_configure` | `{max_charge_w: 5000, max_discharge_w: 2000, start_allowed: discharge}` | 0 W |
| `chargeutils.simulate_start` | `{direction: discharge, target_w: 2000}` | −2,000 W |
| `chargeutils.simulate_set_target` | `{direction: discharge, target_w: 1600}` | −1,600 W |
| `chargeutils.simulate_stop` | `{direction: discharge}` | 0 W |

A planner should check for idle before requesting the next direction.
Omit `start_allowed` when replacing the ceilings to revoke permission.
Changing the ceilings alone never starts or stops a transfer. Each HA call
creates a fresh request. The caller must discard stale plans before calling.
Restarting HA or reloading the entry resets both ceilings, clears permission
and ends the simulated session. Entity identities survive a restart.

## Charge and discharge on one outlet

Run the [directional example](../examples/directional.py) from the repository
root after installing the package. It uses the Python-only
`DirectionalSimulator` with the [directional contract](directional-power.md).
The example selects V2H with a 2,000 W household load. The OCPP and Matter CLI profiles remain charge-only.

```sh
python examples/directional.py
```

| Operation | Charging session | Discharging session |
| --- | ---: | ---: |
| Start | +5,000 W | −2,000 W |
| Change target | +1,600 W | −1,600 W |
| Stop | 0 W | 0 W |

This synthetic outlet follows targets immediately. It models neither battery
capacity nor a wire protocol. Its charge range is 1,400–11,000 W in 100 W
steps. Discharge supports 400–5,000 W in 200 W steps. Both ceilings start
at zero. Use `configure` to replace both ceilings and optionally grant one
start direction while idle. Lowering a ceiling never sends a command.
Stop the active session explicitly, observe idle and grant fresh permission
before reversing. Reconnecting with `change_session()` resets both ceilings
and clears permission.

Read with `sim.read()` before preparing each request. Requests expire after
60 seconds. While dispatch is paused, the latest eligible request wins.
Every policy update and every send consumes the previous revision, including
a rejected send. An unknown reply simulates a lost response after execution.
Read the outlet again to see what happened. Dispatch pause and resume only
control the test queue.

### First starts and loss of continuity

A positive ceiling alone never starts a car. While idle, withdraw a pending
start on user cancellation with `sim.configure(envelope)` (omit
`start_allowed`). This changes the revision even if the ceiling stays the
same. For an active transfer, explicitly request a stop for its session.

Each simulator instance and each connection transition receives a fresh
opaque epoch. Replaying a request from another instance or connection
returns `stale_context`. Changed policy returns `superseded`. Neither sends
a start. Keep the original request when checking whether it remains valid.
Rebuilding it from the latest state would apply the old intent to a new car.
After a rejection, a new start requires a fresh decision and permission.
A late reply describes only the original request.

The directional simulator checks connection identity at the final send.
A real adapter that can miss a cable change needs the backend to compare
the expected connection at dispatch and reject mismatches atomically.
A matching connector number and a timer cannot establish continuity.
The simulator does not enable automatic retries or physical starts.

## Compare two capability profiles

The initial state is a charging car drawing 11,040 W. Both profiles accept
4,140–11,040 W inclusive. They are illustrative choices for one synthetic
three-phase outlet. Real devices differ.

| Profile | Example control | Step |
| --- | --- | --- |
| `ocpp` (default) | Watt limit | 1 W |
| `matter` | Whole amperes at 230 V on each of three phases | 690 W |

Run these commands after [installation](../README.md#try-the-simulator-locally).

```sh
evchargectl snapshot --profile matter
evchargectl snapshot | evchargectl limit 6901 | evchargectl validate
evchargectl snapshot --profile matter | evchargectl limit 6901 | evchargectl validate
```

The last command exits with status 1 and reports `out_of_range`.
Inspect `snapshot.capabilities.power_step_w` to choose a representable value.
The simulator never rounds a ceiling up. Real adapters must establish their
own conversion rules and dispatch guarantees.

## Compose a pipeline

Each stage reads or writes a single JSON object with `schema` set to
`chargeutils.sim.v1`, a `profile` and a `kind`. Times carry a UTC offset.
Diagnostics go to stderr. Enable `set -o pipefail` in Bash to catch failures
upstream. Use `tee` to inspect intermediate objects.

| Command | Input → output | Behaviour |
| --- | --- | --- |
| `snapshot` | none → snapshot | Read initial state. |
| `limit W`, `clear`, `start`, `stop` | snapshot → command | Prepare one request. Optional `--ttl` in seconds from observation (default 60) and `--revision` (default 1). |
| `validate` | command → command | Forward eligible requests. No reservation. |
| `apply` | command → result | Recheck against a fresh simulator, attempt dispatch and attach a new snapshot. |
| `verify` | result → evidence | Compare an accepted limit with a matching reading up to 30 seconds old. Other actions yield unknown. |
| `replay` | none → replay | Run a self-contained two-command queue experiment. |

Exit codes are 0 for success, 1 for a refused request, uncertain outcome or
unverified limit, and 2 for invalid input or usage. An unsuccessful `apply`
still emits a result. Only use trusted simulation documents. An edited JSON
document is never evidence about a physical charger.

```sh
evchargectl snapshot | evchargectl stop | evchargectl apply
evchargectl snapshot | evchargectl limit 6900 | evchargectl apply --reply unknown | evchargectl verify
```

The second pipeline intentionally exits 1. In this scenario the simulated
device changed its limit but its reply was lost. The caller cannot treat
the attempt as a confirmed success or safely retry it. Use `--reply rejected`
to model an explicit refusal with no change.

## Keep state in Python

```python
import asyncio
from datetime import timedelta
from chargeutils.model import Action, Command
from chargeutils.simulator import Profile, Simulator


async def main():
    sim = Simulator(Profile.MATTER, reply_delay=0.01)
    before = await sim.snapshot(sim.target)
    command = Command(
        before.context,
        1,
        Action.LIMIT,
        before.observed_at + timedelta(seconds=60),
        6900,
    )
    result = await sim.apply(command)
    after = await sim.snapshot(sim.target)
    print(result.outcome, after.power_w, after.current_limit_ma)
    print((await sim.apply(command)).reason)


asyncio.run(main())
```

The expected output is `accepted 6900 10000` and then `superseded`. Each
instance uses a single event loop. It registers eligible revisions before
waiting for the send lock and checks again immediately before dispatch.
Cancellation does not revive an older revision. A start or stop that changes
the session resets the simulated limit and revision streams. The model
assumes instantaneous power response, a fixed voltage and no battery taper.
