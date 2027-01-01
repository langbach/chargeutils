"""Inject one reviewed control fault at a time into a disposable library copy."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from xml.etree import ElementTree

ROOT = Path(__file__).resolve().parents[1]
ENTITY_SUITE = ["entity_adapter", "entity_control"]
SUITES = {
    "simulator": ["directional_simulator"],
    "checks": ["contract"],
    "directional": ["directional", "directional_simulator"],
    "home_assistant": [
        "activity",
        "idle_display",
        "dispatch_safety",
        "manual_guard",
        "watt_path",
        "session_watts",
        *ENTITY_SUITE,
    ],
    "verify": ENTITY_SUITE,
}
# Exact anchors deliberately fail on drift. Review the fault when moving a guard.
FAULTS = {
    "simulator": [
        ("shared outlet identity", "epoch = self._epoch", 'epoch = "shared"'),
        (
            "skip queued recheck",
            "reason = self._check(request, state)",
            "reason = None",
        ),
        ("retain permission after send", "self._permission = None", "pass"),
    ],
    "checks": [
        ("unguarded proposal", "if not state.capabilities.guarded_send:", "if False:"),
        ("stale epoch", "if command.context != current.context:", "if False:"),
        ("stale revision", "if command.revision != latest_revision:", "if False:"),
        ("expired command", "now >= command.expires_at", "now > command.expires_at"),
        ("excess watts", "watts > caps.max_power_w", "False"),
        ("below minimum", "watts < caps.min_power_w", "False"),
        ("station start", "and current.context.target.outlet is None", "and False"),
    ],
    "directional": [
        (
            "ignore permission",
            "if current.start_allowed is not self.direction:",
            "if False:",
        ),
        ("unbounded start", "if caps.bounded_start is not True:", "if False:"),
        ("disconnected start", "if state.connected is not True:", "if False:"),
        ("stale measurement", "< max_age", "<= max_age"),
        ("expired request", "if now >= min(", "if now > min("),
        ("superseded request", "if self.revision != current.revision:", "if False:"),
        ("wrong session", "if self.context != state.context:", "if False:"),
        (
            "ignore charge-only",
            "if not importing and current.capabilities.effective is PowerProfile.G2V:",
            "if False:",
        ),
        ("allow home export", "min(ceiling, self.home_demand_w or 0)", "ceiling"),
        (
            "ignore envelope",
            "watts > current.envelope.ceiling(self.direction)",
            "False",
        ),
        (
            "reverse power sign",
            "(state.power_w > 0) != importing",
            "(state.power_w > 0) == importing",
        ),
        (
            "disable protective stop",
            "if self.requested_action is Action.STOP:\n            if activity",
            "if False:\n            if activity",
        ),
    ],
    "home_assistant": [
        ("transaction conflict", "conflict or len(connections)", "len(connections)"),
        ("prior transaction", "if _mismatched(reading.state, identity):", "if False:"),
        ("old generation", "generation < self._highest_generation", "False"),
        ("carry over replug", "or stamp < since\n", "or False\n"),
        ("direction conflict", "True in imports and True in exports", "False"),
        ("contradict flag", "or len(imports) > 1", "or False"),
        (
            "ignore disconnect flow",
            "or True in exports or transferring",
            "or transferring",
        ),
        ("ignore flow state", "True in exports or transferring", "True in exports"),
        ("any unit", 'if unit not in ("W", "kW"):', "if False:"),
        (
            "assume connected",
            'if active or state == "occupied"',
            'if active or state in ("occupied", "preparing")',
        ),
        ("reverse signed flow", "exports.add(watts < 0)", "exports.add(watts > 0)"),
        ("negative import", "(watts < 0 and not signed)", "False"),
        ("round away flow", "channel.add(watts > 0)", "channel.add(int(watts) > 0)"),
        ("accept net meter", 'role == "power" and not self._power_kind', "False"),
        (
            "one zero",
            'zero_channels == {"power", "export_power"}',
            "bool(zero_channels)",
        ),
        ("split sample times", "len(samples) > 1", "False"),
        ("off means idle", "idle = not connected or", "idle = False in imports or"),
        (
            "unlisted state",
            "and plug.state not in self._disconnected_states",
            "and False",
        ),
        ("native boundary", "if expiry <= now:", "if expiry < now:"),
        ("mapped boundary", "seconds=age, microseconds=1", "seconds=age"),
        ("conflicting times", "stamp is not None and candidate != stamp", "False"),
        (
            "undated meter",
            "state, watts, stamp = meter.state, meter.watts, meter.stamp",
            "state, watts, stamp = meter.state, meter.watts, meter.stamp or now",
        ),
        (
            "trust OCPP label",
            "charging=False if charging is False else None",
            "charging=charging",
        ),
        ("invert discharge", "discharging=True)", "discharging=False)"),
        ("drop idle state", "replace(source, idle=True)", "source"),
        (
            "both flags off",
            "idle = not connected",
            "idle = (False in exports and False in imports) or not connected",
        ),
        ("signed zero", "idle |= watts == 0", "idle |= False"),
        ("trust old flag", "now - stamp >= _NATIVE_AGE", "now - stamp > _NATIVE_AGE"),
        (
            "lose sample deadline",
            "_mapped_expiry(min(report, stamp), age, now)",
            "_mapped_expiry(report, age, now)",
        ),
        ("bypass arming", "if not self._manual or since is None:", "if since is None:"),
        (
            "ignore final handover",
            "if permission != self._permission(trace):\n"
            '                return refuse(Reason.UNGUARDED, "gate")\n'
            "            if starting:",
            "if False:\n"
            '                return refuse(Reason.UNGUARDED, "gate")\n'
            "            if starting:",
        ),
        (
            "stale watts",
            "watts = self._resolve(ceiling_w, reading, trace)\n"
            "                if watts is None:",
            "watts = self._resolve(ceiling_w, reading, trace)\n"
            "                if False:",
        ),
        ("ignore watt bounds", "limits and limits.permits(ceiling_w)", "limits"),
        ("wrong outlet", "or binding.matches(cpid, port) is not True", "or False"),
        (
            "replaced control",
            "if destination is None or self._get(self._switch) is not control:",
            "if destination is None:",
        ),
        (
            "stale current",
            "if not limits or ma is None or not limits.permits(ma):",
            "if False:",
        ),
        (
            "stale switch",
            "or action not in reading.snapshot.capabilities.actions:",
            "or False:",
        ),
        (
            "duplicate start",
            "if starting and self._start_sequence != sequence:",
            "if False:",
        ),
        ("expired source", "(now - stamp).total_seconds() <= age", "True"),
        (
            "stale context",
            "context != snapshot.context or snapshot.connected",
            "snapshot.connected",
        ),
        ("unarmed send", "permission is None or services is None", "services is None"),
        ("queued change", "if plan != initial:", "if False:"),
        ("excess watts", "watts * 1000 > high * factor", "False"),
        ("zero step", "return result if result > 0 else None", "return result"),
        ("stale phase count", "base.epoch, active_phases=active", "base.epoch"),
        (
            "lost refusal",
            "if reason is not None and on_refusal is not None:",
            "if False:",
        ),
        ("false acceptance", "verdict is Verdict.CONFIRMED", "True"),
    ],
    "verify": [
        ("same timestamp", "self._limit_time < stamp", "self._limit_time <= stamp"),
    ],
}


def run_suite(directory, module):
    xml = directory / "result.xml"
    xml.unlink(missing_ok=True)
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "pytest",
            "-q",
            "-x",
            "--tb=short",
            f"--junitxml={xml}",
            *[f"tests/test_{name}.py" for name in SUITES[module]],
        ],
        cwd=ROOT,
        timeout=60,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(directory)},
    )
    if result.returncode not in (0, 1) or not xml.exists():
        raise RuntimeError(result.stdout + result.stderr)
    suite = ElementTree.parse(xml)
    failures = suite.findall(".//failure")
    if (
        suite.find(".//error") is not None
        or suite.find(".//skipped") is not None
        or not suite.findall(".//testcase")
        or bool(failures) != bool(result.returncode)
    ):
        raise RuntimeError(result.stdout + result.stderr)
    if (
        failures
        and "AssertionError" not in (failures[0].text or "")
        and "assert " not in failures[0].get("message", "")
    ):
        raise RuntimeError(result.stdout + result.stderr)
    return bool(failures)


def main():
    survivors = []
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        package = directory / "chargeutils"
        shutil.copytree(
            ROOT / "src/chargeutils",
            package,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
        for module, faults in FAULTS.items():
            path = package / f"{module}.py"
            source = path.read_text()
            if run_suite(directory, module):
                raise RuntimeError(f"Baseline failed: {module}")
            for name, old, new in faults:
                if source.count(old) != 1:
                    raise RuntimeError(f"Mutation anchor changed: {module} {name}")
                path.write_text(source.replace(old, new))
                killed = run_suite(directory, module)
                print(module, name, "killed" if killed else "SURVIVED", flush=True)
                if not killed:
                    survivors.append(name)
            path.write_text(source)
    if survivors:
        raise SystemExit(f"Surviving safety mutations: {survivors}")


if __name__ == "__main__":
    main()
