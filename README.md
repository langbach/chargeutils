# chargeutils

**Your planner says “charge now”. Is the car actually charging?**

Chargeutils puts connection, charging state and optional power and current
readings on one Home Assistant device per outlet. An OCPP charger can report
a suspended session while a Matter EVSE reports a connected plug and no
charging. Both can use the same dashboard layout and alert logic.

![Load balancing, price and departure functions send chargeutils one request. Chargeutils turns it into commands for OCPP, Matter and other connections, and reports what happened.](docs/images/where-chargeutils-fits.svg)

The functions decide how much the car may draw, and when. Chargeutils is meant
to turn that into commands each charger understands and to report what happened.
Today only reading through OCPP has been tested on a real charger. Tesla cloud
would control the car, not the wall charger, so it would work for Tesla cars only.

[Install 0.1.0 from a custom Marketplace repository](docs/installation.md)
and keep your existing controller. The release only reads HA entities.
It sends no start, stop or limit commands.

Building from this checkout? You can also
[map existing HA charger entities](docs/installation.md#map-existing-ha-entities)
to one outlet. Read power in kW and show a separate site limit. Optional
controls can enable charging, set an outlet limit or select one or three
phases. Control starts off. It requires an independent permission entity
and manual arming. Check **Last request** for fresh feedback from the
mapped control. The control tests use simulated entities.

[0.2.0-beta.1](https://github.com/langbach/chargeutils/releases/tag/0.2.0-beta.1) adds
opt-in manual control and tagged OCPP starts for supervised testing with simulated chargers. It requires an
independent handover entity and explicit arming after every reload or loss
of permission. The CLI uses simulated chargers exclusively.

| What do you want to check? | Example |
| --- | --- |
| Is the car idle ten minutes in? | [EV Smart Charging notification][plan] |
| The plan called for more power than the car used | [EMHASS history card](docs/examples.md#2-compare-planned-and-reported-power) |
| How a controller budget translates into a limit | [evcc simulator replay](docs/examples.md#3-replay-an-evcc-budget-offline) |

[plan]: docs/examples.md#1-check-a-planned-window

In this checkout, [outlet activity](docs/contract.md#outlet-activity) reports
`idle`, `charging` or `discharging` when the evidence is sufficient. The HA
enum displays the same value as Python's `Snapshot.charging_activity`.
An unknown direction stays unknown even if charging is off.

See [what each backend exposes](docs/examples.md#compatibility) before you choose a source.

For shared OCPP 1.6 chargers, see the [experimental RFID start example](docs/home-assistant.md#one-rfid-tag-per-start).

## Try the simulator locally

Use Python 3.11 or newer. The library has no runtime dependencies.

```sh
git clone https://github.com/langbach/chargeutils.git
cd chargeutils
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
evchargectl snapshot --profile matter | evchargectl limit 6900 | evchargectl validate | evchargectl apply | evchargectl verify
```

The simulator reports `within_limit` for a 6,900 W measurement. Try the same
pipeline with `--profile ocpp`. A single reading cannot prove sustained enforcement.

### Reproduce a race in the send queue

```sh
evchargectl replay
evchargectl replay --reconnect
```

Two decisions arrive while the sender is paused. The original 11,040 W limit
is superseded by 6,900 W. With a reconnect, the original session is stale even
though the transaction ID is reused. Both runs send only 6,900 W.

[Simulator guide](docs/simulator.md) · [Queue implementation](src/chargeutils/simulator.py)
· [Pure Python example](examples/budget.py)

## Compare three energy managers

From the repository root, replay one decision at a time.

```sh
evchargectl negotiate hsem < examples/planners/hsem.json
evchargectl negotiate openems < examples/planners/openems.json
evchargectl negotiate evcc --profile matter < examples/planners/evcc.json
```

All three examples request 6,900 W on the simulated outlet. Each response
separates the command outcome from the measured power. See the
[energy manager guide](docs/energy.md) for what was tested with upstream
software and how to reproduce the MQTT exchange.

## How the read-only integration works

```mermaid
flowchart LR
    O["HA OCPP"] --> C["Chargeutils outlet"]
    M["HA Matter EVSE"] --> C
    E["Mapped HA entities (source build)"] --> C
    C --> V["Dashboard or notification"]
    P["Planner request or schedule"] --> V
```

## Proposed control architecture

```mermaid
flowchart TB
    H["Home Assistant UI and automations"] <--> C["Charging controller"]
    E["Optional home energy manager"] -->|budget and deadline| C
    C -->|capabilities, result and readings| E
    C <--> I["Charger communication interface"]
    I <--> O["lbbrhzn/ocpp via Home Assistant"]
    I <--> M["Matter EVSE via Home Assistant"]
    I <--> A["Other adapters<br/>REST · Modbus · MQTT"]
    O <--> D["Charger or simulator"]
    M <--> D
    A <--> D
    style I fill:#164e63,stroke:#38bdf8,stroke-width:3px,color:#ffffff
    style O fill:#065f46,stroke:#34d399,stroke-width:3px,color:#ffffff
```

Choose one active control path per charger. The controller resolves user
intent and budgets. The backend owns the connection, queue and final checks.
Each outlet exposes its own sensors. Optional manual controls use the selected backend's existing entities.

## Read the draft

- [Contract and failure cases](docs/contract.md) · units, timing and responsibilities
- [Python interfaces](src/chargeutils/interfaces.py) · `Charger` and `EnergyManager`
- [Data model](src/chargeutils/model.py) · snapshots, capabilities, budgets and outcomes
- [Checks](src/chargeutils/checks.py) and [tests](tests/test_contract.py)

## Roadmap

1. **Contracts** — typed draft and executable checks.
2. **Simulation** — available now. Test queued sends, delayed replies and session changes with Python and the JSON CLI.
3. **Home Assistant** — [OCPP and Matter adapters](src/chargeutils/home_assistant.py) with a [shared HA Core test](integration_tests/ha_core.py).
4. **Energy management** — [one decision and feedback cycle](src/chargeutils/energy.py) with three input formats.
5. **Read-only HA integration** — [install and verify one outlet](docs/installation.md).
6. **Manual controls** — [verify hand-over and observed effects](docs/physical-test.md).

## Open discussions

- [Home Assistant · charger entity](https://github.com/home-assistant/feature-requests/discussions/3674)
- [Open Home Foundation · device types](https://github.com/OpenHomeFoundation/roadmap/issues/134)
- [lbbrhzn/ocpp · shared OCPP logic](https://github.com/lbbrhzn/ocpp/discussions/2321)

This is an independent proposal. Feedback is particularly welcome on representing
multi-outlet stations, safe dispatch and evidence from devices with limited telemetry.

## How this code is written and checked

Most of the code and documentation is written and checked by AI. Changes are
normally written in one AI session and reviewed in a separate one. The
automated tests use simulated chargers and synthetic Home Assistant entities.
CI also loads the packaged integration in Home Assistant Core. This finds many
mistakes, but does not show how a physical charger responds to a command, so
[reports from real chargers](docs/physical-test.md) are especially useful.

## Development

See [coverage and control safety](docs/coverage.md) for the CI thresholds and mutation tests.

```sh
python -m pip install -e '.[dev]'
python -m pytest
mypy src tests examples
ruff check .
ruff format --check .
```

## License

[Apache License 2.0](LICENSE)
