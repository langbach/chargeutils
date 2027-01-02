"""Enforce independent line and branch floors using coverage.py JSON."""

import argparse
import json
import re
import subprocess
from pathlib import Path

ROOTS = {"library": "src/chargeutils", "component": "custom_components/chargeutils"}
FLOORS = {"library": (95, 90), "component": (95, 85)}
# Entire modules, plus named boundaries in adapters with mixed responsibilities.
CRITICAL = {
    "library": {
        "checks.py": (),
        "directional.py": (),
        "home_assistant.py": (
            "CurrentRange.permits",
            "PowerRange.permits",
            "SessionWatts.__post_init__",
            "OcppAdapter._session_address",
            "amps_to_watts",
            "watt_limit_for_ceiling",
            "Adapter.set_manual",
            "Adapter._live_guard",
            "Adapter._permission",
            "Adapter.yielding",
            "Adapter.apply",
            "Adapter.resolve_power_limit",
            "Adapter.request_switch",
            "Adapter.request_operation",
            "Adapter._start_address",
            "Adapter.dispatch",
            "EntityAdapter._fresh_states",
            "EntityAdapter._active_phases",
            "EntityAdapter._connection_start",
            "EntityAdapter._limit_write",
            "EntityAdapter._plan",
            "EntityAdapter._send",
            "EntityAdapter.apply",
            "EntityAdapter.dispatch",
        ),
    },
    "component": {
        "virtual.py": (),
        "tagged_start.py": (),
        "__init__.py": (
            "valid_guard_entity",
            "mapped_control_devices",
            "Outlet._resolve_guard",
            "Outlet._matches_control",
            "Outlet._same_handover",
            "Outlet.arm",
            "Outlet.set_manual_armed",
            "Outlet._schedule_source_refresh",
            "Outlet._request",
            "Outlet._request.on_send",
            "Outlet._request.on_send.expire",
        ),
    },
}


def added_lines(base, path):
    output = subprocess.check_output(
        [
            "git",
            "diff",
            "--no-ext-diff",
            "--no-color",
            "--unified=0",
            base,
            "HEAD",
            "--",
            path,
        ],
        text=True,
    )
    lines = set()
    for start, count in re.findall(r"^@@ -[0-9,]+ \+(\d+)(?:,(\d+))? @@", output, re.M):
        lines.update(range(int(start), int(start) + int(count or 1)))
    return lines


def counts(data, changed=None):
    """Count only executable lines and branches originating on those lines."""
    totals = []
    for kind in ("lines", "branches"):
        for prefix in ("executed", "missing"):
            items = data[f"{prefix}_{kind}"]
            totals.append(
                sum(
                    1
                    for item in items
                    if changed is None
                    or (item if kind == "lines" else item[0]) in changed
                )
            )
    return totals


def check(label, samples, floors):
    values = [sum(column) for column in zip(*samples, strict=True)]
    failures = []
    for name, hit, miss, minimum in zip(
        ("lines", "branches"), values[::2], values[1::2], floors, strict=True
    ):
        total = hit + miss
        if not total:
            print(f"{label} {name}: n/a")
            continue
        print(f"{label} {name}: {hit}/{total} ({hit / total:.2%}), minimum {minimum}%")
        if hit * 100 < total * minimum:
            failures.append(f"{label} {name}")
    return failures


def evaluate(layer, report, base):
    if not report["meta"]["branch_coverage"]:
        raise ValueError("Branch coverage data required")
    root = Path(ROOTS[layer])
    files = report["files"]
    paths = sorted(
        str(p) for p in root.rglob("*.py") if "lib" not in p.relative_to(root).parts
    )
    if not paths or set(paths) != set(files):
        raise ValueError(
            f"Unexpected or missing coverage paths: {set(paths) ^ set(files)}"
        )
    failures = check(layer, [counts(files[p]) for p in paths], FLOORS[layer])
    if base:
        failures += check(
            f"{layer} new code",
            [counts(files[p], added_lines(base, p)) for p in paths],
            (95, 90),
        )
    for module, names in CRITICAL[layer].items():
        data = files[str(root / module)]
        for name in names or ("",):
            region = data["functions"][name] if name else data
            sample = counts(region)
            if not sample[0]:
                raise ValueError(f"No executed safety code for {module} {name}")
            failures += check(f"{module} {name}", [sample], (100, 100))
    return failures


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("layer", choices=ROOTS)
    parser.add_argument("report", type=Path)
    parser.add_argument("--base")
    args = parser.parse_args()
    failed = evaluate(args.layer, json.loads(args.report.read_text()), args.base)
    if failed:
        raise SystemExit("Coverage below threshold: " + ", ".join(failed))
