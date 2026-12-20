# Read one charging outlet in Home Assistant

Chargeutils creates a read-only device for each outlet you add. Keep the
existing OCPP or Matter integration connected. It remains responsible for
communication. Chargeutils listens to state changes inside Home Assistant.
After install, reload and restart every outlet is read-only. Manual start/stop
and regulation are strictly opt-in per outlet through **Configure** (Options),
where the owner names an independent registered hand-over entity
(`input_boolean`, `binary_sensor` or
`switch`) and must arm the outlet's runtime-only **Manual control** switch
while the hand-over entity is `on`. Losing hand-over disarms the outlet. After
replacing a guard, give it a distinct entity ID and select it in Configure. The result of each request is shown on the
**Last manual request** sensor.

## Marketplace package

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
After publication, add `langbach/chargeutils` as a custom integration repository
in Marketplace and install Chargeutils. Restart HA and continue at step 3 below.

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

Marketplace release 0.1.0 provides monitoring only. Manual controls require
a build from this branch. Home Assistant displays the usual custom integration warning.
A configured power source remains bound even if temporarily missing from Options.
To replace it, select a new source explicitly.
To change the source mapping, remove the Chargeutils entry and add it again.
To uninstall, remove its entries first. Uninstall through Marketplace or, for a manual
installation, delete only the `custom_components/chargeutils` folder. Restart HA. Leave your backend integration in place.

## What to check before using the readings

| Entity | OCPP | Matter EVSE |
| --- | --- | --- |
| Vehicle connected | Charging, suspended or occupied. Preparing is unknown. | Plug state |
| Charging | Charging. Suspended is off. | Charging status |
| Charging enabled | Omitted because a transaction cannot prove permission | Supply state |
| Current limit (optional) | Confirmed session limit in A, with transaction and charger generation | User maximum in A |
| Reported power (optional) | Power.Active.Import in W | Selected power sensor in W |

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

Use separate Python 3.14 environments for the two commands below. Both build
and load the archive with synthetic sources and require no physical charger.

```sh
# HA 2026.10.4 with integration test fixtures
python -m pip install pytest-homeassistant-custom-component==0.13.375
python -m pytest --asyncio-mode=auto integration_tests/component.py

# HA 2026.12.2 with a temporary configuration directory
python -m pip install homeassistant==2026.12.2
python -m integration_tests.restart
```

The first suite exercises both configuration flows, entity changes, removal,
reload and unload. The second runs two HA instances in succession and checks
that an OCPP outlet retains its entity IDs and waits for live source states.
