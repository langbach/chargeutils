# chargeutils

**Can one Home Assistant automation control an OCPP charger today and a Matter charger tomorrow?**

chargeutils explores a common Python interface for EV charging. An outlet can be
connected, enabled and still drawing zero watts. The interface keeps those facts
separate and lets an optional home energy manager propose a temporary power budget.

**Phase 1 · Design draft.** Includes typed contracts, pure checks, a runnable
example and regression tests. No device drivers, live control, Home Assistant
integration or CLI are included. The API may change.

## Try it locally

Use Python 3.11 or newer. The library has no runtime dependencies.

```sh
git clone https://github.com/langbach/chargeutils.git
cd chargeutils
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
python examples/budget.py
```

```text
11040 W -> superseded
6900 W -> eligible
within_limit
```

A newer budget arrived while an earlier limit was waiting. The example
checks both requests against the same revision, then compares a hypothetical
6,820 W reading with the 6,900 W ceiling. One reading within the limit cannot
prove that the charger enforced it.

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
Home Assistant could expose either a dedicated entity or existing entities
grouped by role. This draft leaves that choice open.

## Read the draft

- [Contract and failure cases](docs/contract.md) · units, timing and responsibilities
- [Python interfaces](src/chargeutils/interfaces.py) · `Charger` and `EnergyManager`
- [Data model](src/chargeutils/model.py) · snapshots, capabilities, budgets and outcomes
- [Checks](src/chargeutils/checks.py) and [tests](tests/test_contract.py)

## Roadmap

1. **Contracts** — current draft. Review the boundaries with integration authors.
2. **Simulation** — exercise real queues, delayed replies and session changes.
   Explore a CLI that reads and writes JSON through standard streams.
3. **Home Assistant** — compare OCPP and Matter using the same automation.
4. **Energy management** — test budget negotiation and feedback with external systems.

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
