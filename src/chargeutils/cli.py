"""Unix filters for an isolated, one-shot charging simulation."""

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from datetime import datetime, timedelta
from typing import Any

from . import energy
from .checks import Evidence, observe_limit
from .model import (
    Action,
    Capabilities,
    Command,
    Context,
    CurrentLimitKind,
    DeclinedBudget,
    Outcome,
    Reason,
    Result,
    Snapshot,
    Target,
)
from .simulator import Profile, Simulator, replay, utcnow

Document = dict[str, Any]


def _encode(value: object) -> object:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, frozenset):
        return sorted(value)
    raise TypeError("Unsupported JSON value")


def _unique(items: list[tuple[str, Any]]) -> Document:
    data: Document = {}
    for key, value in items:
        if key in data:
            raise ValueError(f"Duplicate key {key}")
        data[key] = value
    return data


def _context(data: Document) -> Context:
    target = Target(**data["target"])
    return Context(**{**data, "target": target})


def _command(data: Document) -> Command:
    return Command(
        **{
            **data,
            "context": _context(data["context"]),
            "action": Action(data["action"]),
            "expires_at": datetime.fromisoformat(data["expires_at"]),
        }
    )


def _result(data: Document) -> Result:
    return Result(
        **{
            **data,
            "command": _command(data["command"]),
            "outcome": Outcome(data["outcome"]),
            "sent_at": datetime.fromisoformat(data["sent_at"])
            if data["sent_at"] is not None
            else None,
            "reason": Reason(data["reason"]) if data["reason"] is not None else None,
        }
    )


def _snapshot_v1(state: Snapshot) -> Document:
    """Preserve the snapshot fields accepted by existing v1 clients."""
    data = asdict(state)
    data.pop("current_limit_kind")
    data.pop("limits")
    data.pop("charging_activity")
    data["capabilities"].pop("reportable_activity")
    return data


def _snapshot(data: Document) -> Snapshot:
    caps = data["capabilities"]
    if "charging_activity" in data or "reportable_activity" in caps:
        raise ValueError("Activity is outside the v1 schema")
    if data["power_w"] is not None and type(data["power_w"]) is not int:
        raise ValueError("Invalid power reading")
    return Snapshot(
        **{
            **data,
            "context": _context(data["context"]),
            "observed_at": datetime.fromisoformat(data["observed_at"]),
            "current_limit_kind": CurrentLimitKind(data["current_limit_kind"])
            if data.get("current_limit_kind") is not None
            else None,
            "capabilities": Capabilities(
                **{**caps, "actions": frozenset(map(Action, caps["actions"]))}
            ),
        }
    )


def _read(kind: str) -> Document:
    data = json.load(sys.stdin, object_pairs_hook=_unique)
    if (
        not isinstance(data, dict)
        or data.get("schema") != "chargeutils.sim.v1"
        or data.get("kind") != kind
    ):
        raise ValueError(f"Expected a chargeutils.sim.v1 {kind} document")
    return data


def _emit(kind: str, profile: Profile, **payload: object) -> None:
    print(
        json.dumps(
            {
                "schema": "chargeutils.sim.v1",
                "kind": kind,
                "profile": profile,
                **payload,
            },
            default=_encode,
            allow_nan=False,
        )
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Simulate EV charging with JSON. No device I/O."
    )
    sub = parser.add_subparsers(dest="op", required=True)
    snapshot = sub.add_parser("snapshot", help="Read a fresh simulated outlet")
    snapshot.add_argument(
        "--profile", choices=list(Profile), type=Profile, default=Profile.OCPP
    )
    for action in Action:
        propose = sub.add_parser(
            action.value, help=f"Turn a snapshot into a {action.value} request"
        )
        if action is Action.LIMIT:
            propose.add_argument("watts", type=int)
        propose.add_argument(
            "--ttl", type=int, default=60, help="Lifetime in seconds from snapshot"
        )
        propose.add_argument("--revision", type=int, default=1)
    sub.add_parser("validate", help="Check and pass through an eligible request")
    apply = sub.add_parser("apply", help="Apply a request to a fresh simulator")
    apply.add_argument(
        "--reply", choices=["accepted", "rejected", "unknown"], default="accepted"
    )
    sub.add_parser("verify", help="Check a limit against a post-send observation")
    demo = sub.add_parser(
        "replay", help="Queue two budgets, then release the simulated sender"
    )
    demo.add_argument(
        "--reconnect", action="store_true", help="Replace the session between budgets"
    )
    demo.add_argument(
        "--profile", choices=list(Profile), type=Profile, default=Profile.OCPP
    )
    negotiate = sub.add_parser(
        "negotiate",
        help="Replay a single planner input from stdin against the simulator",
    )
    negotiate.add_argument("source", choices=list(energy.Source), type=energy.Source)
    negotiate.add_argument(
        "--profile", choices=list(Profile), type=Profile, default=Profile.OCPP
    )
    negotiate.add_argument("--phases", choices=[1, 3], type=int, default=3)
    negotiate.add_argument("--volts", type=int, default=230)
    return parser


async def _negotiate(args: argparse.Namespace) -> int:
    data = json.load(sys.stdin, object_pairs_hook=_unique)
    if not isinstance(data, dict):
        raise ValueError("Expected one sample object")
    now = utcnow()
    window = timedelta(seconds=30)
    supply = energy.Supply(args.phases, args.volts)

    def message(item: Document) -> energy.Message:
        return energy.Message(item["topic"], item["payload"], now, item["retained"])

    if args.source is energy.Source.HSEM:
        if data["entity_id"] != "sensor.hsem_ev_charger_current_limit":
            raise ValueError("Expected the primary HSEM current-limit sensor")
        ceiling = energy.hsem(data["state"], data["attributes"], supply)
    elif args.source is energy.Source.OPENEMS:
        ceiling = energy.openems(
            message(data),
            channel="edge/edge0/channel/evcs0/SetChargePowerLimit",
            now=now,
            max_age=window,
        )
    else:
        ceiling = energy.evcc(
            message(data["enable"]),
            message(data["maxcurrent"]) if "maxcurrent" in data else None,
            supply,
            prefix="lab/1/set",
            now=now,
            max_age=window,
        )

    sim = Simulator(args.profile)
    manager = energy.ExternalManager(
        ceiling, sim.context, revision=1, expires_at=now + window
    )
    feedback = await energy.negotiate(sim, sim.target, manager, now=now)
    if feedback is None or feedback.observation is None:
        return 1
    result = feedback.decision
    evidence = Evidence.UNKNOWN
    if isinstance(result, DeclinedBudget):
        outcome = Outcome.NOT_SENT
    else:
        outcome = result.outcome
        evidence = observe_limit(
            result, feedback.observation, now=utcnow(), max_age=window
        )
    _emit(
        "feedback",
        sim.profile,
        source=ceiling.source,
        budget_w=ceiling.watts,
        input_reason=ceiling.detail,
        outcome=outcome,
        reason=result.reason,
        evidence=evidence,
        actions=[cmd.action for cmd in sim.sent],
        telemetry=energy.telemetry(ceiling.source, feedback.observation),
    )
    return 0 if outcome is Outcome.ACCEPTED else 1


async def _run(args: argparse.Namespace) -> int:
    if args.op == "negotiate":
        return await _negotiate(args)
    if args.op == "replay":
        sim = Simulator(args.profile)
        older, newer = await replay(sim, reconnect=args.reconnect)
        _emit(
            "replay",
            sim.profile,
            first=older.outcome,
            reason=older.reason,
            second=newer.outcome,
            sent_watts=[c.watts for c in sim.sent],
        )
        return (
            0
            if older.outcome is Outcome.NOT_SENT and newer.outcome is Outcome.ACCEPTED
            else 1
        )
    if args.op == "snapshot":
        sim = Simulator(args.profile)
        _emit(
            "snapshot",
            sim.profile,
            snapshot=_snapshot_v1(await sim.snapshot(sim.target)),
        )
        return 0
    if args.op == "verify":
        document = _read("result")
        result = _result(document["result"])
        sample = (
            _snapshot(document["snapshot"])
            if document["snapshot"] is not None
            else None
        )
        evidence = observe_limit(
            result, sample, now=utcnow(), max_age=timedelta(seconds=30)
        )
        _emit(
            "evidence",
            Profile(document["profile"]),
            outcome=result.outcome,
            reason=result.reason,
            evidence=evidence,
            power_w=sample.power_w if sample else None,
            watts=result.command.watts,
        )
        return 0 if evidence is Evidence.WITHIN_LIMIT else 1
    if args.op in ("validate", "apply"):
        document = _read("command")
        command = _command(document["command"])
        sim = Simulator(
            Profile(document["profile"]),
            reply=Outcome(getattr(args, "reply", "accepted")),
        )
        if args.op == "validate":
            reason = sim.validate(command)
            if reason:
                print(reason, file=sys.stderr)
                return 1
            _emit("command", sim.profile, command=asdict(command))
            return 0
        result = await sim.apply(command)
        _emit(
            "result",
            sim.profile,
            result=asdict(result),
            snapshot=_snapshot_v1(await sim.snapshot(sim.target)),
        )
        return 0 if result.outcome is Outcome.ACCEPTED else 1

    document = _read("snapshot")
    state = _snapshot(document["snapshot"])
    if args.ttl <= 0:
        raise ValueError("TTL must be positive")
    command = Command(
        state.context,
        args.revision,
        Action(args.op),
        state.observed_at + timedelta(seconds=args.ttl),
        getattr(args, "watts", None),
    )
    _emit("command", Profile(document["profile"]), command=asdict(command))
    return 0


def main() -> int:
    try:
        return asyncio.run(_run(_parser().parse_args()))
    except (
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        OverflowError,
        RecursionError,
    ) as exc:
        print(f"evchargectl: invalid input ({exc})", file=sys.stderr)
        return 2
