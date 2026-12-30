# Dependency updates

Dependabot checks Python requirements and GitHub Actions weekly. Keep the
three requirements files separate. Component fixtures and the standalone
Core tests can require different Home Assistant versions. Review updates
and merge manually after CI passes. No job deploys to a home installation.

The component fixture package selects its own Core version. After installing
it, run [the Bluetooth installer](../scripts/install_component_bluetooth.py)
in that environment. It reads the exact `habluetooth` version from the
installed Core package's `package_constraints.txt`. A missing or ambiguous
pin fails the job. Review the fixture update and the resulting Bluetooth
version together. An independent Bluetooth upgrade can break fixture
setup even when pip reports no conflicts.

Upstream compatibility runs on pull requests and from the Actions tab.
On Mondays it tests the latest stable Core and the newest Core available
to Python 3.14 including prereleases. These may coincide between betas.
Both run the HA adapter tests and restart exercise. Daily, a separate job
checks the latest stable lbbrhzn/ocpp tag against the pinned Core. Its
summary identifies the release and the log records the checked-out commit.

The OCPP check constructs upstream switch and session limit entities,
feeds their attributes into a local HA state machine and checks Chargeutils
for a single outlet and connector 2 of a dual outlet. A conflicting
transaction must revoke current adjustment. Only the central system is
simulated. This does not verify wire traffic, firmware or physical charging.

If a scheduled check fails, compare its resolved versions with the last
successful run, reproduce the failing job, and review the upstream change
before updating the baseline.
