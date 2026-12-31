"""Restart two isolated HA Core instances with the same config directory."""

import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from types import MappingProxyType
from zipfile import ZipFile

from homeassistant import bootstrap, config_entries, core, loader
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from scripts.build_component import build


async def run(path, first):
    hass = core.HomeAssistant(str(path))
    try:
        loader.async_setup(hass)
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        assert await bootstrap.async_load_base_functionality(hass)
        if first:
            await hass.config_entries.async_add(
                config_entries.ConfigEntry(
                    entry_id="source",
                    domain="ocpp",
                    subentries_data=(),
                    version=1,
                    minor_version=1,
                    data={},
                    options={},
                    title="Garage",
                    unique_id="garage",
                    source=config_entries.SOURCE_IGNORE,
                    discovery_keys=MappingProxyType({}),
                )
            )
            device = dr.async_get(hass).async_get_or_create(
                config_entry_id="source",
                identifiers={("ocpp", "garage")},
                name="Garage",
            )
            er.async_get(hass).async_get_or_create(
                "sensor",
                "ocpp",
                "ocpp.garage.status_connector.sensor",
                suggested_object_id="garage",
                device_id=device.id,
            )
            flow = hass.config_entries.flow
            menu = await flow.async_init("chargeutils", context={"source": "user"})
            step = await flow.async_configure(menu["flow_id"], {"next_step_id": "ocpp"})
            result = await flow.async_configure(
                step["flow_id"], {"status": "sensor.garage"}
            )
            assert result["type"] == "create_entry", result
            entry = result["result"]
            menu = await flow.async_init("chargeutils", context={"source": "user"})
            form = await flow.async_configure(
                menu["flow_id"], {"next_step_id": "simulator"}
            )
            virtual = (await flow.async_configure(form["flow_id"], {}))["result"]
        else:
            entries = {
                item.data["backend"]: item
                for item in hass.config_entries.async_entries("chargeutils")
            }
            entry = entries["ocpp"]
            assert await hass.config_entries.async_setup(entry.entry_id)
            virtual = entries["simulator"]
            assert virtual.state is config_entries.ConfigEntryState.LOADED
        await hass.async_block_till_done()
        sensors = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        assert len(sensors) == 3
        assert all(hass.states.get(x.entity_id).state == "unavailable" for x in sensors)
        hass.states.async_set("sensor.garage", "Charging")
        await hass.async_block_till_done()
        assert {
            x.translation_key: hass.states.get(x.entity_id).state for x in sensors
        } == {"connected": "on", "charging": "on", "charging_activity": "charging"}
        simulated = {
            item.translation_key: item.entity_id
            for item in er.async_entries_for_config_entry(
                er.async_get(hass), virtual.entry_id
            )
        }
        activity = simulated["charging_activity"]
        power = simulated["signed_power"]
        assert hass.states.is_state(activity, "idle")
        assert hass.states.is_state(power, "0")
        assert hass.states.get(activity).attributes["profile"] == "g2v"
        assert hass.states.get(activity).attributes["max_discharge_w"] == 0
        assert hass.states.get(activity).attributes["start_allowed"] is None
        identity = (
            entry.entry_id,
            sorted(x.entity_id for x in sensors),
            virtual.entry_id,
            simulated,
        )
        if first:
            entry.runtime_data._remember("42")
            await hass.services.async_call(
                "chargeutils",
                "simulate_configure",
                {
                    "max_charge_w": 0,
                    "max_discharge_w": 2000,
                    "start_allowed": "discharge",
                    "profile": "v2g",
                },
                blocking=True,
            )
            await hass.services.async_call(
                "chargeutils",
                "simulate_start",
                {"direction": "discharge", "target_w": 2000},
                blocking=True,
            )
            assert hass.states.is_state(activity, "discharging")
            assert hass.states.is_state(power, "-2000")
        else:
            assert "42" in entry.runtime_data._seen_sessions
            assert not entry.runtime_data.manual_armed
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert await hass.config_entries.async_unload(virtual.entry_id)
        return identity
    finally:
        await hass.async_stop(force=True)


def boot(path, stage):
    """Use a fresh HA process so imports cannot survive the package change."""
    subprocess.run(
        [sys.executable, "-m", "integration_tests.restart", str(path), stage],
        check=True,
        timeout=90,
    )
    return json.loads((path / f"{stage}.json").read_text())


def check_restart():
    with tempfile.TemporaryDirectory() as d:
        p = Path(d)
        build(p / "build.zip")
        with ZipFile(p / "build.zip") as archive:
            archive.extractall(p)
        before = boot(p, "manual")
        component = p / "custom_components/chargeutils"
        component.rename(p / "previous")
        build(p / "chargeutils.zip", marketplace=True)
        with ZipFile(p / "chargeutils.zip") as archive:
            archive.extractall(component)
        after = boot(p, "marketplace")
        assert before == after
        print("Stable after restart", after)


if __name__ == "__main__":
    if len(sys.argv) == 1:
        check_restart()
    else:
        directory, stage = sys.argv[1:]
        assert stage in {"manual", "marketplace"}
        sys.path.insert(0, directory)
        identity = asyncio.run(run(Path(directory), stage == "manual"))
        (Path(directory) / f"{stage}.json").write_text(json.dumps(identity))
