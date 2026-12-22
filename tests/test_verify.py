from datetime import UTC, datetime, timedelta

import pytest

from chargeutils.model import (
    Action,
    Capabilities,
    Context,
    Snapshot,
    Target,
)
from chargeutils.verify import Request, Verdict, judge

T0 = datetime(2026, 12, 26, 10, 0, tzinfo=UTC)
CTX = Context(Target("garage", "1"), "epoch-a", "42")


def snap(
    seconds: int,
    *,
    ma: int | None = None,
    charging: bool | None = None,
    ctx: Context = CTX,
) -> Snapshot:
    return Snapshot(
        ctx,
        Capabilities(),
        T0 + timedelta(seconds=seconds),
        charging=charging,
        current_limit_ma=ma,
    )


def current_request() -> Request:
    return Request(CTX, T0, T0 + timedelta(seconds=90), milliamps=10000)


def start_request(action: Action = Action.START) -> Request:
    return Request(CTX, T0, T0 + timedelta(seconds=90), action=action)


def test_confirmed_when_the_limit_matches_inside_the_window() -> None:
    samples = [snap(10, ma=12000), snap(60, ma=10000)]
    assert (
        judge(current_request(), samples, now=T0 + timedelta(seconds=70))
        is Verdict.CONFIRMED
    )


def test_a_match_after_the_deadline_does_not_confirm() -> None:
    samples = [snap(10, ma=12000), snap(120, ma=10000)]
    assert (
        judge(current_request(), samples, now=T0 + timedelta(seconds=130))
        is Verdict.NOT_CONFIRMED
    )


def test_readings_at_or_before_the_send_time_cannot_show_an_effect() -> None:
    samples = [snap(0, ma=10000), snap(-30, ma=10000)]
    assert (
        judge(current_request(), samples, now=T0 + timedelta(seconds=30))
        is Verdict.PENDING
    )
    assert (
        judge(current_request(), samples, now=T0 + timedelta(seconds=100))
        is Verdict.UNKNOWN
    )


def test_pending_until_the_deadline_then_not_confirmed() -> None:
    samples = [snap(30, ma=12000)]
    assert (
        judge(current_request(), samples, now=T0 + timedelta(seconds=60))
        is Verdict.PENDING
    )
    assert (
        judge(current_request(), samples, now=T0 + timedelta(seconds=91))
        is Verdict.NOT_CONFIRMED
    )


def test_no_readings_after_the_deadline_is_unknown_not_a_failure() -> None:
    assert (
        judge(current_request(), [], now=T0 + timedelta(seconds=200)) is Verdict.UNKNOWN
    )
    samples = [snap(30, ma=None)]
    assert (
        judge(current_request(), samples, now=T0 + timedelta(seconds=200))
        is Verdict.UNKNOWN
    )


def test_a_new_context_ends_the_judgement_even_if_the_value_matches() -> None:
    other = Context(CTX.target, "epoch-b", "43")
    samples = [snap(40, ma=10000, ctx=other)]
    assert (
        judge(current_request(), samples, now=T0 + timedelta(seconds=50))
        is Verdict.CONTEXT_CHANGED
    )


def test_start_and_stop_follow_the_charging_flag() -> None:
    start = start_request()
    stop = start_request(Action.STOP)
    on, off = [snap(20, charging=True)], [snap(20, charging=False)]
    now = T0 + timedelta(seconds=30)
    assert judge(start, on, now=now) is Verdict.CONFIRMED
    assert judge(start, off, now=now) is Verdict.PENDING
    assert judge(stop, off, now=now) is Verdict.CONFIRMED
    assert judge(stop, on, now=now) is Verdict.PENDING
    late = T0 + timedelta(seconds=100)
    assert judge(start, off, now=late) is Verdict.NOT_CONFIRMED
    assert judge(stop, on, now=late) is Verdict.NOT_CONFIRMED


@pytest.mark.parametrize(
    "kwargs",
    [
        {},
        {"action": Action.START, "milliamps": 6000},
        {"action": Action.LIMIT},
        {"milliamps": 0},
    ],
)
def test_a_request_names_exactly_one_thing(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        Request(CTX, T0, T0 + timedelta(seconds=90), **kwargs)  # type: ignore[arg-type]


def test_deadline_must_follow_send_time_and_times_must_be_aware() -> None:
    with pytest.raises(ValueError):
        Request(CTX, T0, T0, milliamps=6000)
    with pytest.raises(ValueError):
        Request(CTX, T0.replace(tzinfo=None), T0 + timedelta(seconds=9), milliamps=6000)
