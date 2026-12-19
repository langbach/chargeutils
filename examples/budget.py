"""Inspect a proposed limit and a later reading, without connecting to a charger."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from chargeutils.checks import blocked_by, observe_limit, propose_limit
from chargeutils.model import (
    Action,
    Budget,
    Capabilities,
    Context,
    DeclinedBudget,
    Outcome,
    Result,
    Snapshot,
    Target,
)


def main() -> None:
    now = datetime.now(UTC)
    outlet = Context(Target("garage", "1"), epoch="connection-4", session_id="42")
    caps = Capabilities(
        frozenset({Action.LIMIT}),
        guarded_send=True,
        min_power_w=4140,
        max_power_w=11040,
    )
    initial = Snapshot(outlet, caps, now, connected=True, enabled=True, charging=True)
    budget = Budget(
        outlet, revision=2, watts=6900, expires_at=now + timedelta(minutes=1)
    )
    command = propose_limit(budget, initial, now=now)
    if isinstance(command, DeclinedBudget):
        print(command.reason)
        return
    older = replace(command, watts=11040, revision=1)
    for proposal in (older, command):
        reason = blocked_by(proposal, initial, latest_revision=budget.revision, now=now)
        print(f"{proposal.watts} W -> {reason or 'eligible'}")

    # A hypothetical reply followed by a measurement from the same outlet.
    result = Result(command, Outcome.ACCEPTED, sent_at=now)
    later = now + timedelta(seconds=5)
    sample = replace(initial, observed_at=later, power_w=6820)
    print(observe_limit(result, sample, now=later, max_age=timedelta(seconds=10)))


if __name__ == "__main__":
    main()
