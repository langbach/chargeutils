import json
import subprocess
import sys
from pathlib import Path

import pytest

from chargeutils.cli import _snapshot


def cli(*args: str, data: str = "", status: int = 0) -> str:
    process = subprocess.run(
        [str(Path(sys.executable).with_name("evchargectl")), *args],
        input=data,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert process.returncode == status, process.stderr
    assert "Traceback" not in process.stderr
    if status == 0:
        assert not process.stderr
    if process.stdout:
        assert json.loads(process.stdout)["schema"] == "chargeutils.sim.v1"
    return process.stdout


@pytest.mark.parametrize("profile", ["matter", "ocpp"])
def test_pipeline(profile: str) -> None:
    initial = cli("snapshot", "--profile", profile)
    assert "limits" not in json.loads(initial)["snapshot"]
    assert "current_limit_kind" not in json.loads(initial)["snapshot"]
    plan = cli("limit", "6900", data=initial)
    assert json.loads(plan) == json.loads(cli("validate", data=plan))
    result = cli("apply", data=plan)
    assert "limits" not in json.loads(result)["snapshot"]
    assert "current_limit_kind" not in json.loads(result)["snapshot"]
    for document in (initial, result):
        payload = json.loads(document)["snapshot"]
        assert "charging_activity" not in payload
        assert "reportable_activity" not in payload["capabilities"]
        assert _snapshot(payload).charging_activity is None
        with pytest.raises(ValueError):
            _snapshot(dict(payload, charging_activity=None))
        payload["capabilities"]["reportable_activity"] = []
        with pytest.raises(ValueError):
            _snapshot(payload)
    report = json.loads(cli("verify", data=result))
    assert report["evidence"] == "within_limit"
    assert report["power_w"] == 6900
    assert report["profile"] == profile


def test_stale_context_and_deadline() -> None:
    plan = json.loads(cli("limit", "6900", data=cli("snapshot")))
    plan["command"]["expires_at"] = "2000-01-01T00:00:00Z"
    assert (
        json.loads(cli("apply", data=json.dumps(plan), status=1))["result"]["reason"]
        == "expired"
    )
    plan["command"]["context"]["epoch"] = "other"
    assert (
        json.loads(cli("apply", data=json.dumps(plan), status=1))["result"]["reason"]
        == "stale_context"
    )


@pytest.mark.parametrize("reply", ["unknown", "rejected"])
def test_reply(reply: str) -> None:
    plan = cli("limit", "6900", data=cli("snapshot"))
    result = cli("apply", "--reply", reply, data=plan, status=1)
    output = json.loads(cli("verify", data=result, status=1))
    assert output["evidence"] == "unknown"
    assert output["outcome"] == reply


@pytest.mark.parametrize("payload", ["[]", "{}", "not-json", '{"kind":0,"kind":1}'])
def test_bad_input(payload: str) -> None:
    assert not cli("apply", data=payload, status=2)


def test_validate_rejects_nonrepresentable_limit() -> None:
    proposal = cli("limit", "6999", data=cli("snapshot", "--profile", "matter"))
    assert not cli("validate", data=proposal, status=1)
    assert (
        json.loads(cli("apply", data=proposal, status=1))["result"]["reason"]
        == "out_of_range"
    )


def test_replay() -> None:
    assert json.loads(cli("replay", "--reconnect"))["reason"] == "stale_context"
    assert json.loads(cli("replay"))["sent_watts"] == [6900]


@pytest.mark.parametrize(
    ("kind", "session_id", "status"),
    [
        ("user_maximum", None, 0),
        ("accepted_session_limit", "tx-42", 0),
        ("accepted_session_limit", None, 2),
        ("unknown_kind", "tx-42", 2),
    ],
)
def test_current_limit_kind_input(
    kind: str, session_id: str | None, status: int
) -> None:
    document = json.loads(cli("snapshot"))
    snapshot = document["snapshot"]
    snapshot["context"]["session_id"] = session_id
    snapshot["current_limit_ma"] = 16000
    snapshot["current_limit_kind"] = kind
    output = cli("limit", "6900", data=json.dumps(document), status=status)
    if status == 0:
        assert json.loads(output)["command"]["context"]["session_id"] == session_id
    else:
        assert not output
