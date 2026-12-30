"""Simulate charging and discharging on a single outlet."""

import asyncio

from chargeutils.directional import EnergyDirection, PowerEnvelope, PowerRequest
from chargeutils.model import Outcome
from chargeutils.simulator import DirectionalSimulator


async def main() -> None:
    sim = DirectionalSimulator()
    limits = PowerEnvelope(max_charge_w=5000, max_discharge_w=2000)

    async def send(request: PowerRequest) -> None:
        result = await sim.apply(request)
        if result.outcome is not Outcome.ACCEPTED:
            raise RuntimeError(result)
        state = sim.read()
        print(state.charging_activity, state.snapshot.power_w, "W")

    for direction in EnergyDirection:
        sim.configure(limits, start_allowed=direction)
        await send(
            sim.read().start(direction=direction, target_w=limits.ceiling(direction))
        )
        await send(sim.read().set_target(direction=direction, target_w=1600))
        await send(sim.read().stop(direction=direction))


if __name__ == "__main__":
    asyncio.run(main())
