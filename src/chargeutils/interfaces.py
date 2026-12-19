"""Structural interfaces. Implementations choose the transport and storage."""

from typing import Protocol

from .model import Budget, Command, DeclinedBudget, Result, Snapshot, Target


class Charger(Protocol):
    async def snapshot(self, target: Target) -> Snapshot:
        """Read without changing the charger."""
        ...

    async def apply(self, command: Command) -> Result:
        """Recheck at dispatch. Never downgrade a guarded request silently."""
        ...


class EnergyManager(Protocol):
    async def allocate(self, snapshot: Snapshot) -> Budget | None:
        """Propose a budget for this context, or make no new proposal."""
        ...

    async def feedback(
        self, result: Result | DeclinedBudget, observation: Snapshot | None
    ) -> None:
        """Receive a decision or command outcome and available measurements."""
        ...
