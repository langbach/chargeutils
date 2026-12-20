# chargeutils

**Can one Home Assistant automation control an OCPP charger today and a Matter charger tomorrow?**

chargeutils explores a common Python interface for EV charging. An outlet can be
connected, enabled and still drawing zero watts. The interface keeps those facts
separate and lets an optional home energy manager propose a temporary power budget.

**Monitor or manually control one outlet in Home Assistant.** [Build and install the
custom integration](docs/installation.md) to display an OCPP or Matter EVSE
outlet. Monitoring is the default. Manual controls require an independent
hand-over entity and explicit arming after every reload or loss of permission.
The CLI continues to use simulated chargers exclusively.

## Try it locally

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

## Proposed architecture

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

## Development

```sh
python -m pip install -e '.[dev]'
python -m pytest
mypy src tests examples
ruff check .
ruff format --check .
```

## License

[Apache License 2.0](LICENSE)
