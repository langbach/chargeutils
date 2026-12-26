# Read one charging outlet in Home Assistant

Marketplace release 0.1.0 creates a read-only device for each outlet.
Keep OCPP or Matter connected. It provides the source entities and handles
communication with the charger. The examples below work without manual controls.

Home Assistant 2026.9.0 or newer is required. CI tests 2026.10.4 and 2026.12.2.

## Install through Marketplace

1. Add [langbach/chargeutils](https://github.com/langbach/chargeutils) as a
   custom repository of type **Integration** in Marketplace.
2. Install [Chargeutils 0.1.0](https://github.com/langbach/chargeutils/releases/tag/0.1.0).
   Restart Home Assistant when your existing controller can safely be interrupted.
3. Under **Settings → Devices & services → Add integration**, choose **Chargeutils**,
   select your backend and choose the connector or plug. For Matter, also choose
   the charging and supply sensors. Check that all sources belong to one outlet.
4. [Compare your outlet readings](#what-to-check-before-using-the-readings)
   before trying the [examples](examples.md).

## Package formats

For a local build from source, run
`python3 scripts/build_component.py`. The two archives install the same files.

| Archive | Extract into |
| --- | --- |
| `dist/chargeutils.zip` | `custom_components/chargeutils/` under the HA configuration directory |
| `dist/chargeutils-ha.zip` | The HA configuration directory |

For maintainers, set a new version in the manifest, run the tests and attach
**chargeutils.zip** to the GitHub release tagged with the same version. The
Actions artifact is a wrapper. Download it and use the inner ZIP. Keep the
manual archive separate. Check HACS and Hassfest, set GitHub topics such as
`home-assistant`, `ocpp`, `matter` and `ev-charging`, then test installation,
update and removal before submitting to the
[Marketplace catalog](https://contributors.home-assistant.io/marketplace/guides/catalog/).

## Manual installation

1. On a computer with Python 3.11 or newer, run the following from the repository root.

   ```sh
   python3 scripts/build_component.py
   ```

2. Extract `dist/chargeutils-ha.zip` into the Home Assistant configuration
   directory, alongside `configuration.yaml`. Check that both
   `custom_components/chargeutils/manifest.json` and
   `custom_components/chargeutils/lib/model.py` exist. The build includes the
   adapter and model from this checkout. Copying the source folder alone skips
   those files. No pip installation in HA is needed.
3. Restart Home Assistant. Under **Settings → Devices & services → Add integration**,
   search for **Chargeutils**. Choose **OCPP** or **Matter EVSE**.
4. Choose the OCPP connector status or Matter plug sensor for one outlet.
   For Matter, also choose the charging and supply sensors. If several endpoints
   share a device, check the endpoint of each selected source yourself.
   Leave optional sources empty when uncertain. Repeat for other outlets.

Home Assistant displays its usual custom integration warning.
To change the source mapping, remove the Chargeutils entry and add it again.
To uninstall, remove its entries first. Uninstall through Marketplace or, for a
manual installation, delete only the `custom_components/chargeutils` folder.
Restart HA. Leave your backend integration in place.

## Manual controls in 0.2.0-beta.1

For an isolated test instance, select the [0.2.0-beta.1 prerelease](https://github.com/langbach/chargeutils/releases/tag/0.2.0-beta.1) and install one of the archives above. It includes experimental
controls and [tagged OCPP starts](home-assistant.md#one-rfid-tag-per-start). Charger behavior has only been simulated. These are absent from Marketplace release 0.1.0.
See the [test plan](physical-test.md) before considering hardware tests.

Each outlet starts read-only after installation, reload and restart. In
**Configure**, select an independent handover entity (`input_boolean`,
`binary_sensor` or `switch`). While it is on, explicitly turn on **Manual
control** for that outlet. Losing permission disarms it. The signal cannot
stop other controllers from writing. A refused request fails the action with a
reason. Check **Last manual request** for the later evidence.

Give a replacement handover entity a distinct ID and select it again in
**Configure**. A configured power source stays bound when it temporarily
disappears from Options. Select a replacement explicitly.

## What to check before using the readings

| Entity | OCPP | Matter EVSE |
| --- | --- | --- |
| Vehicle connected | Charging, suspended or occupied. Preparing and Finishing are unknown unless you say otherwise in **Configure**. | Plug state |
| Charging | Charging. Preparing, Finishing and suspended are off. | Charging status |
| Charging enabled | Omitted because a transaction cannot prove permission | Supply state |
| Current limit (optional) | Confirmed session limit in A, with transaction and charger generation | User maximum in A |
| Reported power (optional) | Power.Active.Import in W | Selected power sensor in W |

OCPP 1.6 chargers can send Preparing after a card is shown, without a cable.
If yours sends it only with a car plugged in, turn on
**Preparing or Finishing means a car is plugged in**. It changes the display
and never what manual control accepts.

Some chargers send no power reading after a stop. A non-zero OCPP reading that
last changed before charging stopped is therefore unknown. A reading that gets
stuck while the charger still reports Charging is not detected.

OCPP source matching uses the connector identifiers from lbbrhzn/ocpp 0.15.
A station limit cannot stand in for a session limit. Matter matching uses
HA's EVSE translation keys. Disabled entities and sources on a different device
are excluded. The integration follows entity renames using registry IDs.
Missing sources are unavailable. Ambiguous values are unknown. Neither means zero.

Compare the new device with the original entities while unplugged, plugged in,
charging and suspended. Check that the values recover after a backend reconnect.
Reported power is for display. It can be an old reading and has no guarantee
of sample age, session identity or phase coverage. Keep the existing controller
and its protections in place. See [adapter semantics](home-assistant.md).

## Reproduce the tests

CI runs the offline tests on Python 3.11 and 3.13. The 3.13 job measures
library line coverage including CLI subprocesses. Coverage below 95% fails
the job. The HA component is exercised separately. The offline JUnit and
coverage reports are retained for seven days.

```sh
python -m pip install -e '.[dev]' 'coverage>=7.10.6,<8'
python -m coverage run -m pytest tests
python -m coverage combine
python -m coverage report
```

Use separate Python 3.14 environments for the two commands below. Both build
and load the archive with synthetic sources and require no physical charger.

```sh
# HA 2026.10.4 with integration test fixtures
python -m pip install . pytest-homeassistant-custom-component==0.13.375 habluetooth==7.1.2
python -m pytest --asyncio-mode=auto integration_tests/component.py integration_tests/examples.py

# HA 2026.12.2 with a temporary configuration directory
python -m pip install . pytest homeassistant==2026.12.2
python -m pytest integration_tests/ha_core.py
python -m integration_tests.restart
```

The first suite exercises both configuration flows, entity changes, removal,
reload, unload, notification timing and the history card configuration. The second runs two HA instances in succession and checks
that an OCPP outlet retains its entity IDs and waits for live source states.
