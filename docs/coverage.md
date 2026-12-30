# Coverage and control safety

GitHub Actions checks executable statements and branch outcomes separately.
Both floors must pass using the exact counts before rounding.

| Scope | Lines | Branches |
| --- | ---: | ---: |
| Python library | 95% | 90% |
| Home Assistant component | 95% | 85% |
| Changed production code in each layer on pull requests | 95% | 90% |
| Listed control boundaries | 100% | 100% |

The [coverage check](../scripts/check_coverage.py) lists the protected
modules and functions. These cover contract validation, directional
control, range checks, adapter permissions and dispatch, manual handover,
tagged starts and the virtual outlet. Add new safety boundaries to that list when
introducing them. A missing file, missing protected function or report
without branch data fails the check.

For a pull request, CI compares the checked-out merge result with the
base commit. Added or replaced executable lines and branches originating
on those lines count. A change with no executable lines or branch origins
has no corresponding patch threshold. Tests, documentation and tooling
are outside both production roots.

The component job combines measurements from the two installed archive
layouts. The bundled library is counted separately by the offline job.
The jobs upload JSON reports for seven days. The report generation step
uses a zero combined threshold because the next step enforces the two
independent minimums.

## Reproduce the checks

From the repository root in a clean development environment, use the
same Python versions and commands as [CI](../.github/workflows/tests.yml).
For a local library check against your branch point with main:

```sh
python -m pip install -e '.[dev]' -r requirements-coverage.txt
python -m pytest scripts/test_coverage_gate.py
python -m coverage run --branch -m pytest tests
python -m coverage combine
python -m coverage json --fail-under=0 -o dist/library.json
python scripts/check_coverage.py library dist/library.json --base "$(git merge-base origin/main HEAD)"
python scripts/test_safety_mutations.py
```

## Targeted mutation testing

The [mutation suite](../scripts/test_safety_mutations.py) introduces one
specific fault at a time in a temporary copy. Examples include skipping
permission revalidation, accepting a stale session, reversing the expected
power sign and allowing V2H export. A clean baseline must pass first.
Each mutation must trigger an assertion failure. Survivors, ambiguous
or missing source anchors, collection errors, skips and timeouts fail CI.
Review the mutation and its regression test together when changing a guard.
This checks a curated fault model. It does not enumerate every possible
change or exercise physical hardware.
