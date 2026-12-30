from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from chargeutils.checks import Evidence, blocked_by, observe_limit, propose_limit
from chargeutils.model import (
    Action,
    Budget,
    Capabilities,
    Command,
    Context,
    CurrentLimitKind,
    DeclinedBudget,
    LimitLifetime,
    LimitMeaning,
    LimitUnit,
    Outcome,
    Reason,
    ReportedLimit,
    Result,
    Snapshot,
    Target,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
SECOND = timedelta(seconds=1)
CTX = Context(Target("garage", "1"), "epoch-a", "tx-42")
CAPS = Capabilities(frozenset(Action), True, 4140, 11040)
STATE = Snapshot(
    CTX, CAPS, NOW, connected=True, enabled=True, charging=False, power_w=0
)
LIMIT = Command(CTX, 2, Action.LIMIT, NOW + 60 * SECOND, 6900)
ACCEPTED = Result(LIMIT, Outcome.ACCEPTED, NOW)


def check(command: Command = LIMIT, state: Snapshot = STATE) -> Reason | None:
    return blocked_by(command, state, latest_revision=2, now=NOW)


def test_same_session_new_budget_supersedes_limit_and_clear() -> None:
    assert check() is None
    assert check(replace(LIMIT, revision=1, watts=11040)) is Reason.SUPERSEDED
    assert check(Command(CTX, 1, Action.CLEAR, LIMIT.expires_at)) is Reason.SUPERSEDED


@pytest.mark.parametrize(
    "changed",
    [
        replace(CTX, session_id="tx-43"),
        replace(CTX, epoch="epoch-b"),
        replace(CTX, target=Target("garage", "2")),
        replace(CTX, target=Target("other", "1")),
        Context(Target("garage", None), "epoch-a"),
    ],
)
def test_new_context_blocks_send(changed: Context) -> None:
    assert check(state=replace(STATE, context=changed)) is Reason.STALE_CONTEXT


def test_station_has_its_own_budget_but_no_start() -> None:
    context = Context(Target("garage", None), "epoch-b")
    state = Snapshot(context, CAPS, NOW)
    assert check(replace(LIMIT, context=context), state) is None
    assert (
        check(Command(context, 2, Action.START, LIMIT.expires_at), state)
        is Reason.UNSUPPORTED
    )


def test_readable_limit_does_not_grant_control() -> None:
    state = replace(STATE, capabilities=Capabilities(), current_limit_ma=16000)
    assert check(state=state) is Reason.UNSUPPORTED
    assert (
        check(state=replace(STATE, capabilities=replace(CAPS, guarded_send=False)))
        is Reason.UNGUARDED
    )


def test_budget_is_not_a_command() -> None:
    assert Budget(CTX, 2, 0, LIMIT.expires_at).watts == 0
    assert check(replace(LIMIT, watts=3000)) is Reason.OUT_OF_RANGE
    assert check(replace(LIMIT, watts=11041)) is Reason.OUT_OF_RANGE
    assert check(replace(LIMIT, expires_at=NOW)) is Reason.EXPIRED
    with pytest.raises(ValueError):
        replace(LIMIT, watts=0)


def test_invalid_contracts() -> None:
    with pytest.raises(ValueError):
        replace(LIMIT, expires_at=NOW.replace(tzinfo=None))
    with pytest.raises(ValueError):
        replace(LIMIT, action=Action.CLEAR)
    with pytest.raises(ValueError):
        Result(LIMIT, Outcome.NOT_SENT, NOW)
    with pytest.raises(ValueError):
        Result(LIMIT, Outcome.UNKNOWN)
    with pytest.raises(ValueError):
        Context(Target("garage", None), "epoch", "session")


@pytest.mark.parametrize(
    ("reading", "expected"),
    [
        (None, Evidence.UNKNOWN),
        (STATE, Evidence.UNKNOWN),
        (replace(STATE, observed_at=NOW + SECOND, power_w=None), Evidence.UNKNOWN),
        (replace(STATE, observed_at=NOW + SECOND), Evidence.UNKNOWN),
        (replace(STATE, observed_at=NOW + 12 * SECOND), Evidence.UNKNOWN),
        (
            replace(
                STATE, observed_at=NOW + 9 * SECOND, context=replace(CTX, epoch="other")
            ),
            Evidence.UNKNOWN,
        ),
        (
            replace(STATE, observed_at=NOW + 9 * SECOND, power_w=6900),
            Evidence.WITHIN_LIMIT,
        ),
        (
            replace(STATE, observed_at=NOW + 9 * SECOND, power_w=6901),
            Evidence.ABOVE_LIMIT,
        ),
    ],
)
def test_evidence(reading: Snapshot | None, expected: Evidence) -> None:
    assert (
        observe_limit(ACCEPTED, reading, now=NOW + 10 * SECOND, max_age=5 * SECOND)
        is expected
    )


def test_timeout_is_not_safe_to_retry() -> None:
    timeout = Result(LIMIT, Outcome.UNKNOWN, NOW)
    fresh = replace(STATE, observed_at=NOW + SECOND)
    assert (
        observe_limit(timeout, fresh, now=NOW + SECOND, max_age=SECOND)
        is Evidence.UNKNOWN
    )


def test_feedback_before_any_command() -> None:
    low = Budget(CTX, 2, 3000, LIMIT.expires_at)
    assert propose_limit(low, STATE, now=NOW) == DeclinedBudget(
        low, Reason.OUT_OF_RANGE
    )
    assert propose_limit(replace(low, watts=6900), STATE, now=NOW) == LIMIT


def test_expired_budget_and_new_session() -> None:
    budget = Budget(CTX, 2, 6900, LIMIT.expires_at)
    assert propose_limit(budget, STATE, now=LIMIT.expires_at) == DeclinedBudget(
        budget, Reason.EXPIRED
    )
    new = replace(STATE, context=replace(CTX, epoch="changed"))
    assert propose_limit(budget, new, now=NOW) == DeclinedBudget(
        budget, Reason.STALE_CONTEXT
    )


def test_current_limit_kind_requires_evidence() -> None:
    legacy = replace(STATE, current_limit_ma=16000)
    assert legacy.current_limit_kind is None
    with pytest.raises(ValueError, match="needs a value"):
        replace(STATE, current_limit_kind=CurrentLimitKind.USER_MAXIMUM)
    with pytest.raises(ValueError, match="needs a session"):
        replace(
            legacy,
            context=replace(CTX, session_id=None),
            current_limit_kind=CurrentLimitKind.ACCEPTED_SESSION_LIMIT,
        )


@pytest.mark.parametrize("value", [True, 1.5, float("nan"), -1])
def test_invalid_current(value: int) -> None:
    with pytest.raises(ValueError):
        replace(
            STATE,
            current_limit_ma=value,
            current_limit_kind=CurrentLimitKind.USER_MAXIMUM,
        )


def test_timed_station_and_session_limits_are_independent() -> None:
    station = ReportedLimit(
        target=Target("garage", None),
        value=11040,
        unit=LimitUnit.WATT,
        meaning=LimitMeaning.REPORTED_MAXIMUM,
        source="site",
        lifetime=LimitLifetime.TIMED,
        observed_at=NOW,
        expires_at=NOW + SECOND,
    )
    session = ReportedLimit(
        target=CTX.target,
        value=16000,
        unit=LimitUnit.MILLIAMPERE,
        meaning=LimitMeaning.ACCEPTED_SETTING,
        source="profile",
        lifetime=LimitLifetime.SESSION,
        session=CTX,
    )
    snapshot = replace(STATE, limits=(station, session))
    assert snapshot.current_limit_ma is None
    assert snapshot.limits == (station, session)
    assert snapshot.capabilities == STATE.capabilities
    with pytest.raises(ValueError, match="different session"):
        replace(snapshot, context=replace(CTX, epoch="reconnected"))
    with pytest.raises(ValueError, match="different target"):
        replace(snapshot, limits=(replace(station, target=Target("garage", "2")),))
    with pytest.raises(ValueError, match="Duplicate"):
        replace(snapshot, limits=(station, replace(station, value=0)))
    with pytest.raises(ValueError, match="matching transaction"):
        replace(session, session=None)
    with pytest.raises(ValueError, match="matching transaction"):
        replace(session, session=replace(CTX, target=Target("garage", "2")))
    with pytest.raises(ValueError, match="Only a session"):
        replace(session, lifetime=LimitLifetime.UNKNOWN)
    with pytest.raises(ValueError, match="expiry"):
        replace(station, expires_at=None)
    with pytest.raises(ValueError, match="expired"):
        replace(station, expires_at=NOW)
    with pytest.raises(ValueError, match="may expire"):
        replace(station, lifetime=LimitLifetime.UNTIL_CHANGED)
    with pytest.raises(ValueError, match="UTC offset"):
        replace(station, observed_at=NOW.replace(tzinfo=None))
    with pytest.raises(ValueError, match="source"):
        replace(station, source=" ")


@pytest.mark.parametrize("invalid", [[], ("limit",)])
def test_bad_limit_collection(invalid: tuple[ReportedLimit, ...]) -> None:
    with pytest.raises(ValueError):
        replace(STATE, limits=invalid)


@pytest.mark.parametrize("unit", ["A", "kW", None])
def test_bad_limit_unit(unit: LimitUnit) -> None:
    with pytest.raises(ValueError, match="unit"):
        ReportedLimit(
            target=CTX.target,
            value=16000,
            unit=unit,
            meaning=LimitMeaning.USER_MAXIMUM,
            source="site",
        )


@pytest.mark.parametrize("invalid", [False, 1.5, -1, float("nan")])
def test_bad_limit_value(invalid: int) -> None:
    with pytest.raises(ValueError, match="non-negative"):
        ReportedLimit(
            target=CTX.target,
            value=invalid,
            unit=LimitUnit.WATT,
            meaning=LimitMeaning.USER_MAXIMUM,
            source="site",
        )


def test_budget_needs_a_guarded_limit_and_positive_evidence_window() -> None:
    budget = Budget(CTX, 2, 6900, LIMIT.expires_at)
    for caps, reason in (
        (Capabilities(), Reason.UNSUPPORTED),
        (replace(CAPS, guarded_send=False), Reason.UNGUARDED),
    ):
        result = propose_limit(budget, replace(STATE, capabilities=caps), now=NOW)
        assert result == DeclinedBudget(budget, reason)
    with pytest.raises(ValueError, match="positive freshness"):
        observe_limit(ACCEPTED, STATE, now=NOW, max_age=timedelta(0))
