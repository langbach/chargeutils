"""Install the distribution archive in an isolated Home Assistant config."""

from zipfile import ZipFile

import probatio as vol
import pytest
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from scripts.build_component import build

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")


@pytest.fixture(autouse=True)
def install(tmp_path, monkeypatch):
    archive = tmp_path / "integration.zip"
    build(archive, marketplace=True)
    with ZipFile(archive) as package:
        package.extractall(tmp_path / "custom_components/chargeutils")
    monkeypatch.syspath_prepend(str(tmp_path))
    import custom_components

    monkeypatch.setattr(
        custom_components, "__path__", [str(tmp_path / "custom_components")]
    )


async def begin(hass, backend):
    flow = hass.config_entries.flow
    menu = await flow.async_init("chargeutils", context={"source": "user"})
    assert menu["type"] == "menu", menu
    return await flow.async_configure(menu["flow_id"], {"next_step_id": backend})


def add_sources(hass, backend, device, items, *, flat_ids=None):
    """Add one connector. Pass flat_ids for a charger with a single connector."""
    cfg = MockConfigEntry(domain=backend)
    cfg.add_to_hass(hass)
    dev = dr.async_get(hass).async_get_or_create(
        config_entry_id=cfg.entry_id,
        identifiers={(backend, item) for item in flat_ids}
        if flat_ids
        else {(backend, device + "-conn1" if backend == "ocpp" else device)},
        name=device,
    )
    for name, value, attrs in items:
        domain, key = name.split(".")
        uid = {
            "control": f"switch.ocpp.{device}.conn1.charge_control",
            "status": f"ocpp.{device}.conn1.status_connector.sensor",
            "watts": f"number.ocpp.{device}.conn1.session_power_limit",
            "limit": f"number.ocpp.{device}.conn1.session_current_limit",
            "power": f"ocpp.{device}.conn1.power_active_import.sensor",
            "export": f"ocpp.{device}.conn1.power_active_export.sensor",
            "other": f"ocpp.{device}.conn1.power_active_import.sensor",
            "maximum": f"number.ocpp.{device}.maximum_current",
        }.get(key.removesuffix("_b"), key)
        if flat_ids:
            uid = uid.replace(".conn1.", ".")
        translation = {
            "plug": "evse_plug",
            "discharging": "evse_discharging_status",
            "charging": "evse_charging_status",
            "supply": "evse_supply_state",
            "limit": "evse_user_max_charge_current",
        }.get(key)
        entity = er.async_get(hass).async_get_or_create(
            domain,
            backend,
            uid if backend == "ocpp" else key,
            translation_key=translation if backend == "matter" else None,
            suggested_object_id=key,
            device_id=dev.id,
            config_entry=cfg,
        )
        assert entity.entity_id == name
        hass.states.async_set(name, value, attrs)


def view(hass, entry):
    items = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert len({i.device_id for i in items}) == 1
    return {i.translation_key: hass.states.get(i.entity_id).state for i in items}


@pytest.mark.asyncio
async def test_ocpp(hass):
    add_sources(
        hass,
        "ocpp",
        "Garage",
        [
            ("number.maximum", "32", {"unit_of_measurement": "A"}),
            ("sensor.status", "Charging", {}),
            ("sensor.power", "1.2", {"unit_of_measurement": "kW"}),
            (
                "number.limit",
                "12",
                {
                    "unit_of_measurement": "A",
                    "transaction_id": 42,
                    "charger_generation": 2,
                    "confirmed_current": 10,
                },
            ),
        ],
    )
    add_sources(
        hass, "ocpp", "Other", [("sensor.other", "0", {"unit_of_measurement": "W"})]
    )
    form = await begin(hass, "ocpp")
    submit = hass.config_entries.flow.async_configure
    result = await submit(form["flow_id"], {"status": "sensor.status"})
    await hass.async_block_till_done()
    entry = result["result"]
    registry = er.async_get(hass)
    assert entry.title == "Garage"
    assert entry.data["sources"] == {
        "status": registry.async_get("sensor.status").id,
        "session_current": registry.async_get("number.limit").id,
        "power": registry.async_get("sensor.power").id,
    }
    assert view(hass, entry) == dict(
        connected="on",
        charging_activity="unknown",
        charging="on",
        current_limit="10.0",
        power="1200",
    )
    duplicate = await begin(hass, "ocpp")
    assert (await submit(duplicate["flow_id"], {"status": "sensor.status"}))[
        "reason"
    ] == "already_configured"
    hass.states.async_set("sensor.status", "SuspendedEV")
    await hass.async_block_till_done()
    assert view(hass, entry)["charging"] == "off"
    er.async_get(hass).async_update_entity(
        "sensor.status", new_entity_id="sensor.renamed"
    )
    await hass.async_block_till_done()
    hass.states.async_set("sensor.renamed", "Available")
    hass.states.async_set("sensor.status", "Charging")
    await hass.async_block_till_done()
    assert view(hass, entry)["connected"] == "off"
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert view(hass, entry)["current_limit"] == "unknown"
    hass.states.async_set("sensor.renamed", "unavailable")
    await hass.async_block_till_done()
    assert set(view(hass, entry).values()) == {"unavailable"}
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_matter(hass):
    add_sources(
        hass,
        "matter",
        "Carport",
        [
            ("binary_sensor.plug", "on", {}),
            ("binary_sensor.supply", "on", {}),
            ("binary_sensor.charging", "off", {}),
            ("binary_sensor.discharging", "off", {}),
            ("sensor.limit", "6000", {"unit_of_measurement": "mA"}),
        ],
    )
    form = await begin(hass, "matter")
    submit = hass.config_entries.flow.async_configure
    entry = (await submit(form["flow_id"], {"plug": "binary_sensor.plug"}))["result"]
    await hass.async_block_till_done()
    assert view(hass, entry) == dict(
        connected="on",
        charging_activity="unknown",
        charging="off",
        enabled="on",
        current_limit="6.0",
    )
    hass.states.async_set("binary_sensor.discharging", "on")
    await hass.async_block_till_done()
    assert view(hass, entry)["charging_activity"] == "discharging"
    assert entry.runtime_data.data.snapshot.charging_activity == "discharging"
    assert view(hass, entry)["charging"] == "off"
    hass.states.async_set("binary_sensor.charging", "on")
    await hass.async_block_till_done()
    assert view(hass, entry)["charging_activity"] == "unknown"
    hass.states.async_set("binary_sensor.discharging", "off")
    await hass.async_block_till_done()
    assert view(hass, entry)["charging_activity"] == "charging"
    hass.states.async_set("binary_sensor.plug", "off")
    await hass.async_block_till_done()
    assert view(hass, entry)["charging_activity"] == "unknown"
    hass.states.async_set("binary_sensor.charging", "off")
    await hass.async_block_till_done()
    assert view(hass, entry)["charging_activity"] == "unknown"
    hass.states.async_set("sensor.limit", "-1", {"unit_of_measurement": "A"})
    hass.states.async_set("binary_sensor.charging", "unknown")
    await hass.async_block_till_done()
    assert view(hass, entry)["current_limit"] == "unknown"
    assert view(hass, entry)["charging"] == "unknown"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def add_test_controls(hass):
    """Provide number and switch platforms with feedback in the test instance."""
    from homeassistant.setup import async_setup_component

    store = {"min": 6, "max": 16, "step": 1, "initial": 8}
    assert await async_setup_component(
        hass, "input_number", {"input_number": {"test_amps": store}}
    )
    number = {
        "name": "Test current",
        "unique_id": "test_current",
        "unit_of_measurement": "A",
        "min": 6,
        "max": 16,
        "step": 1,
        "state": "{{ states('input_number.test_amps') }}",
        "set_value": [
            {
                "action": "input_number.set_value",
                "target": {"entity_id": "input_number.test_amps"},
                "data": {"value": "{{ value }}"},
            }
        ],
    }
    toggles = {"test_pause": {"initial": False}, "test_single": {"initial": False}}
    assert await async_setup_component(
        hass, "input_boolean", {"input_boolean": toggles}
    )
    switches = []
    for key in toggles:
        source = f"input_boolean.{key}"
        switches.append(
            {
                "name": key.replace("_", " "),
                "unique_id": key,
                "state": "{{ is_state('" + source + "', 'on') }}",
                **{
                    service: [
                        {
                            "action": f"input_boolean.{service}",
                            "target": {"entity_id": source},
                        }
                    ]
                    for service in ("turn_on", "turn_off")
                },
            }
        )
    assert await async_setup_component(
        hass, "template", {"template": [{"number": [number], "switch": switches}]}
    )
    await hass.async_block_till_done()
    assert float(hass.states.get("number.test_current").state) == 8


async def exercise_mapped_control(hass, entry, registry):
    from homeassistant.exceptions import HomeAssistantError

    guard = registry.async_get_or_create(
        "input_boolean", "input_boolean", "handover", suggested_object_id="handover"
    )
    hass.states.async_set(guard.entity_id, "on")
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        form["flow_id"], {"manual_enabled": True, "manual_guard": guard.entity_id}
    )
    assert result["type"] == "create_entry", result
    await hass.async_block_till_done()
    controls = {
        item.translation_key: item.entity_id
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
    }

    async def act(domain, service, key, **data):
        await hass.services.async_call(
            domain, service, {"entity_id": controls[key], **data}, blocking=True
        )
        await hass.async_block_till_done()

    assert view(hass, entry)["manual_control"] == "off"
    with pytest.raises(HomeAssistantError, match="manual_disabled"):
        await act("number", "set_value", "current_limit_request", value=10)
    hass.states.async_set(guard.entity_id, "off")
    await hass.async_block_till_done()
    with pytest.raises(HomeAssistantError, match="guard_not_on"):
        await act("switch", "turn_on", "manual_control")
    assert float(hass.states.get("number.test_current").state) == 8
    hass.states.async_set(guard.entity_id, "on")
    await hass.async_block_till_done()
    await act("switch", "turn_on", "manual_control")
    await act("number", "set_value", "current_limit_request", value=10)
    assert float(hass.states.get("number.test_current").state) == 10
    assert view(hass, entry)["last_request"] == "confirmed"
    await act("button", "press", "phases_1")
    assert hass.states.is_state("switch.test_single", "on")
    assert view(hass, entry)["last_request"] == "confirmed"
    await act("button", "press", "stop_charging")
    assert hass.states.is_state("switch.test_pause", "on")
    assert view(hass, entry)["last_request"] == "confirmed"
    assert view(hass, entry)["site_current_limit"] == "6.25"
    hass.states.async_set(guard.entity_id, "off")
    await hass.async_block_till_done()
    assert view(hass, entry)["manual_control"] == "off"
    with pytest.raises(HomeAssistantError, match="guard_not_on"):
        await act("button", "press", "start_charging")
    assert hass.states.is_state("switch.test_pause", "on")


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["outlet", "site", "control"])
async def test_entities(hass, scope):
    from homeassistant.const import EVENT_CALL_SERVICE
    from homeassistant.core import callback
    from homeassistant.helpers.selector import EntitySelector

    sources = {
        "connected": "sensor.status",
        "charging": "sensor.status",
        "enabled": "switch.paused",
        "limit": "number.limit",
        "power": "sensor.power",
        "energy": "sensor.energy",
    }
    control = scope == "control"
    if control:
        scope = "site"
        await add_test_controls(hass)
        sources.update(
            limit_control="number.test_current",
            charge_control="switch.test_pause",
            phase_control="switch.test_single",
            active_phases="switch.test_single",
        )
    targets = set()

    @callback
    def record(event):
        ids = event.data["service_data"].get("entity_id") or []
        targets.update([ids] if isinstance(ids, str) else ids)

    hass.bus.async_listen(EVENT_CALL_SERVICE, record)
    add_sources(
        hass,
        "ocpp",
        "Garage",
        [
            ("sensor.status", "Charging", {}),
            ("switch.paused", "off", {}),
            ("number.limit", "6.25", {"unit_of_measurement": "A"}),
            ("sensor.power", "1200", {"unit_of_measurement": "W"}),
            ("sensor.energy", "3750", {"unit_of_measurement": "Wh"}),
        ],
    )
    form = await begin(hass, "entities")
    schema = form["data_schema"]
    for role in sources:
        assert isinstance(schema.schema[role], EntitySelector)
    with pytest.raises(vol.Invalid):
        schema({"connected": "not an entity id"})

    submit = hass.config_entries.flow.async_configure
    values = {
        **sources,
        "connected_states": "Waiting, Charging, Export",
        "charging_states": "Charging",
        "idle_states": "Waiting",
        "discharging_states": "Export",
        "inverted": True,
        "phases": "3",
        "voltage": 240,
    }
    if control:
        del values["phases"]
        values.update(control_scope="outlet", phase_one="on", phase_three="off")
    overlap = await submit(form["flow_id"], {**values, "idle_states": "Charging"})
    assert overlap["errors"]["idle_states"] == "invalid_states"
    retry = await submit(form["flow_id"], values)
    assert retry["errors"] == {"limit_scope": "missing_scope"}
    suggested = {
        key.schema: key.description["suggested_value"]
        for key in retry["data_schema"].schema
        if key.schema in values
    }
    assert suggested == values
    result = await submit(retry["flow_id"], {**suggested, "limit_scope": scope})
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    entry = result["result"]
    registry = er.async_get(hass)
    assert entry.data["backend"] == "entities"
    assert entry.data["sources"] == {
        role: registry.async_get(entity).id for role, entity in sources.items()
    }
    prefix = "site_" if scope == "site" else ""
    units = {
        f"{prefix}current_limit": "A",
        f"{prefix}power_limit": "kW",
        "power": "kW",
        "energy": "kWh",
    }
    items = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert {
        item.translation_key: hass.states.get(item.entity_id).attributes[
            "unit_of_measurement"
        ]
        for item in items
        if item.translation_key in units
    } == units
    assert view(hass, entry) == {
        "connected": "on",
        "charging": "on",
        "enabled": "on",
        "charging_activity": "charging",
        f"{prefix}current_limit": "6.25",
        f"{prefix}power_limit": "4.5",
        "power": "1.2",
        "energy": "3.75",
        **({"active_phases": "3"} if control else {}),
    }
    if control:
        assert targets.isdisjoint(sources.values())
        await exercise_mapped_control(hass, entry, registry)
        assert targets.intersection(sources.values()) == {
            "number.test_current",
            "switch.test_pause",
            "switch.test_single",
        }
        assert await hass.config_entries.async_unload(entry.entry_id)
        return
    for mode, expected in (
        ("Export", "discharging"),
        ("Waiting", "idle"),
        ("New", "unknown"),
    ):
        hass.states.async_set("sensor.status", mode)
        await hass.async_block_till_done()
        assert view(hass, entry)["charging_activity"] == expected
        assert (entry.runtime_data.data.snapshot.charging_activity or "unknown") == (
            expected
        )
    for entity in set(sources.values()):
        hass.states.async_set(entity, "unavailable")
    await hass.async_block_till_done()
    assert set(view(hass, entry).values()) == {"unknown"}
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert targets.isdisjoint(sources.values())


def choices(form, role):
    return {
        item["value"]: item["label"]
        for item in form["data_schema"].schema[role].config["options"]
    }


@pytest.mark.asyncio
async def test_choose_charger_by_name(hass):
    add_sources(hass, "ocpp", "cp-1", [("sensor.status", "Available", {})])
    form = await begin(hass, "ocpp")
    assert choices(form, "status") == {"sensor.status": "cp-1"}
    assert form["data_schema"]({}) == {"status": "sensor.status"}

    device = er.async_get(hass).async_get("sensor.status").device_id
    dr.async_get(hass).async_update_device(device, name_by_user="Driveway")
    form = await begin(hass, "ocpp")
    assert choices(form, "status") == {"sensor.status": "Driveway"}
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {"status": "sensor.status"}
    )
    assert result["title"] == "Driveway"


@pytest.mark.asyncio
async def test_same_name_is_told_apart(hass):
    registry, devices = er.async_get(hass), dr.async_get(hass)
    cfg = MockConfigEntry(domain="ocpp")
    cfg.add_to_hass(hass)
    for item in ("one", "two"):
        device = devices.async_get_or_create(
            config_entry_id=cfg.entry_id, identifiers={("ocpp", item)}, name="Garage"
        )
        registry.async_get_or_create(
            "sensor",
            "ocpp",
            f"ocpp.{item}.status_connector.sensor",
            suggested_object_id=item,
            device_id=device.id,
            config_entry=cfg,
        )
    form = await begin(hass, "ocpp")
    assert choices(form, "status") == {
        "sensor.one": "Garage (sensor.one)",
        "sensor.two": "Garage (sensor.two)",
    }
    assert "status" not in {
        str(key): key.default
        for key in form["data_schema"].schema
        if key.default is not vol.UNDEFINED
    }


MATTER_OUTLET = [
    ("binary_sensor.plug", "on", {}),
    ("binary_sensor.supply", "on", {}),
    ("binary_sensor.charging", "off", {}),
]


@pytest.mark.asyncio
async def test_ask_when_two_limits_fit(hass):
    """Matter can report the user limit as both a sensor and a number."""
    add_sources(
        hass,
        "matter",
        "Carport",
        [
            *MATTER_OUTLET,
            ("sensor.limit", "6", {"unit_of_measurement": "A"}),
            ("number.limit", "6", {"unit_of_measurement": "A"}),
        ],
    )
    form = await begin(hass, "matter")
    step = await hass.config_entries.flow.async_configure(
        form["flow_id"], {"plug": "binary_sensor.plug"}
    )
    assert step["step_id"] == "measurements"
    assert step["description_placeholders"] == {"outlet": "Carport"}
    suggested = {
        str(key): (key.description or {}).get("suggested_value")
        for key in step["data_schema"].schema
    }
    assert suggested == {
        "supply": "binary_sensor.supply",
        "charging": "binary_sensor.charging",
        "current_limit": None,
    }


@pytest.mark.asyncio
async def test_ask_when_a_device_has_two_plugs(hass):
    """One matching signal can belong to the other outlet. Never guess it."""
    add_sources(hass, "matter", "Carport", MATTER_OUTLET)
    registry = er.async_get(hass)
    plug = registry.async_get("binary_sensor.plug")
    registry.async_get_or_create(
        "binary_sensor",
        "matter",
        "plug-2",
        translation_key="evse_plug_state",
        suggested_object_id="plug_2",
        device_id=plug.device_id,
        config_entry=hass.config_entries.async_get_entry(plug.config_entry_id),
    )
    form = await begin(hass, "matter")
    step = await hass.config_entries.flow.async_configure(
        form["flow_id"], {"plug": "binary_sensor.plug_2"}
    )
    assert step["step_id"] == "measurements"
    assert not any(key.description for key in step["data_schema"].schema)


@pytest.mark.asyncio
async def test_no_outlets(hass):
    for backend in ("ocpp", "matter"):
        assert (await begin(hass, backend))["reason"] == "no_outlet"


@pytest.mark.asyncio
async def test_no_writes_or_rebinding(hass):
    from homeassistant.const import EVENT_CALL_SERVICE
    from homeassistant.core import callback

    calls = []

    @callback
    def record(event):
        calls.append(event.data["domain"])

    hass.bus.async_listen(EVENT_CALL_SERVICE, record)
    add_sources(hass, "ocpp", "Garage", [("sensor.status", "Available", {})])
    form = await begin(hass, "ocpp")
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {"status": "sensor.status"}
    )
    entry = result["result"]
    await hass.async_block_till_done()
    assert view(hass, entry) == {
        "connected": "off",
        "charging": "off",
        "charging_activity": "idle",
    }
    er.async_get(hass).async_remove("sensor.status")
    hass.states.async_set("sensor.status", "Charging")
    await hass.async_block_till_done()
    assert set(view(hass, entry).values()) == {"unavailable"}
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not set(calls).intersection(
        {"number", "switch", "ocpp", "matter", "chargeutils"}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("only_signal", ["supply", "charging"])
async def test_matter_needs_both_signals(hass, only_signal):
    add_sources(
        hass,
        "matter",
        "Garage",
        [
            ("binary_sensor.plug", "on", {}),
            (f"binary_sensor.{only_signal}", "on", {}),
        ],
    )
    form = await begin(hass, "matter")
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {"plug": "binary_sensor.plug"}
    )
    assert result["type"] == "abort"
    assert result["reason"] == "missing_matter"


@pytest.mark.asyncio
async def test_manual_watt_handover(hass):
    """Use real HA settings, entities and services with a simulated OCPP outlet."""
    from unittest.mock import patch

    add_sources(
        hass,
        "ocpp",
        "Garage",
        [
            ("sensor.status", "Charging", {}),
            (
                "number.watts",
                "11040",
                {
                    "unit_of_measurement": "W",
                    "min": 4140,
                    "max": 11040,
                    "step": 1,
                    "transaction_id": 42,
                    "charger_generation": 3,
                    "charging_profile_purpose": "TxProfile",
                    "confirmed_power": 11040,
                    "charging_rate_unit": "W",
                },
            ),
        ],
    )
    registry = er.async_get(hass)
    guard = registry.async_get_or_create(
        "input_boolean", "input_boolean", "handover", suggested_object_id="handover"
    )
    hass.states.async_set(guard.entity_id, "on")
    form = await begin(hass, "ocpp")
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {"status": "sensor.status"}
    )
    entry = result["result"]
    await hass.async_block_till_done()
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        form["flow_id"],
        {
            "manual_enabled": True,
            "manual_guard": guard.entity_id,
            "session_power": "number.watts",
            "profile_type": "W",
            "phases": "3",
        },
    )
    assert result["type"] == "create_entry", result
    await hass.async_block_till_done()
    assert entry.options["manual_guard_id"] == guard.id
    assert view(hass, entry)["manual_control"] == "off"
    calls = []

    controls = {
        item.translation_key: item.entity_id
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    call_service = hass.services.async_call

    async def route(domain, service, service_data=None, *args, **kwargs):
        if (domain, service) == ("number", "set_value") and service_data[
            "entity_id"
        ] == "number.watts":
            calls.append(dict(service_data))
            return None
        return await call_service(domain, service, service_data, *args, **kwargs)

    outlet = entry.runtime_data
    with patch.object(
        type(hass.services), "async_call", new=lambda self, *a, **kw: route(*a, **kw)
    ):
        await outlet.async_request_power(7000)
        assert not calls
        await call_service(
            "switch",
            "turn_on",
            {"entity_id": controls["manual_control"]},
            blocking=True,
        )
        await hass.async_block_till_done()
        await call_service(
            "number",
            "set_value",
            {"entity_id": controls["power_limit_request"], "value": 7000},
            blocking=True,
        )
        assert calls == [{"entity_id": "number.watts", "value": 6900}]
        hass.states.async_set(guard.entity_id, "off")
        await hass.async_block_till_done()
        assert view(hass, entry)["manual_control"] == "off"
        hass.states.async_set(guard.entity_id, "on")
        await hass.async_block_till_done()
        await outlet.async_request_power(7000)
        assert len(calls) == 1
    assert await hass.config_entries.async_unload(entry.entry_id)


async def tagged_outlet(
    hass, *, extra=(), measurements=None, options=None, flat_ids=None
):
    """Configure an idle OCPP outlet with a live generation and a handover."""
    add_sources(
        hass,
        "ocpp",
        "garage",
        [
            ("sensor.status", "Preparing", {}),
            (
                "switch.control",
                "off",
                {
                    "devid": "garage",
                    "conn_id": 1,
                    "charger_generation": 1,
                    "transaction_id": None,
                },
            ),
            *extra,
        ],
        flat_ids=flat_ids,
    )
    registry = er.async_get(hass)
    guard = registry.async_get_or_create(
        "input_boolean", "input_boolean", "handover", suggested_object_id="handover"
    )
    hass.states.async_set(guard.entity_id, "on")
    form = await begin(hass, "ocpp")
    submit = hass.config_entries.flow.async_configure
    result = await submit(form["flow_id"], {"status": "sensor.status"})
    if measurements:
        bound = set(result["result"].data["sources"].values())
        assert {registry.async_get(item).id for item in measurements.values()} <= bound
    await hass.async_block_till_done()
    entry = result["result"]
    flow = hass.config_entries.options
    form = await flow.async_init(entry.entry_id)
    result = await flow.async_configure(
        form["flow_id"],
        {
            "manual_enabled": True,
            "manual_guard": guard.entity_id,
            "charge_control": "switch.control",
            **(options or {}),
        },
    )
    assert result["type"] == "create_entry", result
    await hass.async_block_till_done()
    buttons = {
        i.translation_key: i.entity_id
        for i in er.async_entries_for_config_entry(registry, entry.entry_id)
        if i.domain == "button"
    }

    async def start(tag, button="start_charging", context=None):
        await hass.services.async_call(
            "chargeutils",
            "start_transaction",
            {"outlet": buttons[button], "id_tag": tag},
            context=context,
            blocking=True,
        )

    return entry.runtime_data, start


@pytest.mark.parametrize("flat_ids", [None, {"garage"}])
async def test_exact_session_watts(hass, flat_ids):
    """Use the packaged component, local bounds and the registered OCPP switch."""
    outlet, _ = await tagged_outlet(
        hass,
        flat_ids=flat_ids,
        options={"profile_type": "W", "session_min_w": 1200, "session_max_w": 8000},
    )
    calls = []

    async def record(call):
        calls.append(dict(call.data))

    hass.services.async_register("ocpp", "set_session_limit", record)
    hass.states.async_set("sensor.status", "Charging")
    attrs = dict(devid="garage", conn_id=1, transaction_id=77, charger_generation=1)
    hass.states.async_set("switch.control", "on", attrs)
    await hass.async_block_till_done()
    assert outlet.phases is None
    assert (await outlet.async_request_power(7001)).state == "not_sent"
    outlet.arm()
    assert (await outlet.async_request_power(8001)).state == "not_sent"
    assert (await outlet.async_request_power(1199)).state == "not_sent"
    assert not calls
    registry = er.async_get(hass)
    number = next(
        item.entity_id
        for item in er.async_entries_for_config_entry(registry, outlet.entry.entry_id)
        if item.translation_key == "power_limit_request"
    )
    await hass.services.async_call(
        "number", "set_value", {"entity_id": number, "value": 7001}, blocking=True
    )
    assert calls == [{"devid": "garage", "conn_id": 1, "limit_watts": 7001}]
    assert outlet.last_record.sent_watts == 7001
    assert outlet.data.confirmed_power_limit_w is None
    hass.states.async_set("switch.control", "on", dict(attrs, conn_id=2))
    await hass.async_block_till_done()
    outlet.arm()
    assert (await outlet.async_request_power(5000)).state == "not_sent"
    assert len(calls) == 1
    await hass.config_entries.async_unload(outlet.entry.entry_id)


@pytest.mark.asyncio
async def test_tagged_start(hass):
    """Keep tag selection per call and preserve the ordinary button path."""
    from homeassistant.exceptions import HomeAssistantError

    outlet, start = await tagged_outlet(hass)
    calls = []

    async def record(call):
        calls.append((call.domain, call.service, dict(call.data)))
        if call.data.get("id_tag") == "Rejected":
            raise HomeAssistantError("Rejected")

    hass.services.async_register("ocpp", "start_transaction", record)
    hass.services.async_register("switch", "turn_on", record)
    with pytest.raises(HomeAssistantError):
        await start("001")
    outlet.set_manual_armed(True)
    with pytest.raises(HomeAssistantError):
        await start("001", "stop_charging")
    with pytest.raises(HomeAssistantError):
        await start(" 001")
    assert not calls
    import asyncio

    results = await asyncio.gather(
        start("001ABC"), start("002ABC"), return_exceptions=True
    )
    assert results[0] is None
    assert isinstance(results[1], HomeAssistantError)
    first = outlet._window
    assert first is not None
    with pytest.raises(HomeAssistantError):
        await start("003ABC")
    assert outlet._window is first
    assert "001ABC" not in str(outlet.last_record.as_attributes())
    assert calls == [
        (
            "ocpp",
            "start_transaction",
            {"devid": "garage", "conn_id": 1, "id_tag": "001ABC"},
        )
    ]
    hass.states.async_set("input_boolean.handover", "off")
    await hass.async_block_till_done()
    with pytest.raises(HomeAssistantError):
        await start("001")
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_tag_requires_admin(hass, hass_read_only_user):
    from homeassistant.core import Context
    from homeassistant.exceptions import Unauthorized

    outlet, start = await tagged_outlet(hass)
    outlet.set_manual_armed(True)
    with pytest.raises(Unauthorized):
        await start("123456", context=Context(user_id=hass_read_only_user.id))
    assert outlet.last_record is None


@pytest.mark.asyncio
@pytest.mark.parametrize("tag", ["123456", "001234", "Rejected"])
async def test_tag_template_and_no_retry(hass, tag):
    from pathlib import Path

    import yaml
    from homeassistant.exceptions import HomeAssistantError
    from homeassistant.setup import async_setup_component

    outlet, start = await tagged_outlet(hass)
    outlet.set_manual_armed(True)
    calls = []

    async def record(call):
        calls.append(call.data["id_tag"])
        if tag == "Rejected":
            raise HomeAssistantError("Rejected")

    hass.services.async_register("ocpp", "start_transaction", record)
    if tag == "Rejected":
        with pytest.raises(HomeAssistantError):
            await start(tag)
    else:
        guide = (
            Path(__file__).resolve().parents[1] / "docs/home-assistant.md"
        ).read_text()
        example = (
            guide.split("## One RFID tag per start")[-1]
            .split("```yaml")[-1]
            .split("```")[0]
        )
        actions = yaml.safe_load(example)
        actions[0]["variables"]["tags"]["Ford"] = tag
        button = next(
            i.entity_id
            for i in er.async_entries_for_config_entry(
                er.async_get(hass), outlet.entry.entry_id
            )
            if i.translation_key == "start_charging"
        )
        actions[-1]["data"] = actions[-1]["data"].replace(
            "button.garage_start_charging", button
        )
        hass.states.async_set("input_select.vehicle_at_garage", "Ford")
        config = {
            "alias": "Test RFID",
            "triggers": [{"trigger": "event", "event_type": "start_test"}],
            "actions": actions,
        }
        assert await async_setup_component(hass, "automation", {"automation": [config]})
        await hass.async_block_till_done()
        hass.bus.async_fire("start_test")
        await hass.async_block_till_done()
    assert calls == [tag]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"transaction_id": "42"},
        {"charger_generation": False},
        {"devid": "neighbour"},
        {"devid": "garage.conn1"},
        {"conn_id": 2},
        {"restored": True},
        {},
    ],
)
async def test_tagged_start_requires_live_matching_target(hass, change):
    """Refuse an old OCPP version, a different port or an already active session."""
    from homeassistant.exceptions import HomeAssistantError

    outlet, start = await tagged_outlet(hass)
    calls = []

    async def record(call):
        calls.append(call)

    hass.services.async_register("ocpp", "start_transaction", record)
    hass.services.async_register("switch", "turn_on", record)
    attrs = dict(hass.states.get("switch.control").attributes)
    hass.states.async_set(
        "switch.control", "off", {**attrs, **change} if change else {}
    )
    await hass.async_block_till_done()
    outlet.set_manual_armed(True)
    with pytest.raises(HomeAssistantError):
        await start("001ABC")
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["button", "connector_round_trip"])
async def test_tagged_start_while_button_changes(hass, change):
    """A queued request must stop when its button becomes unavailable."""
    import asyncio

    from homeassistant.exceptions import HomeAssistantError

    outlet, start = await tagged_outlet(hass)
    outlet.set_manual_armed(True)
    calls = []

    async def record(call):
        calls.append(call)

    hass.services.async_register("ocpp", "start_transaction", record)
    button = next(
        i.entity_id
        for i in er.async_entries_for_config_entry(
            er.async_get(hass), outlet.entry.entry_id
        )
        if i.translation_key == "start_charging"
    )
    async with outlet.adapter._lock:
        task = asyncio.create_task(start("001ABC"))
        await asyncio.sleep(0)
        if change == "button":
            hass.states.async_set(button, "unavailable")
        else:
            attrs = dict(hass.states.get("switch.control").attributes)
            hass.states.async_set("switch.control", "off", {**attrs, "conn_id": 2})
            hass.states.async_set("switch.control", "off", attrs)
    with pytest.raises(HomeAssistantError):
        await task
    assert not calls


@pytest.mark.asyncio
async def test_missing_transaction_key_preserves_observation(hass):
    from homeassistant.exceptions import HomeAssistantError

    outlet, start = await tagged_outlet(hass)
    outlet.set_manual_armed(True)
    calls = []

    async def record(call):
        calls.append(call)

    hass.services.async_register("ocpp", "start_transaction", record)
    await start("001ABC")
    first = outlet._window
    assert first is not None
    attrs = dict(hass.states.get("switch.control").attributes)
    del attrs["transaction_id"]
    hass.states.async_set("switch.control", "off", attrs)
    with pytest.raises(HomeAssistantError):
        await start("002ABC")
    from custom_components.chargeutils.lib.model import Action

    await outlet.async_request_switch(Action.STOP)
    assert outlet._window is first
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_tagged_start_cannot_follow_another_connector(hass):
    outlet, start = await tagged_outlet(hass)
    outlet.set_manual_armed(True)

    async def accept(call):
        return None

    hass.services.async_register("ocpp", "start_transaction", accept)
    await start("001ABC")
    attrs = dict(hass.states.get("switch.control").attributes)
    hass.states.async_set(
        "switch.control", "on", {**attrs, "conn_id": 2, "transaction_id": "93"}
    )
    await hass.async_block_till_done()
    assert not outlet.manual_armed
    assert outlet.last_record.bound_session_id is None
    assert outlet.last_record.verdict.value == "context_changed"


@pytest.mark.asyncio
async def test_tagged_start_cannot_follow_two_delayed_sessions(hass):
    """Two pending transaction events cannot prove which start succeeded."""
    outlet, start = await tagged_outlet(hass)
    outlet.set_manual_armed(True)

    async def accept(call):
        return None

    hass.services.async_register("ocpp", "start_transaction", accept)
    await start("001ABC")
    attrs = dict(hass.states.get("switch.control").attributes)
    from homeassistant.core import Event

    outlet.unsubscribe()
    outlet.unsubscribe = None
    pending = []
    for tx in ("43", "44"):
        previous = hass.states.get("switch.control")
        hass.states.async_set("switch.control", "on", {**attrs, "transaction_id": tx})
        pending.append(
            Event(
                "state_changed",
                {
                    "entity_id": "switch.control",
                    "old_state": previous,
                    "new_state": hass.states.get("switch.control"),
                },
            )
        )
    hass.states.async_set("sensor.status", "Charging")
    for event in pending:
        outlet.refresh_states(event)
    await hass.async_block_till_done()
    assert outlet.last_record.verdict.value == "context_changed"
    assert outlet.last_record.bound_session_id is None
    assert not outlet.manual_armed


SESSION_LIMIT = {
    "min": 0,
    "max": 32.0,
    "step": 1,
    "mode": "auto",
    "profile_purpose": "TxProfile",
    "transaction_id": "43",
    "charger_generation": 1,
    "profile_id": 1001,
    "confirmed_current": None,
    "unit_of_measurement": "A",
    "icon": "mdi:ev-station",
    "friendly_name": "garage Session Current Limit",
}


async def limited_outlet(hass):
    """Arm an idle outlet that also maps the real Session Current Limit."""
    from unittest.mock import patch

    outlet, start = await tagged_outlet(
        hass,
        extra=[("number.limit", "unavailable", {})],
        measurements={"session_current": "number.limit"},
        options={"profile_type": "A"},
    )
    outlet.set_manual_armed(True)
    calls = []
    call_service = hass.services.async_call

    async def route(domain, service, data=None, *args, **kwargs):
        if (data or {}).get("entity_id") == "number.limit":
            calls.append(dict(data))
            return None
        return await call_service(domain, service, data, *args, **kwargs)

    routed = patch.object(
        type(hass.services), "async_call", new=lambda self, *a, **kw: route(*a, **kw)
    )
    return outlet, start, calls, routed


@pytest.mark.asyncio
async def test_first_limit_after_tagged_start(hass):
    """A new session leaves the limit unknown without withdrawing permission."""
    outlet, start, calls, routed = await limited_outlet(hass)

    async def accept(call):
        return None

    hass.services.async_register("ocpp", "start_transaction", accept)
    await start("001ABC")
    attrs = dict(hass.states.get("switch.control").attributes)
    hass.states.async_set("sensor.status", "Charging")
    hass.states.async_set("switch.control", "on", {**attrs, "transaction_id": "43"})
    hass.states.async_set("number.limit", "unknown", SESSION_LIMIT)
    await hass.async_block_till_done()
    assert outlet.manual_armed
    assert outlet.last_record.bound_session_id == "43"
    items = er.async_entries_for_config_entry(er.async_get(hass), outlet.entry.entry_id)
    request = next(
        i.entity_id for i in items if i.translation_key == "current_limit_request"
    )
    assert hass.states.get(request).state == "unknown"
    with routed:
        await hass.services.async_call(
            "number", "set_value", {"entity_id": request, "value": 10}, blocking=True
        )
    assert calls == [{"entity_id": "number.limit", "value": 10.0}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"transaction_id": None},
        {"transaction_id": "44"},
        {"charger_generation": 2},
        {"charger_generation": None},
        {"confirmed_current": 10},
    ],
)
async def test_unknown_limit_with_changed_identity_disarms(hass, change):
    outlet, _, calls, routed = await limited_outlet(hass)
    attrs = dict(hass.states.get("switch.control").attributes)
    hass.states.async_set("sensor.status", "Charging")
    hass.states.async_set("switch.control", "on", {**attrs, "transaction_id": "43"})
    hass.states.async_set("number.limit", "unknown", SESSION_LIMIT)
    await hass.async_block_till_done()
    assert outlet.manual_armed
    hass.states.async_set("number.limit", "unknown", {**SESSION_LIMIT, **change})
    await hass.async_block_till_done()
    assert not outlet.manual_armed
    with routed:
        assert (await outlet.async_request_current(10000)).state == "not_sent"
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["unknown", "unavailable"])
async def test_losing_an_accepted_limit_still_disarms(hass, state):
    outlet, _, calls, routed = await limited_outlet(hass)
    attrs = dict(hass.states.get("switch.control").attributes)
    hass.states.async_set("sensor.status", "Charging")
    hass.states.async_set("switch.control", "on", {**attrs, "transaction_id": "43"})
    hass.states.async_set(
        "number.limit", "10", {**SESSION_LIMIT, "confirmed_current": 10.0}
    )
    await hass.async_block_till_done()
    assert outlet.manual_armed
    hass.states.async_set(
        "number.limit", state, SESSION_LIMIT if state == "unknown" else {}
    )
    await hass.async_block_till_done()
    assert not outlet.manual_armed
    with routed:
        assert (await outlet.async_request_current(16000)).state == "not_sent"
    assert not calls


@pytest.mark.asyncio
@pytest.mark.parametrize("ids", [{"ABC123", "garage"}, {"garage"}])
async def test_tagged_start_on_single_connector_charger(hass, ids):
    """OCPP registers the charger device under its own ID and its HA name."""
    outlet, start = await tagged_outlet(hass, flat_ids=ids)
    outlet.set_manual_armed(True)
    calls = []

    async def record(call):
        calls.append(dict(call.data))

    hass.services.async_register("ocpp", "start_transaction", record)
    await start("001ABC")
    assert calls == [{"devid": "garage", "conn_id": 1, "id_tag": "001ABC"}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ids", "change"),
    [
        ({"ABC123", "garage"}, {"conn_id": 2}),
        ({"ABC123", "garage"}, {"devid": "ABC123"}),
        ({"ABC123", "garage"}, {"devid": "neighbour"}),
        ({"ABC123", "other"}, {}),
        ({"garage", "garage-conn1"}, {}),
        ({"garage", "garage-conn2"}, {}),
        ({"garage-conn1"}, {}),
        ({"ABC123", "garage", "neighbour"}, {}),
    ],
)
async def test_single_connector_match_stays_exact(hass, ids, change):
    """A second identifier must not admit another connector or charger."""
    from homeassistant.exceptions import HomeAssistantError

    outlet, start = await tagged_outlet(hass, flat_ids=ids)
    calls = []

    async def record(call):
        calls.append(call)

    hass.services.async_register("ocpp", "start_transaction", record)
    attrs = dict(hass.states.get("switch.control").attributes)
    hass.states.async_set("switch.control", "off", {**attrs, **change})
    await hass.async_block_till_done()
    outlet.set_manual_armed(True)
    with pytest.raises(HomeAssistantError, match="No matching idle OCPP connector"):
        await start("001ABC")
    assert not calls


@pytest.mark.asyncio
async def test_connector_device_accepts_no_second_identifier(hass):
    """A numbered connector has exactly one identifier and stays strict."""
    from homeassistant.exceptions import HomeAssistantError

    outlet, start = await tagged_outlet(hass)
    calls = []

    async def record(call):
        calls.append(call)

    hass.services.async_register("ocpp", "start_transaction", record)
    registry = dr.async_get(hass)
    registry.async_update_device(
        outlet.entry.data["device"],
        new_identifiers={("ocpp", "garage-conn1"), ("ocpp", "garage-conn2")},
    )
    await hass.async_block_till_done()
    outlet.set_manual_armed(True)
    with pytest.raises(HomeAssistantError, match="No matching idle OCPP connector"):
        await start("001ABC")
    assert not calls


@pytest.mark.asyncio
async def test_refused_actions_fail_the_caller(hass):
    """An automation must stop instead of continuing after a refusal."""
    from homeassistant.exceptions import HomeAssistantError

    outlet, _ = await tagged_outlet(hass)
    entities = {
        i.translation_key: i.entity_id
        for i in er.async_entries_for_config_entry(
            er.async_get(hass), outlet.entry.entry_id
        )
    }

    async def act(domain, service, key):
        await hass.services.async_call(
            domain, service, {"entity_id": entities[key]}, blocking=True
        )

    with pytest.raises(HomeAssistantError, match="manual_disabled"):
        await act("button", "press", "stop_charging")
    hass.states.async_set("input_boolean.handover", "off")
    await hass.async_block_till_done()
    with pytest.raises(HomeAssistantError, match="guard_not_on"):
        await act("switch", "turn_on", "manual_control")
    hass.states.async_set("input_boolean.handover", "on")
    await hass.async_block_till_done()
    await act("switch", "turn_on", "manual_control")
    assert outlet.manual_armed
    # The car has no transaction, so there is nothing to stop.
    with pytest.raises(HomeAssistantError, match="unsupported"):
        await act("button", "press", "stop_charging")


@pytest.mark.asyncio
async def test_options_can_be_saved_without_a_guard(hass):
    """Leaving the hand-over empty is valid only while control is disabled."""
    outlet, _ = await tagged_outlet(hass)
    entry = outlet.entry
    flow = hass.config_entries.options

    def guard_field(form):
        return next(k for k in form["data_schema"].schema if k == "manual_guard")

    form = await flow.async_init(entry.entry_id)
    assert guard_field(form).description == {
        "suggested_value": "input_boolean.handover"
    }
    form = await flow.async_configure(form["flow_id"], {"manual_enabled": True})
    assert form["errors"] == {"manual_guard": "missing_guard"}

    # The saved guard has been deleted, so nothing can be suggested.
    er.async_get(hass).async_remove("input_boolean.handover")
    await hass.async_block_till_done()
    form = await flow.async_init(entry.entry_id)
    assert guard_field(form).description is None
    result = await flow.async_configure(form["flow_id"], {"manual_enabled": False})
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert not entry.runtime_data.manual_configured

    # A first visit with control off must not demand a guard either.
    hass.config_entries.async_update_entry(entry, options={})
    await hass.async_block_till_done()
    form = await flow.async_init(entry.entry_id)
    result = await flow.async_configure(form["flow_id"], {"manual_enabled": False})
    assert result["type"] == "create_entry"


@pytest.mark.asyncio
async def test_pause_in_one_transaction_keeps_limits_usable(hass):
    """OCPP 2.x reports Preparing while the same transaction stays open."""
    outlet, _, calls, routed = await limited_outlet(hass)
    control = dict(hass.states.get("switch.control").attributes)

    async def show(status, tx):
        active = status == "Charging"
        hass.states.async_set("sensor.status", status)
        hass.states.async_set(
            "switch.control",
            "on" if active else "off",
            {**control, "transaction_id": tx},
        )
        hass.states.async_set(
            "number.limit",
            "unknown" if active else "unavailable",
            {**SESSION_LIMIT, "transaction_id": tx} if active else {},
        )
        await hass.async_block_till_done()

    for status in ("Charging", "Preparing", "Charging"):
        await show(status, "43")
    outlet.set_manual_armed(True)
    with routed:
        assert (await outlet.async_request_current(10000)).state != "not_sent"
    # The next transaction replaces the paused one without a new plug event.
    await show("Preparing", "43")
    await show("Preparing", "44")
    await show("Charging", "44")
    assert outlet._closed_sessions == {"43"}
    outlet.set_manual_armed(True)
    with routed:
        assert (await outlet.async_request_current(12000)).state != "not_sent"
    assert [call["value"] for call in calls] == [10.0, 12.0]
    # A real disconnect still retires the session.
    await show("Available", None)
    await show("Charging", "44")
    outlet.set_manual_armed(True)
    with routed:
        assert (await outlet.async_request_current(10000)).state == "not_sent"
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_preparing_can_mean_connected(hass):
    """The option changes the display only and survives turning control on and off."""
    outlet, _ = await tagged_outlet(hass)
    entry = outlet.entry
    flow = hass.config_entries.options

    async def configure(data):
        form = await flow.async_init(entry.entry_id)
        result = await flow.async_configure(form["flow_id"], data)
        assert result["type"] == "create_entry", result
        await hass.async_block_till_done()

    async def shown(status):
        hass.states.async_set("sensor.status", status)
        await hass.async_block_till_done()
        states = view(hass, entry)
        if status in ("Preparing", "Finishing"):
            assert states["charging_activity"] == "unknown"
            assert entry.runtime_data.data.snapshot.charging_activity is None
        return states["connected"], states["charging"]

    assert await shown("Preparing") == ("unknown", "off")
    await configure({"manual_enabled": False, "preparing_connected": True})
    assert await shown("Preparing") == ("on", "off")
    assert await shown("Finishing") == ("on", "off")
    assert await shown("Available") == ("off", "off")
    assert await shown("Faulted") == ("unknown", "unknown")
    await shown("Preparing")
    assert entry.runtime_data.data.snapshot.connected is None

    await configure(
        {
            "manual_enabled": True,
            "manual_guard": "input_boolean.handover",
            "charge_control": "switch.control",
            "preparing_connected": True,
        }
    )
    assert await shown("Preparing") == ("on", "off")
    await configure({"manual_enabled": False, "preparing_connected": False})
    assert await shown("Preparing") == ("unknown", "off")


@pytest.mark.asyncio
async def test_virtual_outlet(hass):
    from homeassistant.exceptions import HomeAssistantError

    assert not hass.services.has_service("chargeutils", "simulate_start")
    add_sources(
        hass,
        "ocpp",
        "Garage",
        [
            ("sensor.status", "Charging", {}),
            ("sensor.power", "1.2", {"unit_of_measurement": "kW"}),
        ],
    )
    physical = await begin(hass, "ocpp")
    ocpp = (
        await hass.config_entries.flow.async_configure(
            physical["flow_id"], {"status": "sensor.status"}
        )
    )["result"]
    await hass.async_block_till_done()
    original = view(hass, ocpp)
    assert original["power"] == "1200"
    form = await begin(hass, "simulator")
    assert form["type"] == "form"
    result = await hass.config_entries.flow.async_configure(form["flow_id"], {})
    entry = result["result"]
    await hass.async_block_till_done()
    assert view(hass, entry) == {"charging_activity": "idle", "signed_power": "0"}
    assert (await begin(hass, "simulator"))["reason"] == "already_configured"

    async def send(action, **data):
        await hass.services.async_call(
            "chargeutils", "simulate_" + action, data, blocking=True
        )
        await hass.async_block_till_done()

    for invalid in (
        {"target_w": -2000},
        {"target_w": 0},
        {"target_w": 1600.5},
        {"target_w": True},
        {"direction": "reverse"},
        {"entity_id": "sensor.status"},
    ):
        with pytest.raises(vol.Invalid):
            await send("start", **({"direction": "charge", "target_w": 2000} | invalid))
    limits = {
        "max_charge_w": 5000,
        "max_discharge_w": 2000,
        "profile": "v2h",
        "home_demand_w": 2000,
    }
    for direction, watts, activity in (
        ("charge", 5000, "charging"),
        ("discharge", -2000, "discharging"),
    ):
        with pytest.raises(HomeAssistantError):
            await send("start", direction=direction, target_w=abs(watts))
        await send("configure", **limits, start_allowed=direction)
        await send("start", direction=direction, target_w=abs(watts))
        assert view(hass, entry) == {
            "charging_activity": activity,
            "signed_power": str(watts),
        }
        other = "charge" if direction == "discharge" else "discharge"
        with pytest.raises(HomeAssistantError):
            await send("set_target", direction=other, target_w=1600)
        await send("set_target", direction=direction, target_w=1600)
        assert view(hass, entry)["signed_power"] == ("1600" if watts > 0 else "-1600")
        await send("configure", max_charge_w=0, max_discharge_w=0)
        await send("stop", direction=direction)
        assert view(hass, entry) == {"charging_activity": "idle", "signed_power": "0"}

    await send("configure", **limits, start_allowed="discharge")
    await send("start", direction="discharge", target_w=2000)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert view(hass, entry) == {"charging_activity": "idle", "signed_power": "0"}
    with pytest.raises(HomeAssistantError):
        await send("start", direction="discharge", target_w=2000)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not hass.services.has_service("chargeutils", "simulate_start")
    assert view(hass, ocpp) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["g2v", "v2h", "v2g"])
async def test_virtual_profiles(hass, profile):
    from homeassistant.exceptions import HomeAssistantError

    form = await begin(hass, "simulator")
    entry = (await hass.config_entries.flow.async_configure(form["flow_id"], {}))[
        "result"
    ]
    await hass.async_block_till_done()
    activity = next(
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.translation_key == "charging_activity"
    )

    def attrs():
        return hass.states.get(activity).attributes

    async def send(action, **data):
        await hass.services.async_call(
            "chargeutils", "simulate_" + action, data, blocking=True
        )

    assert attrs()["profile"] == "g2v"
    settings = dict(
        profile=profile, home_demand_w=1000, max_charge_w=5000, max_discharge_w=2000
    )
    await send("configure", **settings, start_allowed="charge")
    assert attrs()["profile"] == profile
    assert (
        attrs()["discharge_ceiling_w"] == {"g2v": 0, "v2h": 1000, "v2g": 2000}[profile]
    )
    await send("start", direction="charge", target_w=5000)
    assert attrs()["grid_w"] == 6000
    await send("stop", direction="charge")
    if profile == "g2v":
        with pytest.raises(HomeAssistantError):
            await send("configure", **settings, start_allowed="discharge")
    else:
        await send("configure", **settings, start_allowed="discharge")
    if profile != "v2g":
        with pytest.raises(HomeAssistantError):
            await send("start", direction="discharge", target_w=2000)
        assert attrs()["last_request"]["outcome"] == "not_sent"
        assert attrs()["last_request"]["reason"] == (
            "unsupported" if profile == "g2v" else "out_of_range"
        )
        assert attrs()["grid_w"] == 1000
    if profile != "g2v":
        await send(
            "start", direction="discharge", target_w=1000 if profile == "v2h" else 2000
        )
        assert attrs()["grid_w"] == (0 if profile == "v2h" else -1000)
        assert attrs()["last_request"]["outcome"] == "accepted"
        with pytest.raises(HomeAssistantError):
            await send("configure", max_charge_w=0, max_discharge_w=0, profile="g2v")
        assert attrs()["profile"] == profile
        await send("set_target", direction="discharge", target_w=800)
        assert attrs()["grid_w"] == 200
        await send("stop", direction="discharge")
    assert attrs()["grid_w"] == 1000
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
async def test_latest_submission_survives_late_success(hass, monkeypatch):
    import asyncio

    from homeassistant.exceptions import HomeAssistantError

    form = await begin(hass, "simulator")
    entry = (await hass.config_entries.flow.async_configure(form["flow_id"], {}))[
        "result"
    ]
    await hass.async_block_till_done()
    activity = next(
        e.entity_id
        for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if e.translation_key == "charging_activity"
    )
    sim = entry.runtime_data.sim
    apply = sim.apply
    sent = asyncio.Event()
    release = asyncio.Event()

    async def delayed(request):
        result = await apply(request)
        if request.target_w == 5000:
            sent.set()
            await release.wait()
        return result

    monkeypatch.setattr(sim, "apply", delayed)

    async def send(action, **data):
        await hass.services.async_call(
            "chargeutils", "simulate_" + action, data, blocking=True
        )

    await send(
        "configure", max_charge_w=5000, max_discharge_w=0, start_allowed="charge"
    )
    first = asyncio.create_task(send("start", direction="charge", target_w=5000))
    try:
        await asyncio.wait_for(sent.wait(), timeout=5)
        with pytest.raises(HomeAssistantError):
            await send("start", direction="charge", target_w=1600)
    finally:
        release.set()
        await first
    assert hass.states.get(activity).attributes["last_request"] == {
        "action": "simulate_start",
        "direction": "charge",
        "target_w": 1600,
        "outcome": "not_sent",
        "reason": "unguarded",
    }
    assert view(hass, entry)["signed_power"] == "5000"
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", ["switch", "device", "entry", "handover"])
async def test_tagged_request_loses_authority(hass, monkeypatch, lost):
    from homeassistant.exceptions import HomeAssistantError

    outlet, start = await tagged_outlet(hass)
    outlet.set_manual_armed(True)
    calls = []

    async def record(call):
        calls.append(call)

    hass.services.async_register("ocpp", "start_transaction", record)
    with monkeypatch.context() as patch:
        if lost == "switch":
            patch.delitem(outlet.ids, "charge_control")
        elif lost == "device":
            devices = dr.async_get(hass)
            original = type(devices).async_get
            device_id = er.async_get(hass).async_get("switch.control").device_id
            patch.setattr(
                type(devices),
                "async_get",
                lambda self, key: None if key == device_id else original(self, key),
            )
        elif lost == "entry":
            entries = hass.config_entries
            original = type(entries).async_get_entry
            patch.setattr(
                type(entries),
                "async_get_entry",
                lambda self, key: (
                    None if key == outlet.entry.entry_id else original(self, key)
                ),
            )
        else:
            patch.setattr(outlet, "_same_handover", lambda: False)
        with pytest.raises(HomeAssistantError):
            await start("test-tag")
    assert not calls
    if lost == "handover":
        assert not outlet.manual_armed


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["cancel_before", "cancel_after", "replaced"])
async def test_manual_request_interrupted_at_dispatch(hass, monkeypatch, change):
    import asyncio

    outlet, _ = await tagged_outlet(hass)
    from custom_components.chargeutils.lib.home_assistant import Handoff
    from custom_components.chargeutils.lib.model import Action

    outlet.set_manual_armed(True)
    adapter = outlet.adapter

    async def interrupt(context, **kwargs):
        if change == "cancel_before":
            raise asyncio.CancelledError
        kwargs["on_send"](adapter.read(), None, outlet._clock())
        assert outlet._window is not None
        if change == "cancel_after":
            raise asyncio.CancelledError
        outlet._invalidate_window()
        outlet._last_dispatch = None
        return Handoff.HA_COMPLETED

    monkeypatch.setattr(adapter, "dispatch", interrupt)
    if change == "replaced":
        result = await outlet.async_request_switch(Action.START)
        assert result.state == "context_changed"
        assert outlet.last_record is not result
    else:
        with pytest.raises(asyncio.CancelledError):
            await outlet.async_request_switch(Action.START)
    assert outlet._window is None
    assert outlet._cancel_expiry is None


@pytest.mark.parametrize(
    "change",
    [
        {"session_min_w": 0},
        {"session_max_w": 0},
        {"session_min_w": 8001},
        {"profile_type": "A"},
        {"charge_control": None},
    ],
)
async def test_invalid_session_watt_options(hass, change):
    # Start without a saved switch that HA could reinsert as a form default.
    outlet, _ = await tagged_outlet(hass)
    hass.config_entries.async_update_entry(outlet.entry, options={})
    await hass.async_block_till_done()
    entry = outlet.entry
    flow = hass.config_entries.options
    form = await flow.async_init(entry.entry_id)
    values = {
        "manual_enabled": True,
        "manual_guard": "input_boolean.handover",
        "charge_control": "switch.control",
        "profile_type": "W",
        "session_min_w": 1200,
        "session_max_w": 8000,
        **change,
    }
    result = await flow.async_configure(
        form["flow_id"],
        {key: value for key, value in values.items() if value is not None},
    )
    assert result["errors"] == {"base": "invalid_session_watts"}
    assert "session_watts" not in entry.options
    assert entry.runtime_data.session_watts is None


async def test_inconsistent_saved_watt_profile(hass):
    outlet, _ = await tagged_outlet(hass)
    saved = MockConfigEntry(
        domain="chargeutils",
        data=dict(outlet.entry.data),
        options={
            **outlet.entry.options,
            "profile_type": "A",
            "session_watts": {"min": 1200, "max": 8000},
        },
    )
    with pytest.raises(ValueError, match="Invalid OCPP session watt configuration"):
        type(outlet)(hass, saved)


@pytest.mark.parametrize("first_setup", [True, False])
async def test_watt_bounds_survive_guard_correction(hass, first_setup):
    outlet, _ = await tagged_outlet(
        hass, options={"profile_type": "W", "session_min_w": 900, "session_max_w": 9000}
    )
    if first_setup:
        hass.config_entries.async_update_entry(outlet.entry, options={})
        await hass.async_block_till_done()
    flow = hass.config_entries.options
    form = await flow.async_init(outlet.entry.entry_id)
    values = {
        "manual_enabled": True,
        "charge_control": "switch.control",
        "profile_type": "W",
        "session_min_w": 1200,
        "session_max_w": 8000,
    }
    retry = await flow.async_configure(form["flow_id"], values)
    assert retry["errors"] == {"manual_guard": "missing_guard"}
    assert "session_watts" not in retry["data_schema"].schema
    defaults = retry["data_schema"]({})
    assert {key: defaults.get(key) for key in values} == values
    result = await flow.async_configure(
        retry["flow_id"], {"manual_guard": "input_boolean.handover"}
    )
    assert result["type"] == "create_entry"
    await hass.async_block_till_done()
    assert outlet.entry.options["session_watts"] == {"min": 1200, "max": 8000}


async def activity_entry(hass, device="Garage", suffix="", status="Occupied"):
    unit = {"unit_of_measurement": "W"}
    add_sources(
        hass,
        "ocpp",
        device,
        [
            ("sensor.status" + suffix, status, {}),
            ("sensor.power" + suffix, "0", unit),
            ("sensor.export" + suffix, "0", unit),
        ],
    )
    form = await begin(hass, "ocpp")
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {"status": "sensor.status" + suffix}
    )
    await hass.async_block_till_done()
    return result["result"]


async def test_independent_outlet_activity(hass):
    from datetime import UTC, datetime, timedelta

    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    first = await activity_entry(hass)
    second = await activity_entry(hass, "Carport", "_b")
    assert view(hass, first)["charging_activity"] == "unknown"
    unit = {"unit_of_measurement": "kW", "measured_at": datetime.now(UTC).isoformat()}
    hass.states.async_set("sensor.power", "0", unit)
    hass.states.async_set("sensor.export", "0", unit)
    await hass.async_block_till_done()
    assert view(hass, first)["charging_activity"] == "idle"
    hass.states.async_set("sensor.power", "1.5", unit)
    hass.states.async_set("sensor.export_b", "0.5", unit)
    await hass.async_block_till_done()
    assert view(hass, first)["charging_activity"] == "charging"
    assert view(hass, second)["charging_activity"] == "discharging"
    assert not second.runtime_data.manual_armed
    assert second.runtime_data.data.snapshot.capabilities.actions == frozenset()
    hass.states.async_set("sensor.export", "1", unit)
    await hass.async_block_till_done()
    assert view(hass, first)["charging_activity"] == "unknown"
    assert view(hass, second)["charging_activity"] == "discharging"
    later = datetime.now(UTC) + timedelta(seconds=62)
    first.runtime_data._clock = second.runtime_data._clock = lambda: later
    async_fire_time_changed(hass, later)
    await hass.async_block_till_done()
    assert view(hass, second)["charging_activity"] == "unknown"
    assert await hass.config_entries.async_unload(first.entry_id)
    assert await hass.config_entries.async_unload(second.entry_id)


@pytest.mark.parametrize(
    ("value", "attrs"),
    [
        ("unknown", {}),
        ("unavailable", {}),
        ("-1", {}),
        ("bad", {}),
        ("NaN", {}),
        ("1", {"unit_of_measurement": "A"}),
        ("1", {"restored": True}),
        ("1", {"source_timestamp": "invalid"}),
        ("1", {"source_timestamp": "2026-01-01"}),
        ("1", {"source_timestamp": "2020-01-01T00:00:00Z"}),
        ("1", {"source_timestamp": "2099-01-01T00:00:00Z"}),
    ],
)
async def test_invalid_export_evidence(hass, value, attrs):
    from datetime import UTC, datetime

    entry = await activity_entry(hass)
    sample = {
        "unit_of_measurement": "W",
        "source_timestamp": datetime.now(UTC).isoformat(),
        **attrs,
    }
    hass.states.async_set("sensor.export", value, sample)
    await hass.async_block_till_done()
    assert view(hass, entry)["charging_activity"] == "unknown"


async def test_activity_never_carries_over_a_status_change(hass):
    from datetime import UTC, datetime

    entry = await activity_entry(hass)
    unit = {"unit_of_measurement": "W", "measured_at": datetime.now(UTC).isoformat()}
    hass.states.async_set("sensor.export", "10", unit)
    await hass.async_block_till_done()
    assert view(hass, entry)["charging_activity"] == "discharging"
    hass.states.async_set("sensor.status", "Available")
    hass.states.async_set("sensor.status", "Occupied")
    await hass.async_block_till_done()
    assert view(hass, entry)["charging_activity"] == "unknown"
    hass.states.async_set("sensor.status", "unavailable")
    await hass.async_block_till_done()
    assert view(hass, entry)["charging_activity"] == "unavailable"


@pytest.mark.parametrize(
    ("status", "import_w", "export_w", "expected"),
    [
        ("Preparing", "0", "0", "unknown"),
        ("Charging", "0", "0", "unknown"),
        ("Charging", "0", "2", "unknown"),
        ("SuspendedEV", "100", "0", "unknown"),
        ("Available", "0", "50", "unknown"),
        ("Occupied", "0", "0.1", "discharging"),
        ("Occupied", "0", "0", "idle"),
        ("Occupied", "2", "0", "charging"),
        ("Occupied", "2", "2", "unknown"),
    ],
)
async def test_flow_evidence(hass, status, import_w, export_w, expected):
    from datetime import UTC, datetime

    entry = await activity_entry(hass, status=status)
    attrs = {
        "source_timestamp": datetime.now(UTC).isoformat(),
        "unit_of_measurement": "W",
    }
    hass.states.async_set("sensor.power", import_w, attrs)
    hass.states.async_set("sensor.export", export_w, attrs)
    await hass.async_block_till_done()
    assert view(hass, entry)["charging_activity"] == expected


async def test_disconnected_activity_recovers_without_meter_update(hass):
    from datetime import UTC, datetime, timedelta

    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    entry = await activity_entry(hass, status="Charging")
    unit = {"unit_of_measurement": "W", "measured_at": datetime.now(UTC).isoformat()}
    hass.states.async_set("sensor.power", "7000", unit)
    await hass.async_block_till_done()
    assert view(hass, entry)["charging_activity"] == "charging"
    hass.states.async_set("sensor.status", "Available")
    await hass.async_block_till_done()
    assert view(hass, entry)["charging_activity"] == "idle"
    unit = {"unit_of_measurement": "W", "measured_at": datetime.now(UTC).isoformat()}
    hass.states.async_set("sensor.power", "5000", unit)
    await hass.async_block_till_done()
    assert view(hass, entry)["charging_activity"] == "unknown"
    later = datetime.now(UTC) + timedelta(seconds=62)
    entry.runtime_data._clock = lambda: later
    async_fire_time_changed(hass, later)
    await hass.async_block_till_done()
    assert view(hass, entry)["charging_activity"] == "idle"
