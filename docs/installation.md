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
   select your backend and choose the OCPP connector status or Matter plug
   sensor. In 0.1.0 and 0.2.0-beta.1, select the sources for that outlet
   when prompted. Matter requires charging and supply sensors.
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
   search for **Chargeutils**. Choose **OCPP**, **Matter EVSE** or
   [map existing HA entities](#map-existing-ha-entities).
4. For OCPP or Matter, choose one outlet by device name. If names
   match, use the entity ID to tell them apart. A single outlet is preselected.
   Chargeutils fills in unique matches for the OCPP connector or for a Matter
   device with one registered plug. If several measurements fit a role, check
   the suggested values and choose the remaining sources.
5. If several Matter plugs share a device, even if a plug sensor is disabled,
   Chargeutils asks you to choose all measurements without suggestions. Check
   each endpoint. Enable missing charging and supply sensors before setup.
   Leave optional fields empty if unsure. Repeat for other outlets.

Home Assistant displays its usual custom integration warning.
To change the source mapping, remove the Chargeutils entry and add it again.
To uninstall, remove its entries first. Uninstall through Marketplace or, for a
manual installation, delete only the `custom_components/chargeutils` folder.
Restart HA. Leave your backend integration in place.

## Map existing HA entities

This option is in the source build. Keep your charger integration running.
Choose **Existing HA entities** and select registered, enabled
sources for one outlet. You can use sensors from different devices, so check
the outlet and meter yourself. Only the connection source is required.

1. For **Vehicle connected or status**, choose a binary sensor or a status
   sensor. Leave the state list empty for a binary sensor. For a status
   sensor, enter every raw state that means connected, including charging
   states. Use exact spelling and case from HA's States view.
2. For **Charging or status**, use a separate binary sensor or enter the
   charging states for a status sensor. To reuse the first status sensor,
   leave this selector empty and fill in **Charging states**. For example,
   a sensor might use `Paused, Charging, Export` for connected. Enter
   `Charging` for charging, `Export` for discharging and `Paused` for idle
   only if it excludes both flows. Keep these lists disjoint. List known
   unplugged states separately. Other states leave activity unknown.
3. For **Charging enabled**, choose a switch or binary sensor that reports
   permission. Check what `on` means. Select **On means paused** only if
   `on` blocks charging. Leave this role empty for command-only chargers.
4. Choose one limit sensor or number and select **This outlet** or
   **Whole site**. A site limit has its own labelled sensors. If the
   source omits its unit, specify A or W. Unsupported units stay unknown.
   An amp limit remains visible in A. To also see it in kW, enter the
   voltage per phase and select an active phase sensor. You can enter a
   fixed count if the charger always uses that many phases.
5. Select separate power (W or kW) and energy (Wh or kWh) sensors if
   available. The new outlet shows power in kW and energy in kWh. Check
   whether the source measures one session or a running total.
   Leave power direction blank for display only. For activity, confirm
   `import` into the EV or `signed` (both directions, positive into the EV,
   zero only at rest). An export channel measures power from the EV.
   Each meter needs a source timestamp for activity.

Compare the readings while unplugged, plugged in, paused and charging.
Each role accepts a maximum age in seconds (default 900).
Choose a value that fits how often that entity reports. Missing or older
reports show as unknown. Chargeutils follows registry renames. To replace
a source or add a control role later, remove and add the mapping again.

### Optional controls for existing entities

Leave control roles empty for a read-only outlet. Select only controls you
have checked against the original integration. Mapping a control leaves
it off until you opt in and arm it.

1. Choose **Enable switch** to allow or pause charging. You may reuse the
   permission switch. **On means paused** applies to both roles. Check
   the actual direction even when a switch is named `paused`.
2. Choose **Writable outlet limit** and confirm **This outlet**. Use a
   number with a unit of A or W and a minimum, maximum and step. Keep a
   shared installation limit in the read role with **Whole site**.
   The setup form refuses site control. **Restore maximum outlet limit**
   raises the number to its highest valid step.
3. For **Phase control**, enter the two exact values for one and three
   phases. The defaults are 1 and 3. A select might use `1` and `2`, and
   a switch that forces one phase might use `on` and `off`. Confirm that
   the switch really selects three phases when off. Map the active count
   separately if the mode does not report the actual count. Leave the
   fixed count empty when phases can change.
4. In **Configure**, allow control and choose an independent registered
   toggle, switch or binary sensor. Save. Turn on that permission entity,
   then **Manual control** on the outlet. Arm again after a reload, restart
   or loss of permission. Disarming blocks further requests and leaves
   the existing charger settings in place.

With the vehicle connected, use the outlet buttons or enter a limit in A
or kW. An amp number needs a known phase count and voltage for kW requests.
Chargeutils rounds down to the supported step and refuses values outside
the range. Check **Last request**. A pending request needs a new report
from the control itself. Check the original integration before retrying.

The offline tests use simulated entities shaped after V2C, Wallbox, NRGkick,
go-e and Zaptec. They do not establish compatibility with physical chargers.

## Manual controls in 0.2.0-beta.1

For an isolated test instance, select the [0.2.0-beta.1 prerelease](https://github.com/langbach/chargeutils/releases/tag/0.2.0-beta.1) and install one of the archives above. It includes experimental
controls and [tagged OCPP starts](home-assistant.md#one-rfid-tag-per-start). Charger behavior has only been simulated. These are absent from Marketplace release 0.1.0.
See the [test plan](physical-test.md) before considering hardware tests.

Each outlet starts read-only after installation, reload and restart. In
**Configure**, enable control and select an independent permission switch
(`input_boolean`, `binary_sensor` or `switch`, called **Hand-over entity** in
the beta). Save the settings. While that switch is on, turn on **Manual
control** for the outlet. Losing permission disarms control and blocks new
requests. It does not stop charging or prevent other controllers from writing.
A refused request fails the action with a reason. Check **Last manual request**
(**Last request** in this checkout) for the outcome, including refusals.

Give a replacement permission switch a distinct ID and select it again in
**Configure**. A configured power source stays bound when it temporarily
disappears from Options. Select a replacement explicitly.

## Follow a request in a source build

Open **Last request** on the outlet and expand its attributes. Copy
**Trace ID**. **Last step** shows how far the request got. The sensor can
show a new reading while the observation window is still open. Another
reading can change that verdict before the window closes.

In **Settings → Devices & services → Chargeutils**, open the menu for the
outlet and download diagnostics. Search the `requests` list for that ID.
It contains the last 50 finished requests, including refusals. Reloading
the entry or restarting HA clears this in-memory list.

Read `steps` in order. For example, a 7 kW request at 230 V on three phases
can become 10 A after rounding down to a 1 A step. Look for the number
and value in `call.data`, then check `answer`. If there was no call, read
`reason` and `detail` first. A completed HA service alone leaves the
charger's answer unknown. Check `confirmation` for the fresh reading
and its time. A confirmed setting and a meter above the limit can coexist.

The activity log (Logbook) shows a summary. For the full event, listen
for `chargeutils_request` in **Developer tools → Events** or use that event
type in an automation. Its data has the same fields as a diagnostics
record. A refusal finishes immediately. A sent request can take the
whole observation window and a late HA reply to finish.

For one summary per request, set the `chargeutils` logger to `info`.
For a line per step as well, use `debug` in your existing logger settings.

```yaml
logger:
  logs:
    chargeutils: debug
```

[The contract](contract.md#request-traces) explains the fields. CU masks
ID tags in its own traces. HA service histories and the original integration
can have their own logs. Review those separately before sharing them.

## What to check before using the readings

The table uses names from this checkout. In 0.1.0 and 0.2.0-beta.1, the
power sensor is called **Reported power** and the Preparing/Finishing option
is unavailable.

| Entity | OCPP | Matter EVSE |
| --- | --- | --- |
| Vehicle connected | Charging, suspended or occupied. Preparing and Finishing are unknown unless you say otherwise in **Configure**. | Plug state |
| Charging | Charging. Preparing, Finishing and suspended are off. | Charging status |
| Charging enabled | Omitted because a transaction cannot prove permission | Supply state |
| Current limit (optional) | Confirmed session limit in A, with transaction and charger generation | User maximum in A |
| Charging power (optional) | Power.Active.Import in W | Selected power sensor in W |

OCPP 1.6 chargers can send Preparing after a card is shown, without a cable.
In a source build, if both states require a plugged-in car, turn on
**Show the car as connected when the charger reports Preparing or Finishing**. It changes the display
and never what manual control accepts.

Some chargers send no power reading after a stop. A non-zero OCPP reading that
last changed before charging stopped is therefore unknown. A reading that gets
stuck while the charger still reports Charging is not detected.

OCPP source matching uses the connector identifiers from lbbrhzn/ocpp 0.15.
A station limit cannot stand in for a session limit. Matter matching uses
HA's EVSE translation keys for plug, charging, supply and limit, and the power
device class for power. Verify that the power sensor measures this outlet.
Disabled entities and sources on a different device are excluded. The
integration follows entity renames using registry IDs.
Missing sources are unavailable. Ambiguous values are unknown. Neither means zero.

Compare the new device with the original entities while unplugged, plugged in,
charging and suspended. Check that the values recover after a backend reconnect.
Charging power is for display. It can be an old reading and has no guarantee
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
# HA version selected by the component test fixtures
python -m pip install . -r requirements-component.txt
python scripts/install_component_bluetooth.py
python -m pip check
python -m pytest --asyncio-mode=auto integration_tests/component.py integration_tests/examples.py

# HA 2026.12.2 with a temporary configuration directory
python -m pip install . pytest homeassistant==2026.12.2
python -m pytest integration_tests/ha_core.py
python -m integration_tests.restart
```

The first suite exercises the configuration flows for OCPP, Matter and existing
HA entities, including a test number controlled through the options flow.
It also covers entity changes, removal, reload, unload,
notification timing and the history card configuration. The second runs two HA
instances in succession and checks that an OCPP outlet retains its entity IDs
and waits for live source states.
