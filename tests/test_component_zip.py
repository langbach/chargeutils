"""Offline tests of the built HA component ZIP with fake HA objects.

Tests both OCPP and Matter adapters, per-outlet opt-in manual control,
hand-over guard enforcement, Watt-only enforcement, visible request results,
disabling, reload and simulated restart, without Home Assistant installed.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import sys
import types
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Any
from zipfile import ZipFile

import pytest

from scripts.build_component import build

# ---------------------------------------------------------------------------
# Minimal offline fake Home Assistant & probatio shims (no real HA required)
# ---------------------------------------------------------------------------


class FakeHomeAssistantError(Exception):
    """Stand in for homeassistant.exceptions.HomeAssistantError."""


@dataclass
class FakeState:
    state: str
    attributes: dict[str, Any] = field(default_factory=dict)
    last_changed: datetime = field(default_factory=lambda: datetime.now(UTC))
    last_updated: datetime | None = None


@dataclass
class FakeRegistryEntry:
    id: str
    entity_id: str
    domain: str
    platform: str
    unique_id: str
    device_id: str | None = None
    original_name: str | None = None
    translation_key: str | None = None
    device_class: str | None = None
    original_device_class: str | None = None
    disabled: bool = False


@dataclass
class FakeDevice:
    id: str
    name: str
    name_by_user: str | None = None


class FakeEntityRegistry:
    def __init__(self) -> None:
        self.entities: dict[str, FakeRegistryEntry] = {}

    def add(self, item: FakeRegistryEntry) -> FakeRegistryEntry:
        self.entities[item.id] = item
        return item

    def async_get(self, key: str) -> FakeRegistryEntry | None:
        if key in self.entities:
            return self.entities[key]
        for item in self.entities.values():
            if item.entity_id == key:
                return item
        return None


class FakeDeviceRegistry:
    def __init__(self) -> None:
        self.devices: dict[str, FakeDevice] = {}

    def add(self, dev: FakeDevice) -> FakeDevice:
        self.devices[dev.id] = dev
        return dev

    def async_get(self, device_id: str) -> FakeDevice | None:
        return self.devices.get(device_id)


class FakeBus:
    def __init__(self) -> None:
        self._listeners: dict[str, list[Any]] = {}

    def async_listen(self, event_type: str, listener: Any) -> Any:
        self._listeners.setdefault(event_type, []).append(listener)

        def unsub() -> None:
            if listener in self._listeners.get(event_type, []):
                self._listeners[event_type].remove(listener)

        return unsub

    def fire(self, event_type: str, data: dict[str, Any] | None = None) -> None:
        for listener in list(self._listeners.get(event_type, [])):
            listener(types.SimpleNamespace(event_type=event_type, data=data or {}))


class FakeServices:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.fail = False
        self.gate = asyncio.Event()
        self.gate.set()

    async def async_call(
        self, domain: str, service: str, data: dict[str, Any], *, blocking: bool = False
    ) -> None:
        assert blocking
        self.calls.append((domain, service, dict(data)))
        await self.gate.wait()
        if self.fail:
            raise TimeoutError("simulated HA service timeout")


class FakeStates:
    def __init__(self, bus: FakeBus) -> None:
        self._states: dict[str, FakeState] = {}
        self._bus = bus

    def get(self, entity_id: str) -> FakeState | None:
        return self._states.get(entity_id)

    def require(self, entity_id: str) -> FakeState:
        return self._states[entity_id]

    def set(
        self,
        entity_id: str,
        state: str,
        attributes: dict[str, Any] | None = None,
        *,
        last_changed: datetime | None = None,
        last_updated: datetime | None = None,
        fire: bool = True,
    ) -> None:
        now = datetime.now(UTC)
        old = self.get(entity_id)
        self._states[entity_id] = FakeState(
            state=state,
            attributes=dict(attributes or {}),
            last_changed=last_changed or now,
            last_updated=last_updated,
        )
        if fire:
            self._bus.fire(
                "state_changed",
                {
                    "entity_id": entity_id,
                    "old_state": old,
                    "new_state": self.get(entity_id),
                },
            )

    def remove(self, entity_id: str, *, fire: bool = True) -> None:
        old = self._states.pop(entity_id, None)
        if fire:
            self._bus.fire(
                "state_changed",
                {
                    "entity_id": entity_id,
                    "old_state": old,
                    "new_state": self.get(entity_id),
                },
            )


class FakeConfigEntry:
    def __init__(
        self,
        *,
        entry_id: str,
        unique_id: str,
        title: str,
        data: dict[str, Any],
        options: dict[str, Any] | None = None,
    ) -> None:
        self.entry_id = entry_id
        self.unique_id = unique_id
        self.title = title
        self.data = dict(data)
        self.options = dict(options or {})
        if self.options.get("manual_guard"):
            self.options.setdefault(
                "manual_guard_id", "uid-" + self.options["manual_guard"].split(".")[1]
            )
        self.runtime_data: Any = None
        self._on_unload: list[Any] = []
        self._update_listeners: list[Any] = []

    def async_on_unload(self, func: Any) -> None:
        self._on_unload.append(func)

    def add_update_listener(self, func: Any) -> Any:
        self._update_listeners.append(func)

        def remove() -> None:
            if func in self._update_listeners:
                self._update_listeners.remove(func)

        return remove


class FakeConfigEntries:
    def __init__(self, hass: FakeHomeAssistant) -> None:
        self.hass = hass
        self.entries: dict[str, FakeConfigEntry] = {}
        self.entities_by_entry: dict[str, dict[str, list[Any]]] = {}
        self._component: Any = None

    def register_component(self, component: Any) -> None:
        self._component = component

    async def async_forward_entry_setups(
        self, entry: FakeConfigEntry, platforms: list[str]
    ) -> None:
        bucket = self.entities_by_entry.setdefault(entry.entry_id, {})
        for platform in platforms:
            mod = importlib.import_module(f"custom_components.chargeutils.{platform}")
            added: list[Any] = []

            def add(items: Any, _added: list[Any] = added) -> None:
                for entity in items:
                    entity.hass = self.hass
                    _added.append(entity)

            await mod.async_setup_entry(self.hass, entry, add)
            bucket[str(platform)] = added

    async def async_unload_platforms(
        self, entry: FakeConfigEntry, platforms: list[str]
    ) -> bool:
        for fn in list(entry._on_unload):
            fn()
        entry._on_unload.clear()
        self.entities_by_entry.pop(entry.entry_id, None)
        return True

    async def async_reload(self, entry_id: str) -> bool:
        entry = self.entries[entry_id]
        assert self._component is not None
        await self._component.async_unload_entry(self.hass, entry)
        return bool(await self._component.async_setup_entry(self.hass, entry))


class FakeHomeAssistant:
    timer: tuple[float, Callable[[datetime], None]] | None = None

    def __init__(self) -> None:
        self.saved: dict[str, Any] = {}
        self.bus = FakeBus()
        self.states = FakeStates(self.bus)
        self.services = FakeServices()
        self.entity_registry = FakeEntityRegistry()
        for name in ("manual", "manual_a", "manual_garage", "manual_carport"):
            self.entity_registry.add(
                FakeRegistryEntry(
                    "uid-" + name,
                    "input_boolean." + name,
                    "input_boolean",
                    "input_boolean",
                    name,
                )
            )
        self.device_registry = FakeDeviceRegistry()
        self.config_entries = FakeConfigEntries(self)


def install_fake_ha(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install lightweight fake homeassistant and probatio modules in sys.modules."""
    probatio = types.ModuleType("probatio")

    class _Marker:
        def __init__(
            self, schema: str, default: Any = None, description: Any = None
        ) -> None:
            self.schema = schema
            self.default = default
            self.description = description

        def __hash__(self) -> int:
            return hash(self.schema)

        def __eq__(self, other: object) -> bool:
            if isinstance(other, _Marker):
                return self.schema == other.schema
            return self.schema == other

    class _Schema:
        def __init__(self, schema: dict[Any, Any]) -> None:
            self.schema = schema

    class _In:
        def __init__(self, container: list[Any]) -> None:
            self.container = container

    probatio.Schema = _Schema  # type: ignore[attr-defined]
    probatio.Required = _Marker  # type: ignore[attr-defined]
    probatio.Optional = _Marker  # type: ignore[attr-defined]
    probatio.In = _In  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "probatio", probatio)

    ha = types.ModuleType("homeassistant")
    const = types.ModuleType("homeassistant.const")
    core = types.ModuleType("homeassistant.core")
    config_entries = types.ModuleType("homeassistant.config_entries")
    exceptions = types.ModuleType("homeassistant.exceptions")
    exceptions.HomeAssistantError = FakeHomeAssistantError  # type: ignore[attr-defined]
    helpers = types.ModuleType("homeassistant.helpers")
    er = types.ModuleType("homeassistant.helpers.entity_registry")
    dr = types.ModuleType("homeassistant.helpers.device_registry")
    event_mod = types.ModuleType("homeassistant.helpers.event")
    selector = types.ModuleType("homeassistant.helpers.selector")
    storage = types.ModuleType("homeassistant.helpers.storage")

    class Store:
        def __init__(
            self, hass: FakeHomeAssistant, version: int, key: str, *, private: bool
        ):
            self.files = hass.saved
            self.key = key

        async def async_load(self) -> Any:
            return self.files.get(self.key)

        async def async_save(self, data: Any) -> None:
            self.files[self.key] = data

        def async_delay_save(self, fn: Any, delay: int) -> None:
            self.files[self.key] = fn()

        async def async_remove(self) -> None:
            self.files.pop(self.key, None)

    storage.Store = Store  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.storage", storage)
    coord_mod = types.ModuleType("homeassistant.helpers.update_coordinator")
    components = types.ModuleType("homeassistant.components")
    sensor_mod = types.ModuleType("homeassistant.components.sensor")
    bs_mod = types.ModuleType("homeassistant.components.binary_sensor")
    switch_mod = types.ModuleType("homeassistant.components.switch")
    button_mod = types.ModuleType("homeassistant.components.button")
    number_mod = types.ModuleType("homeassistant.components.number")

    class Platform(StrEnum):
        BINARY_SENSOR = "binary_sensor"
        SENSOR = "sensor"
        SWITCH = "switch"
        BUTTON = "button"
        NUMBER = "number"

    class UnitOfPower(StrEnum):
        WATT = "W"

    class UnitOfElectricCurrent(StrEnum):
        AMPERE = "A"

    const.STATE_UNAVAILABLE = "unavailable"  # type: ignore[attr-defined]
    const.Platform = Platform  # type: ignore[attr-defined]
    const.UnitOfPower = UnitOfPower  # type: ignore[attr-defined]
    const.UnitOfElectricCurrent = UnitOfElectricCurrent  # type: ignore[attr-defined]

    core.callback = lambda fn: fn  # type: ignore[attr-defined]

    class _BaseFlow:
        domain: str | None
        hass: FakeHomeAssistant
        config_entry: FakeConfigEntry

        def __init_subclass__(cls, domain: str | None = None, **kwargs: Any) -> None:
            cls.domain = domain

        def async_show_menu(
            self, *, step_id: str, menu_options: list[str]
        ) -> dict[str, Any]:
            return {"type": "menu", "step_id": step_id, "menu_options": menu_options}

        def async_show_form(
            self,
            *,
            step_id: str,
            data_schema: Any,
            errors: dict[str, str] | None = None,
            description_placeholders: dict[str, str] | None = None,
        ) -> dict[str, Any]:
            return {
                "type": "form",
                "step_id": step_id,
                "data_schema": data_schema,
                "errors": errors or {},
                "description_placeholders": description_placeholders or {},
            }

        def async_abort(self, *, reason: str) -> dict[str, Any]:
            return {"type": "abort", "reason": reason}

        def async_create_entry(
            self, *, title: str, data: dict[str, Any]
        ) -> dict[str, Any]:
            return {"type": "create_entry", "title": title, "data": data}

        async def async_set_unique_id(self, uid: str) -> None:
            self._unique_id = uid

        def _abort_if_unique_id_configured(self) -> None:
            return None

    config_entries.ConfigFlow = _BaseFlow  # type: ignore[attr-defined]
    config_entries.OptionsFlow = _BaseFlow  # type: ignore[attr-defined]

    er.EVENT_ENTITY_REGISTRY_UPDATED = "entity_registry_updated"  # type: ignore[attr-defined]
    er.async_get = lambda hass: hass.entity_registry  # type: ignore[attr-defined]
    er.async_entries_for_device = (  # type: ignore[attr-defined]
        lambda registry, device_id: [
            item for item in registry.entities.values() if item.device_id == device_id
        ]
    )

    dr.async_get = lambda hass: hass.device_registry  # type: ignore[attr-defined]

    @dataclass
    class DeviceInfo:
        identifiers: set[tuple[str, str]]
        name: str

    dr.DeviceInfo = DeviceInfo  # type: ignore[attr-defined]

    def async_track_state_change_event(
        hass: FakeHomeAssistant, entity_ids: list[str], action: Any
    ) -> Any:
        wanted = set(entity_ids)

        def on_event(ev: Any) -> None:
            if ev.data.get("entity_id") in wanted:
                action(ev)

        return hass.bus.async_listen("state_changed", on_event)

    def async_call_later(
        hass: FakeHomeAssistant, delay: float, callback: Callable[[datetime], None]
    ) -> Callable[[], None]:
        hass.timer = (delay, callback)
        return lambda: setattr(hass, "timer", None)

    monkeypatch.setattr(event_mod, "async_call_later", async_call_later, raising=False)
    event_mod.async_track_state_change_event = async_track_state_change_event  # type: ignore[attr-defined]

    @dataclass
    class EntitySelectorConfig:
        domain: str | list[str] | None = None
        integration: str | None = None
        include_entities: list[str] | None = None

    class EntitySelector:
        def __init__(self, config: EntitySelectorConfig) -> None:
            self.config = config

    @dataclass
    class SelectSelectorConfig:
        options: list[dict[str, str]]

    class SelectSelector:
        def __init__(self, config: SelectSelectorConfig) -> None:
            self.config = config

    selector.SelectOptionDict = dict  # type: ignore[attr-defined]
    selector.SelectSelector = SelectSelector  # type: ignore[attr-defined]
    selector.SelectSelectorConfig = SelectSelectorConfig  # type: ignore[attr-defined]
    selector.EntitySelector = EntitySelector  # type: ignore[attr-defined]
    selector.EntitySelectorConfig = EntitySelectorConfig  # type: ignore[attr-defined]

    class DataUpdateCoordinator:
        def __init__(
            self, hass: FakeHomeAssistant, logger: Any, *, name: str, config_entry: Any
        ) -> None:
            self.hass = hass
            self.logger = logger
            self.name = name
            self.config_entry = config_entry
            self.data: Any = None
            self.listeners: list[Callable[[], None]] = []

        def async_add_listener(
            self, listener: Callable[[], None]
        ) -> Callable[[], None]:
            self.listeners.append(listener)
            return lambda: self.listeners.remove(listener)

        def async_set_updated_data(self, data: Any) -> None:
            self.data = data
            for listener in list(self.listeners):
                listener()

    class CoordinatorEntity:
        def __init__(self, coordinator: DataUpdateCoordinator) -> None:
            self.coordinator = coordinator
            self.hass = coordinator.hass

        @property
        def translation_key(self) -> str:
            return str(self._attr_translation_key)  # type: ignore[attr-defined]

    coord_mod.DataUpdateCoordinator = DataUpdateCoordinator  # type: ignore[attr-defined]
    coord_mod.CoordinatorEntity = CoordinatorEntity  # type: ignore[attr-defined]

    class SensorDeviceClass(StrEnum):
        ENUM = "enum"
        POWER = "power"
        CURRENT = "current"

    class NumberDeviceClass(StrEnum):
        POWER = "power"
        CURRENT = "current"

    class NumberMode(StrEnum):
        BOX = "box"

    class _EntityBase:
        pass

    sensor_mod.SensorDeviceClass = SensorDeviceClass  # type: ignore[attr-defined]
    sensor_mod.SensorEntity = _EntityBase  # type: ignore[attr-defined]
    bs_mod.BinarySensorEntity = _EntityBase  # type: ignore[attr-defined]
    switch_mod.SwitchEntity = _EntityBase  # type: ignore[attr-defined]
    button_mod.ButtonEntity = _EntityBase  # type: ignore[attr-defined]
    number_mod.NumberDeviceClass = NumberDeviceClass  # type: ignore[attr-defined]
    number_mod.NumberEntity = _EntityBase  # type: ignore[attr-defined]
    number_mod.NumberMode = NumberMode  # type: ignore[attr-defined]

    for name, mod in [
        ("homeassistant", ha),
        ("homeassistant.const", const),
        ("homeassistant.core", core),
        ("homeassistant.config_entries", config_entries),
        ("homeassistant.exceptions", exceptions),
        ("homeassistant.helpers", helpers),
        ("homeassistant.helpers.entity_registry", er),
        ("homeassistant.helpers.device_registry", dr),
        ("homeassistant.helpers.event", event_mod),
        ("homeassistant.helpers.selector", selector),
        ("homeassistant.helpers.update_coordinator", coord_mod),
        ("homeassistant.components", components),
        ("homeassistant.components.sensor", sensor_mod),
        ("homeassistant.components.binary_sensor", bs_mod),
        ("homeassistant.components.switch", switch_mod),
        ("homeassistant.components.button", button_mod),
        ("homeassistant.components.number", number_mod),
    ]:
        monkeypatch.setitem(sys.modules, name, mod)


@pytest.fixture
def built_component(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Any]:
    """Build the real distribution ZIP, extract it, and import from the extracted ZIP."""
    archive = tmp_path / "chargeutils-ha.zip"
    build(archive)
    extract_dir = tmp_path / "extracted"
    with ZipFile(archive) as zf:
        zf.extractall(extract_dir)
    install_fake_ha(monkeypatch)
    for mod_name in list(sys.modules):
        if mod_name == "custom_components" or mod_name.startswith("custom_components."):
            monkeypatch.delitem(sys.modules, mod_name, raising=False)
    monkeypatch.syspath_prepend(str(extract_dir))
    importlib.invalidate_caches()
    component = importlib.import_module("custom_components.chargeutils")
    assert component.__file__ is not None
    assert Path(component.__file__).resolve().is_relative_to(extract_dir.resolve())
    return archive, component


def _nested_keys(obj: Any, prefix: str = "") -> set[str]:
    keys: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            path = f"{prefix}.{k}" if prefix else k
            keys.add(path)
            keys.update(_nested_keys(v, path))
    return keys


def _setup_ocpp_device(
    hass: FakeHomeAssistant, device_id: str = "dev_garage"
) -> dict[str, FakeRegistryEntry]:
    hass.device_registry.add(FakeDevice(id=device_id, name="Garage"))
    entries = {
        "status": hass.entity_registry.add(
            FakeRegistryEntry(
                id=f"{device_id}_status",
                entity_id=f"sensor.{device_id}_status",
                domain="sensor",
                platform="ocpp",
                unique_id=f"ocpp.{device_id}.conn1.status_connector.sensor",
                device_id=device_id,
                original_name="Connector 1",
            )
        ),
        "session_current": hass.entity_registry.add(
            FakeRegistryEntry(
                id=f"{device_id}_session_current",
                entity_id=f"number.{device_id}_session_current",
                domain="number",
                platform="ocpp",
                unique_id=f"number.ocpp.{device_id}.conn1.session_current_limit",
                device_id=device_id,
            )
        ),
        "session_power": hass.entity_registry.add(
            FakeRegistryEntry(
                id=f"{device_id}_session_power",
                entity_id=f"number.{device_id}_session_power",
                domain="number",
                platform="ocpp",
                unique_id=f"number.ocpp.{device_id}.conn1.session_power_limit",
                device_id=device_id,
            )
        ),
        "maximum_current": hass.entity_registry.add(
            FakeRegistryEntry(
                id=f"{device_id}_max",
                entity_id=f"number.{device_id}_maximum_current",
                domain="number",
                platform="ocpp",
                unique_id=f"number.ocpp.{device_id}.maximum_current",
                device_id=device_id,
            )
        ),
        "charge_control": hass.entity_registry.add(
            FakeRegistryEntry(
                id=f"{device_id}_ctrl",
                entity_id=f"switch.{device_id}_charge_control",
                domain="switch",
                platform="ocpp",
                unique_id=f"switch.ocpp.{device_id}.conn1.charge_control",
                device_id=device_id,
            )
        ),
        "availability": hass.entity_registry.add(
            FakeRegistryEntry(
                id=f"{device_id}_avail",
                entity_id=f"switch.{device_id}_availability",
                domain="switch",
                platform="ocpp",
                unique_id=f"switch.ocpp.{device_id}.conn1.availability",
                device_id=device_id,
            )
        ),
        "power": hass.entity_registry.add(
            FakeRegistryEntry(
                id=f"{device_id}_power",
                entity_id=f"sensor.{device_id}_power",
                domain="sensor",
                platform="ocpp",
                unique_id=f"ocpp.{device_id}.conn1.power_active_import.sensor",
                device_id=device_id,
            )
        ),
    }
    old = datetime.now(UTC) - timedelta(seconds=60)
    hass.states.set(
        entries["status"].entity_id, "Charging", last_changed=old, fire=False
    )
    hass.states.set(
        entries["charge_control"].entity_id, "on", last_changed=old, fire=False
    )
    hass.states.set(
        entries["session_current"].entity_id,
        "16",
        {
            "unit_of_measurement": "A",
            "min": 6,
            "max": 16,
            "step": 1,
            "confirmed_current": 16,
            "transaction_id": 42,
            "charger_generation": 3,
        },
        last_changed=old,
        fire=False,
    )
    hass.states.set(
        entries["session_power"].entity_id,
        "11040",
        {
            "unit_of_measurement": "W",
            "min": 4140,
            "max": 11040,
            "step": 1,
            "confirmed_power": 11040,
            "transaction_id": 42,
            "charger_generation": 3,
            "charging_profile_purpose": "TxProfile",
        },
        last_changed=old,
        fire=False,
    )
    hass.states.set(
        entries["power"].entity_id,
        "11000",
        {"unit_of_measurement": "W"},
        last_changed=old,
        fire=False,
    )
    return entries


def _setup_matter_device(
    hass: FakeHomeAssistant, device_id: str = "dev_carport"
) -> dict[str, FakeRegistryEntry]:
    hass.device_registry.add(FakeDevice(id=device_id, name="Carport"))
    entries = {
        "plug": hass.entity_registry.add(
            FakeRegistryEntry(
                id=f"{device_id}_plug",
                entity_id=f"binary_sensor.{device_id}_plug",
                domain="binary_sensor",
                platform="matter",
                unique_id="plug",
                device_id=device_id,
                translation_key="evse_plug_state",
                original_name="Outlet 1",
            )
        ),
        "supply": hass.entity_registry.add(
            FakeRegistryEntry(
                id=f"{device_id}_supply",
                entity_id=f"binary_sensor.{device_id}_supply",
                domain="binary_sensor",
                platform="matter",
                unique_id="supply",
                device_id=device_id,
                translation_key="evse_supply_state",
            )
        ),
        "charging": hass.entity_registry.add(
            FakeRegistryEntry(
                id=f"{device_id}_charging",
                entity_id=f"binary_sensor.{device_id}_charging",
                domain="binary_sensor",
                platform="matter",
                unique_id="charging",
                device_id=device_id,
                translation_key="evse_charging_status",
            )
        ),
        "current_limit": hass.entity_registry.add(
            FakeRegistryEntry(
                id=f"{device_id}_current",
                entity_id=f"number.{device_id}_current",
                domain="number",
                platform="matter",
                unique_id="current_limit",
                device_id=device_id,
                translation_key="evse_user_max_charge_current",
            )
        ),
        "charge_control": hass.entity_registry.add(
            FakeRegistryEntry(
                id=f"{device_id}_ctrl",
                entity_id=f"switch.{device_id}_charge_control",
                domain="switch",
                platform="matter",
                unique_id="charge_control",
                device_id=device_id,
                translation_key="evse_charging_switch",
            )
        ),
    }
    old = datetime.now(UTC) - timedelta(seconds=60)
    hass.states.set(entries["plug"].entity_id, "on", last_changed=old, fire=False)
    hass.states.set(entries["supply"].entity_id, "on", last_changed=old, fire=False)
    hass.states.set(entries["charging"].entity_id, "on", last_changed=old, fire=False)
    hass.states.set(
        entries["charge_control"].entity_id, "on", last_changed=old, fire=False
    )
    hass.states.set(
        entries["current_limit"].entity_id,
        "12",
        {"unit_of_measurement": "A", "min": 6, "max": 16, "step": 1},
        last_changed=old,
        fire=False,
    )
    return entries


def _all_entities(hass: FakeHomeAssistant, entry: FakeConfigEntry) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for items in hass.config_entries.entities_by_entry.get(entry.entry_id, {}).values():
        for entity in items:
            out[entity.translation_key] = entity
    return out


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_zip_contents_and_danish_translations(
    built_component: tuple[Path, Any],
) -> None:
    archive, _ = built_component
    with ZipFile(archive) as zf:
        names = set(zf.namelist())
        expected = {
            "custom_components/chargeutils/__init__.py",
            "custom_components/chargeutils/binary_sensor.py",
            "custom_components/chargeutils/button.py",
            "custom_components/chargeutils/config_flow.py",
            "custom_components/chargeutils/manifest.json",
            "custom_components/chargeutils/number.py",
            "custom_components/chargeutils/sensor.py",
            "custom_components/chargeutils/lib/sources.py",
            "custom_components/chargeutils/switch.py",
            "custom_components/chargeutils/translations/da.json",
            "custom_components/chargeutils/translations/en.json",
            "custom_components/chargeutils/lib/__init__.py",
            "custom_components/chargeutils/lib/home_assistant.py",
            "custom_components/chargeutils/lib/model.py",
            "custom_components/chargeutils/lib/verify.py",
            "custom_components/chargeutils/LICENSE",
        }
        assert expected <= names
        en = json.loads(zf.read("custom_components/chargeutils/translations/en.json"))
        da = json.loads(zf.read("custom_components/chargeutils/translations/da.json"))
        assert _nested_keys(en) == _nested_keys(da)
        assert "options" in da and "switch" in da["entity"] and "button" in da["entity"]
        assert "number" in da["entity"] and "last_request" in da["entity"]["sensor"]


def test_fresh_install_is_read_only_for_both_adapters(
    built_component: tuple[Path, Any],
) -> None:
    _, component = built_component
    config_flow_mod = importlib.import_module(
        "custom_components.chargeutils.config_flow"
    )
    hass = FakeHomeAssistant()
    hass.config_entries.register_component(component)
    ocpp_ents = _setup_ocpp_device(hass)
    matter_ents = _setup_matter_device(hass)

    async def run() -> None:
        # OCPP config flow creates a strictly read-only entry.
        flow = config_flow_mod.ChargeutilsFlow()
        flow.hass = hass
        res = await flow.async_step_ocpp({"status": ocpp_ents["status"].entity_id})
        assert res["type"] == "create_entry"
        assert res["data"]["sources"] == {
            role: ocpp_ents[role].id for role in ("status", "power", "session_current")
        }
        ocpp_entry = FakeConfigEntry(
            entry_id="e-ocpp",
            unique_id=ocpp_ents["status"].id,
            title=res["title"],
            data=res["data"],
        )
        hass.config_entries.entries[ocpp_entry.entry_id] = ocpp_entry
        assert await component.async_setup_entry(hass, ocpp_entry)
        entities = _all_entities(hass, ocpp_entry)
        assert set(entities) == {
            "connected",
            "charging_activity",
            "charging",
            "power",
            "current_limit",
        }
        assert not ocpp_entry.runtime_data.manual_configured
        assert not ocpp_entry.runtime_data.manual_armed
        assert not ocpp_entry.runtime_data.adapter.allow_manual

        # Matter config flow also creates a strictly read-only entry.
        mflow = config_flow_mod.ChargeutilsFlow()
        mflow.hass = hass
        mres = await mflow.async_step_matter({"plug": matter_ents["plug"].entity_id})
        assert mres["type"] == "create_entry"
        assert mres["data"]["sources"] == {
            role: matter_ents[role].id
            for role in ("plug", "supply", "charging", "current_limit")
        }
        matter_entry = FakeConfigEntry(
            entry_id="e-matter",
            unique_id=matter_ents["plug"].id,
            title=mres["title"],
            data=mres["data"],
        )
        hass.config_entries.entries[matter_entry.entry_id] = matter_entry
        assert await component.async_setup_entry(hass, matter_entry)
        mentities = _all_entities(hass, matter_entry)
        assert set(mentities) == {
            "connected",
            "charging_activity",
            "charging",
            "enabled",
            "current_limit",
        }
        assert not matter_entry.runtime_data.manual_configured
        assert not matter_entry.runtime_data.adapter.allow_manual
        assert not hass.services.calls

    asyncio.run(run())


def test_options_flow_validation_and_per_outlet_isolation(
    built_component: tuple[Path, Any],
) -> None:
    _, component = built_component
    config_flow_mod = importlib.import_module(
        "custom_components.chargeutils.config_flow"
    )
    hass = FakeHomeAssistant()
    hass.config_entries.register_component(component)
    ents_a = _setup_ocpp_device(hass, "dev_a")
    ents_b = _setup_ocpp_device(hass, "dev_b")

    entry_a = FakeConfigEntry(
        entry_id="ea",
        unique_id=ents_a["status"].id,
        title="Garage A",
        data={
            "backend": "ocpp",
            "device": "dev_a",
            "sources": {
                "status": ents_a["status"].id,
                "session_current": ents_a["session_current"].id,
                "power": ents_a["power"].id,
            },
        },
    )
    entry_b = FakeConfigEntry(
        entry_id="eb",
        unique_id=ents_b["status"].id,
        title="Garage B",
        data={
            "backend": "ocpp",
            "device": "dev_b",
            "sources": {"status": ents_b["status"].id},
        },
    )
    hass.config_entries.entries["ea"] = entry_a
    hass.config_entries.entries["eb"] = entry_b

    async def run() -> None:
        opt = config_flow_mod.ChargeutilsFlow.async_get_options_flow(entry_a)
        opt.hass = hass
        opt.config_entry = entry_a

        # Initial form excludes station maximum and availability switch.
        form = await opt.async_step_init(None)
        schema = form["data_schema"].schema
        assert schema["charge_control"].config.include_entities == [
            ents_a["charge_control"].entity_id
        ]
        assert schema["session_power"].config.include_entities == [
            ents_a["session_power"].entity_id
        ]
        assert (
            ents_a["maximum_current"].entity_id
            not in schema["session_power"].config.include_entities
        )
        assert (
            ents_a["availability"].entity_id
            not in schema["charge_control"].config.include_entities
        )

        # Missing guard refused.
        err = await opt.async_step_init({"manual_enabled": True, "manual_guard": ""})
        assert err["errors"]["manual_guard"] == "missing_guard"

        # Invalid guard domain refused.
        err2 = await opt.async_step_init(
            {"manual_enabled": True, "manual_guard": "sensor.not_boolean"}
        )
        assert err2["errors"]["manual_guard"] == "invalid_guard"

        # Using charge_control itself as guard is refused.
        err3 = await opt.async_step_init(
            {
                "manual_enabled": True,
                "manual_guard": ents_a["charge_control"].entity_id,
                "charge_control": ents_a["charge_control"].entity_id,
            }
        )
        assert err3["errors"]["manual_guard"] == "invalid_guard"

        # Valid opt-in for outlet A ONLY.
        ok = await opt.async_step_init(
            {
                "manual_enabled": True,
                "manual_guard": "input_boolean.manual_a",
                "charge_control": ents_a["charge_control"].entity_id,
                "session_power": ents_a["session_power"].entity_id,
                "profile_type": "W",
                "phases": "3",
            }
        )
        assert ok["type"] == "create_entry"
        entry_a.options = ok["data"]

        await component.async_setup_entry(hass, entry_a)
        await component.async_setup_entry(hass, entry_b)

        # Outlet A has manual controls (and NO current_limit_request because W-only!).
        a_ents = _all_entities(hass, entry_a)
        assert "manual_control" in a_ents
        assert "start_charging" in a_ents and "stop_charging" in a_ents
        assert "power_limit_request" in a_ents
        assert "current_limit_request" not in a_ents
        assert "last_request" in a_ents
        assert a_ents["manual_control"].is_on is False

        # Outlet B stays strictly read-only.
        b_ents = _all_entities(hass, entry_b)
        assert set(b_ents) == {"connected", "charging_activity", "charging"}
        assert not entry_b.runtime_data.manual_configured
        assert not hass.services.calls

    asyncio.run(run())


def test_ocpp_watt_manual_control_lifecycle_disabling_reload_and_restart(
    built_component: tuple[Path, Any],
) -> None:
    _, component = built_component
    hass = FakeHomeAssistant()
    hass.config_entries.register_component(component)
    ents = _setup_ocpp_device(hass, "garage")
    entry = FakeConfigEntry(
        entry_id="e1",
        unique_id=ents["status"].id,
        title="Garage · Connector 1",
        data={
            "backend": "ocpp",
            "device": "garage",
            "sources": {
                "status": ents["status"].id,
                "session_current": ents["session_current"].id,
                "power": ents["power"].id,
            },
        },
        options={
            "manual_enabled": True,
            "manual_guard": "input_boolean.manual_garage",
            "control_sources": {
                "charge_control": ents["charge_control"].id,
                "session_power": ents["session_power"].id,
            },
            "profile_type": "W",
            "phases": 3,
        },
    )
    hass.config_entries.entries["e1"] = entry

    async def run() -> None:
        await component.async_setup_entry(hass, entry)
        e = _all_entities(hass, entry)

        # 1. Starts disarmed: zero service calls even when guard is on.
        hass.states.set("input_boolean.manual_garage", "on")
        assert e["manual_control"].is_on is False
        with pytest.raises(FakeHomeAssistantError, match="manual_disabled"):
            await e["power_limit_request"].async_set_native_value(7000.0)
        assert not hass.services.calls
        assert e["last_request"].native_value == "not_sent"
        assert e["last_request"].extra_state_attributes["reason"] == "manual_disabled"

        # 2. Arm manual control, then test missing/off/unknown/unavailable guard -> zero calls.
        await e["manual_control"].async_turn_on()
        assert e["manual_control"].is_on is True
        for bad_guard in (None, "off", "unknown", "unavailable"):
            if bad_guard is None:
                hass.states.remove("input_boolean.manual_garage")
            else:
                hass.states.set("input_boolean.manual_garage", bad_guard)
            with pytest.raises(FakeHomeAssistantError, match="guard_not_on"):
                await e["stop_charging"].async_press()
            with pytest.raises(FakeHomeAssistantError, match="guard_not_on"):
                await e["power_limit_request"].async_set_native_value(7000.0)
            assert not hass.services.calls
            assert e["last_request"].native_value == "not_sent"
            assert e["last_request"].extra_state_attributes["reason"] == "guard_not_on"

        # 3. Hand-over ON: W-only path sends 6900 W for 7000 W ceiling, blocks A.
        hass.states.set("input_boolean.manual_garage", "on")
        assert not e["manual_control"].is_on
        await e["manual_control"].async_turn_on()
        cur_refused = await entry.runtime_data.async_request_current(10000)
        assert cur_refused.state == "not_sent"
        assert cur_refused.reason == "watt_only_profile"
        assert not hass.services.calls

        await e["power_limit_request"].async_set_native_value(7000.0)
        assert hass.services.calls == [
            (
                "number",
                "set_value",
                {"entity_id": ents["session_power"].entity_id, "value": 6900},
            )
        ]
        assert e["last_request"].native_value == "pending"
        attrs = e["last_request"].extra_state_attributes
        assert attrs["ha_reply"] == "ha_completed"
        assert attrs["protocol_acceptance"] == "not_observed"
        assert attrs["sent_watts"] == 6900
        assert attrs["requested_watts"] == 7000

        # Fresh confirmation + measured power with post-send source_timestamp -> confirmed!
        after = datetime.now(UTC) + timedelta(seconds=5)
        entry.runtime_data._clock = lambda: after + timedelta(seconds=1)
        hass.states.set(
            ents["session_power"].entity_id,
            "6900",
            {
                "unit_of_measurement": "W",
                "min": 4140,
                "max": 11040,
                "step": 1,
                "confirmed_power": 6900,
                "transaction_id": 42,
                "charger_generation": 3,
                "charging_profile_purpose": "TxProfile",
                "source_timestamp": after.isoformat(),
            },
            last_changed=after,
        )
        # Note: Adapter._reading requires source_timestamp <= datetime.now(UTC),
        # so use a live post-send timestamp <= now for measured power.
        now_power = datetime.now(UTC)
        hass.states.set(
            ents["power"].entity_id,
            "6800",
            {"unit_of_measurement": "W", "source_timestamp": now_power.isoformat()},
            last_changed=now_power,
        )
        assert e["last_request"].native_value == "confirmed"
        attrs = e["last_request"].extra_state_attributes
        assert attrs["offered_limit_w"] == 6900
        assert attrs["measured_power_w"] == 6800
        assert attrs["power_evidence"] == "within_limit"
        assert attrs["protocol_acceptance"] == "not_observed"

        # 4. Disabling via ManualControlSwitch stops further writes immediately.
        await e["manual_control"].async_turn_off()
        assert e["manual_control"].is_on is False
        with pytest.raises(FakeHomeAssistantError, match="manual_disabled"):
            await e["stop_charging"].async_press()
        assert len(hass.services.calls) == 1
        assert e["last_request"].native_value == "not_sent"
        assert e["last_request"].extra_state_attributes["reason"] == "manual_disabled"

        # 5. Re-arm, then reload entry: reload MUST reset manual_armed to False!
        await e["manual_control"].async_turn_on()
        assert entry.runtime_data.manual_armed is True
        await hass.config_entries.async_reload(entry.entry_id)
        e_reloaded = _all_entities(hass, entry)
        assert e_reloaded["manual_control"].is_on is False
        assert entry.runtime_data.adapter.allow_manual is False
        with pytest.raises(FakeHomeAssistantError, match="manual_disabled"):
            await e_reloaded["stop_charging"].async_press()
        assert len(hass.services.calls) == 1
        assert e_reloaded["last_request"].native_value == "not_sent"

        # 6. Disabling in options + reload removes all manual control entities.
        entry.options = {"manual_enabled": False}
        await hass.config_entries.async_reload(entry.entry_id)
        e_disabled = _all_entities(hass, entry)
        assert set(e_disabled) == {
            "connected",
            "charging_activity",
            "charging",
            "power",
            "current_limit",
        }
        assert not entry.runtime_data.manual_configured

        # 7. Simulated HA restart: fresh HA instance with persisted options + guard ON
        #    MUST still boot strictly read-only until owner arms ManualControlSwitch.
        hass2 = FakeHomeAssistant()
        hass2.config_entries.register_component(component)
        _setup_ocpp_device(hass2, "garage")
        hass2.states.set("input_boolean.manual_garage", "on")
        restarted_entry = FakeConfigEntry(
            entry_id=entry.entry_id,
            unique_id=entry.unique_id,
            title=entry.title,
            data=entry.data,
            options={
                "manual_enabled": True,
                "manual_guard": "input_boolean.manual_garage",
                "control_sources": {
                    "charge_control": ents["charge_control"].id,
                    "session_power": ents["session_power"].id,
                },
                "profile_type": "W",
                "phases": 3,
            },
        )
        hass2.config_entries.entries[restarted_entry.entry_id] = restarted_entry
        await component.async_setup_entry(hass2, restarted_entry)
        e2 = _all_entities(hass2, restarted_entry)
        assert e2["manual_control"].is_on is False
        assert restarted_entry.runtime_data.adapter.allow_manual is False
        with pytest.raises(FakeHomeAssistantError, match="manual_disabled"):
            await e2["power_limit_request"].async_set_native_value(6900.0)
        with pytest.raises(FakeHomeAssistantError, match="manual_disabled"):
            await e2["stop_charging"].async_press()
        assert not hass2.services.calls
        assert e2["last_request"].native_value == "not_sent"
        assert e2["last_request"].extra_state_attributes["reason"] == "manual_disabled"

    asyncio.run(run())


def test_matter_adapter_in_built_zip_and_registry_change_disarms(
    built_component: tuple[Path, Any],
) -> None:
    _, component = built_component
    hass = FakeHomeAssistant()
    hass.config_entries.register_component(component)
    ents = _setup_matter_device(hass, "carport")
    entry = FakeConfigEntry(
        entry_id="em1",
        unique_id=ents["plug"].id,
        title="Carport · Outlet 1",
        data={
            "backend": "matter",
            "device": "carport",
            "sources": {
                "plug": ents["plug"].id,
                "supply": ents["supply"].id,
                "charging": ents["charging"].id,
                "current_limit": ents["current_limit"].id,
            },
        },
        options={
            "manual_enabled": True,
            "manual_guard": "input_boolean.manual_carport",
            "control_sources": {"charge_control": ents["charge_control"].id},
            "profile_type": "A",
            "phases": 3,
            "start_supported": True,
        },
    )
    hass.config_entries.entries["em1"] = entry

    async def run() -> None:
        await component.async_setup_entry(hass, entry)
        e = _all_entities(hass, entry)
        assert "manual_control" in e and "current_limit_request" in e
        assert "stop_charging" in e and "start_charging" in e
        assert e["manual_control"].is_on is False

        hass.states.set("input_boolean.manual_carport", "on")
        await e["manual_control"].async_turn_on()

        # Request 10 A on Matter writable number.
        await e["current_limit_request"].async_set_native_value(10.0)
        assert hass.services.calls == [
            (
                "number",
                "set_value",
                {"entity_id": ents["current_limit"].entity_id, "value": 10.0},
            )
        ]
        assert e["last_request"].native_value == "pending"

        # Charger confirms 10 A.
        now = datetime.now(UTC) + timedelta(seconds=2)
        entry.runtime_data._clock = lambda: now + timedelta(seconds=1)
        hass.states.set(
            ents["current_limit"].entity_id,
            "10",
            {"unit_of_measurement": "A", "min": 6, "max": 16, "step": 1},
            last_changed=now,
        )
        assert e["last_request"].native_value == "confirmed"
        assert e["last_request"].extra_state_attributes["offered_limit_ma"] == 10000

        # Request STOP on Matter switch.
        await e["stop_charging"].async_press()
        assert (
            e["last_request"].extra_state_attributes["operation"] == "disable_charging"
        )
        assert hass.services.calls[-1] == (
            "switch",
            "turn_off",
            {"entity_id": ents["charge_control"].entity_id},
        )
        now2 = now + timedelta(seconds=5)
        entry.runtime_data._clock = lambda: now2 + timedelta(seconds=1)
        hass.states.set(ents["charging"].entity_id, "off", last_changed=now2)
        assert e["last_request"].native_value == "pending"
        hass.states.set(ents["supply"].entity_id, "off", last_changed=now2)
        assert e["last_request"].native_value == "confirmed"

        # Registry update disabling charge_control disarms manual_control safely.
        ents["charge_control"].disabled = True
        hass.bus.fire("entity_registry_updated")
        assert entry.runtime_data.manual_armed is False
        assert e["manual_control"].is_on is False

    asyncio.run(run())


def test_component_refuses_watt_request_with_unknown_phases_or_profile(
    built_component: tuple[Path, Any],
) -> None:
    _, component = built_component
    cases: list[tuple[dict[str, object], str]] = [
        ({"profile_type": "W", "phases": None}, "unknown_phases"),
        ({"profile_type": None, "phases": 3}, "unknown_profile_type"),
    ]
    for opts, expected_reason in cases:
        hass = FakeHomeAssistant()
        hass.config_entries.register_component(component)
        ents = _setup_ocpp_device(hass, "garage")
        entry = FakeConfigEntry(
            entry_id="eu",
            unique_id=ents["status"].id,
            title="Garage",
            data={
                "backend": "ocpp",
                "device": "garage",
                "sources": {"status": ents["status"].id},
            },
            options={
                "manual_enabled": True,
                "manual_guard": "input_boolean.manual",
                "control_sources": {"session_power": ents["session_power"].id},
                **opts,
            },
        )
        hass.config_entries.entries["eu"] = entry

        async def run_case(
            _hass: FakeHomeAssistant = hass,
            _entry: FakeConfigEntry = entry,
            _reason: str = expected_reason,
        ) -> None:
            await component.async_setup_entry(_hass, _entry)
            _hass.states.set("input_boolean.manual", "on")
            e = _all_entities(_hass, _entry)
            await e["manual_control"].async_turn_on()
            with pytest.raises(FakeHomeAssistantError, match=_reason):
                await e["power_limit_request"].async_set_native_value(6900.0)
            assert not _hass.services.calls
            assert e["last_request"].native_value == "not_sent"
            assert e["last_request"].extra_state_attributes["reason"] == _reason

        asyncio.run(run_case())


def test_component_start_session_binding_and_timeout_visibility(
    built_component: tuple[Path, Any],
) -> None:
    _, component = built_component
    hass = FakeHomeAssistant()
    hass.config_entries.register_component(component)
    ents = _setup_ocpp_device(hass, "garage")
    old = datetime.now(UTC) - timedelta(seconds=60)
    hass.states.set(ents["status"].entity_id, "Preparing", last_changed=old, fire=False)
    hass.states.set(
        ents["charge_control"].entity_id, "off", last_changed=old, fire=False
    )
    hass.states.set(
        ents["session_power"].entity_id, "unavailable", last_changed=old, fire=False
    )
    entry = FakeConfigEntry(
        entry_id="estart",
        unique_id=ents["status"].id,
        title="Garage",
        data={
            "backend": "ocpp",
            "device": "garage",
            "sources": {"status": ents["status"].id},
        },
        options={
            "manual_enabled": True,
            "manual_guard": "input_boolean.manual",
            "control_sources": {
                "charge_control": ents["charge_control"].id,
                "session_power": ents["session_power"].id,
            },
            "profile_type": "W",
            "phases": 3,
        },
    )
    hass.config_entries.entries["estart"] = entry

    async def run() -> None:
        await component.async_setup_entry(hass, entry)
        clock_now = datetime.now(UTC)
        entry.runtime_data._clock = lambda: clock_now
        hass.states.set("input_boolean.manual", "on")
        e = _all_entities(hass, entry)
        await e["manual_control"].async_turn_on()

        # Press Start in Preparing (no active session yet).
        await e["start_charging"].async_press()
        assert hass.services.calls == [
            ("switch", "turn_on", {"entity_id": ents["charge_control"].entity_id})
        ]
        assert e["last_request"].native_value == "pending"

        # New session 43 starts charging -> unambiguously bound & confirmed!
        clock_now = clock_now + timedelta(seconds=30)
        hass.states.set(
            ents["session_power"].entity_id,
            "6900",
            {
                "unit_of_measurement": "W",
                "min": 4140,
                "max": 11040,
                "step": 1,
                "confirmed_power": 6900,
                "transaction_id": 43,
                "charger_generation": 3,
                "charging_profile_purpose": "TxProfile",
            },
            last_changed=clock_now,
            fire=False,
        )
        hass.states.set(
            ents["charge_control"].entity_id, "on", last_changed=clock_now, fire=False
        )
        hass.states.set(
            ents["status"].entity_id,
            "Charging",
            {"source_timestamp": clock_now.isoformat()},
            last_changed=clock_now,
        )
        assert e["last_request"].native_value == "confirmed"
        attrs = e["last_request"].extra_state_attributes
        assert attrs["bound_session_id"] == "43"
        assert attrs["ha_reply"] == "ha_completed"
        assert attrs["protocol_acceptance"] == "not_observed"

        # Timeout on HA service call stays visibly unknown (never confirmed).
        hass.services.fail = True
        clock_now = clock_now + timedelta(seconds=10)
        with pytest.raises(FakeHomeAssistantError, match="unknown outcome"):
            await e["stop_charging"].async_press()
        assert e["last_request"].native_value == "unknown"
        attrs2 = e["last_request"].extra_state_attributes
        assert attrs2["ha_reply"] == "unknown"
        assert attrs2["protocol_acceptance"] == "not_observed"

    asyncio.run(run())


GUARD = "input_boolean.manual"
POWER = "number.garage_session_power"


async def armed_outlet(
    component: Any, profile: str | None = "W"
) -> tuple[FakeHomeAssistant, Any, dict[str, Any]]:
    hass = FakeHomeAssistant()
    hass.config_entries.register_component(component)
    ents = _setup_ocpp_device(hass, "garage")
    hass.states.require(POWER).attributes["charging_rate_unit"] = "W"
    entry = FakeConfigEntry(
        entry_id="test",
        unique_id=ents["status"].id,
        title="Garage",
        data={
            "backend": "ocpp",
            "device": "garage",
            "sources": {
                key: ents[key].id for key in ("status", "session_current", "power")
            },
        },
        options={
            "manual_enabled": True,
            "manual_guard": GUARD,
            "control_sources": {
                key: ents[key].id for key in ("session_power", "charge_control")
            },
            "profile_type": profile,
            "phases": 3,
        },
    )
    hass.config_entries.entries["test"] = entry
    await component.async_setup_entry(hass, entry)
    hass.states.set(GUARD, "on")
    entities = _all_entities(hass, entry)
    await entities["manual_control"].async_turn_on()
    return hass, entry.runtime_data, entities


def test_review_lost_w_source(built_component: tuple[Path, Any]) -> None:
    async def run() -> None:
        hass, outlet, entities = await armed_outlet(built_component[1], None)
        hass.states.set(POWER, "unavailable")
        assert (await outlet.async_request_current(10000)).state == "not_sent"
        assert not hass.services.calls
        assert "current_limit_request" not in entities

    asyncio.run(run())


@pytest.mark.parametrize(
    "missing",
    [
        ("transaction_id", "charger_generation"),
        ("charging_profile_purpose",),
    ],
)
def test_review_w_target_proves_session_and_purpose(
    built_component: tuple[Path, Any], missing: tuple[str, ...]
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        for key in missing:
            del hass.states.require(POWER).attributes[key]
        await outlet.async_request_power(7000)
        assert not hass.services.calls
        assert outlet.adapter.read().confirmed_power_limit_w is None

    asyncio.run(run())


@pytest.mark.parametrize("unknown", [True, False])
def test_review_stale_offer(built_component: tuple[Path, Any], unknown: bool) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        sent = (await outlet.async_request_power(7000)).sent_at
        outlet._clock = lambda: sent + timedelta(seconds=5)
        attrs = dict(hass.states.require(POWER).attributes, friendly_name="New")
        if unknown:
            attrs.update(
                confirmed_power=6900,
                source_timestamp=(sent - timedelta(minutes=1)).isoformat(),
            )
        hass.states.set(
            POWER,
            "unknown" if unknown else "11040",
            attrs,
            last_updated=outlet._clock(),
        )
        outlet._clock = lambda: sent + timedelta(seconds=100)
        result = outlet.evaluate_last_request()
        assert result.state == ("context_changed" if unknown else "unknown")
        assert result.offered_limit_w is None

    asyncio.run(run())


@pytest.mark.parametrize("guard", [None, "off", "unknown", "unavailable", "restored"])
def test_review_guard_before_queue(
    built_component: tuple[Path, Any], guard: str | None
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        hass.services.gate.clear()
        first = asyncio.create_task(outlet.async_request_power(7000))
        await asyncio.sleep(0)
        assert len(hass.services.calls) == 1
        if guard is None:
            hass.states.remove(GUARD)
        elif guard == "restored":
            hass.states.set(GUARD, "on", {"restored": True})
        else:
            hass.states.set(GUARD, guard)
        second = asyncio.create_task(outlet.async_request_power(5000))
        await asyncio.sleep(0)
        hass.states.set(GUARD, "on")
        hass.services.gate.set()
        assert (await first).sent_watts == 6900
        assert (await second).reason == "guard_not_on"
        assert len(hass.services.calls) == 1

    asyncio.run(run())


def test_review_during_call(built_component: tuple[Path, Any]) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        now = sent = datetime.now(UTC)
        outlet._clock = lambda: now
        hass.services.gate.clear()
        task = asyncio.create_task(outlet.async_request_power(7000))
        await asyncio.sleep(0)
        now += timedelta(seconds=1)
        attrs = dict(
            hass.states.require(POWER).attributes,
            confirmed_power=6900,
            source_timestamp=now.isoformat(),
        )
        hass.states.set(POWER, "6900", attrs, last_changed=now)
        now += timedelta(seconds=1)
        hass.services.gate.set()
        assert (await task).sent_at == sent
        now += timedelta(seconds=100)
        assert outlet.evaluate_last_request().state == "confirmed"

    asyncio.run(run())


def test_review_expiry_without_events(built_component: tuple[Path, Any]) -> None:
    async def run() -> None:
        hass, outlet, entities = await armed_outlet(built_component[1])
        record = await outlet.async_request_power(7000)
        assert getattr(hass, "timer", None)
        assert hass.timer is not None
        delay, expire = hass.timer
        assert delay == 90
        outlet._clock = lambda: record.deadline
        expire(record.deadline)
        assert entities["last_request"].native_value == "unknown"
        for _ in range(100):
            outlet.refresh_states()
        assert outlet._window is None

    asyncio.run(run())


def test_replacement_and_close_cancel_expiry(built_component: tuple[Path, Any]) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        first = await outlet.async_request_power(7000)
        assert hass.timer is not None
        _, old_expire = hass.timer
        second = await outlet.async_request_power(5000)
        old_expire(first.deadline)
        assert outlet.last_record == second
        assert second.sent_watts == 4830
        assert hass.timer is not None
        outlet.close()
        assert hass.timer is None
        assert outlet._window is None

    asyncio.run(run())


def test_queued_call_records_actual_step_and_dispatch_time(
    built_component: tuple[Path, Any],
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        now = datetime.now(UTC)
        outlet._clock = lambda: now
        hass.services.gate.clear()
        first = asyncio.create_task(outlet.async_request_power(7000))
        await asyncio.sleep(0)
        second = asyncio.create_task(outlet.async_request_power(7000))
        await asyncio.sleep(0)
        now += timedelta(seconds=10)
        hass.states.require(POWER).attributes["step"] = 2000
        hass.services.gate.set()
        assert (await first).sent_watts == 6900
        record = await second
        assert record.sent_at == now
        assert record.sent_watts == hass.services.calls[-1][2]["value"] == 4140

    asyncio.run(run())


def test_expiry_during_slow_call_freezes_evidence(
    built_component: tuple[Path, Any],
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        now = datetime.now(UTC)
        outlet._clock = lambda: now
        hass.services.gate.clear()
        task = asyncio.create_task(outlet.async_request_power(7000))
        await asyncio.sleep(0)
        assert hass.timer is not None
        delay, expire = hass.timer
        now += timedelta(seconds=delay)
        expire(now)
        now += timedelta(seconds=1)
        attrs = dict(
            hass.states.require(POWER).attributes,
            confirmed_power=6900,
            source_timestamp=now.isoformat(),
        )
        hass.states.set(POWER, "6900", attrs, last_changed=now)
        hass.services.gate.set()
        result = await task
        assert result.state == "unknown"
        assert result.offered_limit_w is None
        assert outlet._window is None

    asyncio.run(run())


@pytest.mark.parametrize("profile", [None, "A"])
def test_round2_registry_loss(
    built_component: tuple[Path, Any], profile: str | None
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1], profile)
        hass.states.require(outlet.ids["session_current"]).attributes[
            "charging_rate_unit"
        ] = "A"
        assert outlet.adapter.read().adjustable_current is None
        power_entry = hass.entity_registry.async_get(POWER)
        assert power_entry is not None
        power_entry.disabled = True
        hass.states.remove(POWER)
        hass.bus.fire("entity_registry_updated")
        await hass.config_entries.async_reload("test")
        outlet = hass.config_entries.entries["test"].runtime_data
        assert not outlet.manual_armed
        outlet.set_manual_armed(True)
        await outlet.async_request_current(10000)
        assert not hass.services.calls
        assert "current_limit_request" not in _all_entities(hass, outlet.entry)
        assert outlet.adapter.read().snapshot.context.session_id == "42"

    asyncio.run(run())


@pytest.mark.parametrize("meter", [True, False])
def test_round2_future_before_dispatch(
    built_component: tuple[Path, Any], meter: bool
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        now = datetime.now(UTC)
        outlet._clock = lambda: now
        entity = outlet.ids["power"] if meter else POWER
        attrs = dict(
            hass.states.require(entity).attributes,
            source_timestamp=(now + timedelta(seconds=2)).isoformat(),
        )
        if not meter:
            attrs["confirmed_power"] = 6900
        old = now - timedelta(seconds=5)
        hass.states.set(entity, "11000" if meter else "6900", attrs, last_changed=old)
        record = await outlet.async_request_power(7000)
        assert record.sent_watts == 6900
        now += timedelta(seconds=5)
        if meter:
            hass.states.set(GUARD, "off")
        else:
            hass.states.set(
                entity,
                "6900",
                dict(attrs, friendly_name="New"),
                last_changed=old,
                last_updated=now,
            )
        now = record.deadline
        result = outlet.evaluate_last_request()
        assert result.measured_power_w is None
        assert result.offered_limit_w is None
        assert result.state == "unknown"

        # A newer report is usable after a fresh hand-over and explicit arming.
        hass.states.set(GUARD, "on")
        outlet.set_manual_armed(True)
        await outlet.async_request_power(7000)
        now += timedelta(seconds=2)
        attrs["source_timestamp"] = now.isoformat()
        hass.states.set(
            entity,
            "11000" if meter else "6900",
            attrs,
            last_changed=old,
            last_updated=now,
        )
        if meter:
            assert outlet.last_record.measured_power_w == 11000
        else:
            assert outlet.last_record.state == "confirmed"

    asyncio.run(run())


@pytest.mark.parametrize(
    "order",
    [
        "no_tx",
        "occupied_tx",
        "old_status",
        "tx_first",
        "status_first",
        "suspended",
        "stale_tx",
        "partial",
        "missing_generation",
        "replay",
    ],
)
def test_round2_start_events(built_component: tuple[Path, Any], order: str) -> None:
    async def run() -> None:
        component = built_component[1]
        hass, outlet, _ = await armed_outlet(component)
        now = datetime.now(UTC)
        outlet._clock = lambda: now
        status = outlet.ids["status"]
        attrs = dict(hass.states.require(POWER).attributes, transaction_id=43)
        hass.states.set(outlet.ids["session_current"], "unavailable")
        hass.states.set(POWER, "unavailable")
        hass.states.set(
            status,
            "Occupied" if order in ("no_tx", "occupied_tx") else "Preparing",
            last_changed=now - timedelta(seconds=10),
            last_updated=now - timedelta(seconds=10),
        )
        outlet.set_manual_armed(True)
        hass.states.set(outlet.ids["charge_control"], "off")
        record = await outlet.async_request_switch(component.Action.START)
        assert record.operation == "start_transaction"
        assert record.state == "pending"
        if order == "missing_generation":
            attrs.pop("charger_generation")
        events = {
            "missing_generation": ["status", "tx"],
            "replay": ["tx", "old_tx", "status"],
            "no_tx": ["status"],
            "occupied_tx": ["tx"],
            "old_status": ["status", "tx"],
            "tx_first": ["tx", "status"],
            "stale_tx": ["status", "tx"],
            "partial": ["partial", "tx", "status"],
            "status_first": ["status", "tx"],
            "suspended": ["status", "tx"],
        }[order]
        for event in events:
            now += timedelta(seconds=2)
            if event == "partial":
                hass.states.set(
                    POWER, "6900", dict(attrs, transaction_id=None), last_changed=now
                )
            elif event in ("tx", "old_tx"):
                source = (
                    now
                    if order != "stale_tx" and event != "old_tx"
                    else now - timedelta(minutes=10)
                )
                hass.states.set(
                    POWER,
                    "0" if order == "suspended" else "6900",
                    attrs,
                    last_changed=source,
                    last_updated=source,
                )
            else:
                hass.states.set(
                    status,
                    "SuspendedEV" if order == "suspended" else "Charging",
                    {
                        "source_timestamp": (
                            now - timedelta(minutes=5) if order == "old_status" else now
                        ).isoformat()
                    },
                    last_changed=now,
                )
            if event == events[0] and order != "occupied_tx":
                assert outlet.last_record.state == "pending"
        now = record.deadline
        result = outlet.evaluate_last_request()
        if order in ("stale_tx", "missing_generation", "replay"):
            assert result.state == "context_changed"
            assert result.bound_session_id is None
            return
        assert result.state == (
            "unknown" if order in ("no_tx", "old_status") else "confirmed"
        )
        assert result.bound_session_id == (None if order == "no_tx" else "43")

    asyncio.run(run())


def test_round2_guard_callback(built_component: tuple[Path, Any]) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        result = await outlet.adapter.dispatch(
            outlet.data.snapshot.context,
            ceiling_w=7000,
            on_send=lambda *_: hass.states.set(GUARD, "off"),
        )
        assert not hass.services.calls
        assert result is built_component[1].Handoff.NOT_SENT

    asyncio.run(run())


def test_round2_callback_loses_amp_profile(built_component: tuple[Path, Any]) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1], "A")
        attrs = hass.states.require(POWER).attributes
        attrs["charging_rate_unit"] = "A"
        result = await outlet.adapter.dispatch(
            outlet.data.snapshot.context,
            ma=10000,
            on_send=lambda *_: attrs.update(charging_rate_unit="W"),
        )
        assert not hass.services.calls
        assert result is built_component[1].Handoff.NOT_SENT

    asyncio.run(run())


@pytest.mark.parametrize("returns_before_save", [False, True])
def test_round3_options_keep_missing_w_source(
    built_component: tuple[Path, Any],
    returns_before_save: bool,
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1], None)
        switch = outlet.ids["charge_control"]
        hass.states.require(outlet.ids["session_current"]).attributes[
            "charging_rate_unit"
        ] = "A"
        assert outlet.adapter.read().adjustable_current is None
        power_entry = hass.entity_registry.async_get(POWER)
        assert power_entry is not None
        power = hass.states.require(POWER)
        power_entry.disabled = True
        hass.states.remove(POWER)
        hass.bus.fire("entity_registry_updated")
        entry = outlet.entry
        await hass.config_entries.async_reload(entry.entry_id)
        outlet = entry.runtime_data
        outlet.set_manual_armed(True)
        await outlet.async_request_current(10000)
        assert not hass.services.calls

        flow = importlib.import_module("custom_components.chargeutils.config_flow")
        options = flow.ChargeutilsFlow.async_get_options_flow(entry)
        options.hass = hass
        options.config_entry = entry
        form = await options.async_step_init(None)
        assert "session_power" not in form["data_schema"].schema
        if returns_before_save:
            power_entry.disabled = False
            hass.states.set(POWER, power.state, power.attributes)
        result = await options.async_step_init(
            {
                "manual_enabled": True,
                "manual_guard": GUARD,
                "charge_control": switch,
                "profile_type": "unknown",
                "phases": "1",
            }
        )
        entry.options = result["data"]
        await hass.config_entries.async_reload(entry.entry_id)
        outlet = entry.runtime_data
        assert not outlet.manual_armed
        outlet.set_manual_armed(True)
        await outlet.async_request_current(10000)
        assert not hass.services.calls
        assert entry.options["control_sources"]["session_power"] == power_entry.id

    asyncio.run(run())


def test_round3_conflict_blocks_start(built_component: tuple[Path, Any]) -> None:
    async def run() -> None:
        component = built_component[1]
        hass, outlet, entities = await armed_outlet(component)
        hass.states.set(outlet.ids["status"], "Occupied")
        hass.states.set(outlet.ids["charge_control"], "off")
        assert (
            component.Action.START
            not in outlet.adapter.read().snapshot.capabilities.actions
        )
        attrs = dict(hass.states.require(POWER).attributes, transaction_id=43)
        hass.states.set(POWER, "11040", attrs)
        with pytest.raises(FakeHomeAssistantError, match="unsupported"):
            await entities["start_charging"].async_press()
        assert not hass.services.calls
        assert (
            component.Action.START
            not in outlet.adapter.read().snapshot.capabilities.actions
        )

    asyncio.run(run())


def test_round3_meter_future_before_unit(built_component: tuple[Path, Any]) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        now = datetime.now(UTC)
        outlet._clock = lambda: now
        meter = outlet.ids["power"]
        old = now - timedelta(seconds=12)
        stamp = (now + timedelta(seconds=2)).isoformat()
        hass.states.set(meter, "11000", {"source_timestamp": stamp}, last_changed=old)
        record = await outlet.async_request_power(7000)
        assert record.sent_watts == 6900
        now += timedelta(seconds=4)
        hass.states.set(
            meter,
            "11000",
            {"source_timestamp": stamp, "unit_of_measurement": "W"},
            last_changed=old,
            last_updated=now,
        )
        assert outlet.last_record.measured_power_w is None

    asyncio.run(run())


def test_handover_identity_and_options(built_component: tuple[Path, Any]) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        entry = outlet.entry
        flow = importlib.import_module("custom_components.chargeutils.config_flow")
        options = flow.ChargeutilsFlow.async_get_options_flow(entry)
        options.hass = hass
        options.config_entry = entry
        item = hass.entity_registry.add(
            FakeRegistryEntry(
                "own", "switch.own", "switch", "chargeutils", "manual_control"
            )
        )
        response = await options.async_step_init(
            {"manual_enabled": True, "manual_guard": item.entity_id}
        )
        assert response["errors"]["manual_guard"] == "invalid_guard"
        del hass.entity_registry.entities["uid-manual"]
        hass.entity_registry.add(
            FakeRegistryEntry(
                "replacement", GUARD, "input_boolean", "input_boolean", "replacement"
            )
        )
        result = await options.async_step_init(
            {"manual_enabled": True, "manual_guard": GUARD, "phases": "3"}
        )
        assert result["errors"]["manual_guard"] == "invalid_guard"
        # No registry event has reached the listener yet.
        await outlet.async_request_power(6900)
        assert not hass.services.calls
        hass.bus.fire("entity_registry_updated")
        assert not outlet.manual_armed
        outlet.set_manual_armed(True)
        await outlet.async_request_power(6900)
        assert not hass.services.calls

    asyncio.run(run())


def test_permission_cannot_be_armed_in_advance(
    built_component: tuple[Path, Any],
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        hass.states.set(GUARD, "off")
        outlet.set_manual_armed(True)
        assert not outlet.manual_armed
        hass.states.set(GUARD, "on")
        await outlet.async_request_power(6900)
        assert not hass.services.calls

    asyncio.run(run())


@pytest.mark.parametrize("drop_guard", [True, False])
def test_queued_requests_cannot_cross_handover(
    built_component: tuple[Path, Any], drop_guard: bool
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        hass.services.gate.clear()
        first = asyncio.create_task(outlet.async_request_power(6900))
        await asyncio.sleep(0)
        second = asyncio.create_task(outlet.async_request_power(5520))
        await asyncio.sleep(0)
        if drop_guard:
            hass.states.set(GUARD, "off")
            hass.states.set(GUARD, "on")
        else:
            outlet.set_manual_armed(False)
        outlet.set_manual_armed(True)
        hass.services.gate.set()
        await first
        assert (await second).state == "not_sent"
        assert len(hass.services.calls) == 1

    asyncio.run(run())


def test_matter_missing_power_binding_survives_options(
    built_component: tuple[Path, Any],
) -> None:
    async def run() -> None:
        hass = FakeHomeAssistant()
        ents = _setup_matter_device(hass, "carport")
        entry = FakeConfigEntry(
            entry_id="port",
            unique_id=ents["plug"].id,
            title="Carport",
            data={
                "backend": "matter",
                "device": "carport",
                "sources": {"plug": ents["plug"].id},
            },
            options={"control_sources": {"power_limit": "missing"}},
        )
        flow = importlib.import_module("custom_components.chargeutils.config_flow")
        options = flow.ChargeutilsFlow.async_get_options_flow(entry)
        options.hass = hass
        options.config_entry = entry
        result = await options.async_step_init(
            {"manual_enabled": True, "manual_guard": GUARD}
        )
        assert result["data"]["control_sources"]["power_limit"] == "missing"

    asyncio.run(run())


def test_missed_guard_transition_and_closed_outlet(
    built_component: tuple[Path, Any],
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        previous = hass.states.require(GUARD).last_changed
        hass.states.set(GUARD, "off", fire=False)
        hass.states.set(
            GUARD, "on", last_changed=previous + timedelta(seconds=5), fire=False
        )
        await outlet.async_request_power(6900)
        assert not outlet.manual_armed
        assert not hass.services.calls
        outlet.close()
        outlet.set_manual_armed(True)
        assert not outlet.manual_armed
        await outlet.async_request_power(6900)
        assert not hass.services.calls

    asyncio.run(run())


def test_watt_metadata_cannot_replace_operator_confirmation(
    built_component: tuple[Path, Any],
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1], None)
        result = await outlet.async_request_power(7000)
        assert not hass.services.calls
        assert result.state == "not_sent"
        assert result.reason == "unknown_profile_type"

    asyncio.run(run())


@pytest.mark.parametrize(
    "change",
    [
        "switch_transaction",
        "switch_generation",
        "disconnect",
        "transaction",
        "generation",
        "float_generation",
        "restored",
        "restored_status",
        "registry_guard",
        "registry_power",
    ],
)
def test_delayed_change_invalidates_queued_request(
    built_component: tuple[Path, Any],
    change: str,
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        switch = outlet.ids["charge_control"]
        if change.startswith("switch_"):
            hass.states.require(switch).attributes.update(
                transaction_id=42, charger_generation=3
            )
        hass.services.gate.clear()
        first = asyncio.create_task(outlet.async_request_power(6900))
        await asyncio.sleep(0)
        second = asyncio.create_task(outlet.async_request_power(5520))
        await asyncio.sleep(0)
        source = {
            "switch_transaction": switch,
            "switch_generation": switch,
            "disconnect": outlet.ids["status"],
            "restored_status": outlet.ids["status"],
            "restored": GUARD,
            "registry_guard": GUARD,
        }.get(change, POWER)
        current = hass.states.require(source)
        attrs = dict(current.attributes)
        if change in ("transaction", "switch_transaction"):
            attrs["transaction_id"] = 43
        elif change == "float_generation":
            attrs["charger_generation"] = 3.0
        elif change in ("generation", "switch_generation"):
            attrs["charger_generation"] = 4
        elif change in ("restored", "restored_status"):
            attrs["restored"] = True
        intermediate = types.SimpleNamespace(
            state="Available" if change == "disconnect" else current.state,
            attributes=attrs,
            last_changed=current.last_changed,
        )
        if change.startswith("registry_"):
            entry = hass.entity_registry.async_get(source)
            assert entry
            entry.disabled = True
            entry.disabled = False
            for before in (None, "user"):
                hass.bus.fire(
                    "entity_registry_updated",
                    {
                        "action": "update",
                        "entity_id": source,
                        "changes": {"disabled_by": before},
                    },
                )
        else:
            for state in (intermediate, current):
                hass.bus.fire(
                    "state_changed", {"entity_id": source, "new_state": state}
                )
        hass.services.gate.set()
        result = await first
        assert (await second).state == "not_sent"
        assert len(hass.services.calls) == 1
        assert result.verdict.value == "context_changed"
        assert result.sent_watts == 6900 and result.sent_at is not None
        assert not outlet.manual_armed
        if change in ("transaction", "switch_transaction"):
            assert "43" in outlet._seen_sessions

    asyncio.run(run())


def test_delayed_value_only_update_retains_permission(
    built_component: tuple[Path, Any],
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        current = hass.states.require(POWER)
        previous = FakeState(state="5520", attributes=dict(current.attributes))
        hass.bus.fire("state_changed", {"entity_id": POWER, "new_state": previous})
        assert outlet.manual_armed
        await outlet.async_request_power(6900)
        assert len(hass.services.calls) == 1

    asyncio.run(run())


def test_conflicting_profile_cannot_hide_a_future_watt_report(
    built_component: tuple[Path, Any],
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        now = datetime.now(UTC)
        outlet._clock = lambda: now
        current = hass.states.require(outlet.ids["session_current"])
        current.attributes["charging_rate_unit"] = "A"
        attrs = dict(
            hass.states.require(POWER).attributes,
            confirmed_power=6900,
            source_timestamp=(now + timedelta(seconds=2)).isoformat(),
        )
        hass.states.set(POWER, "6900", attrs)
        assert outlet.adapter.read().profile_type is None
        current.attributes.pop("charging_rate_unit")
        now += timedelta(seconds=4)
        assert outlet.adapter.read().limit_source_at is None
        assert outlet.adapter.read().transaction_at is None
        attrs["source_timestamp"] = now.isoformat()
        hass.states.set(POWER, "6900", attrs)
        assert outlet.adapter.read().limit_source_at == now

    asyncio.run(run())


@pytest.mark.parametrize(
    "role", ["power_limit", "charge_control", "manual_guard", "unchanged"]
)
def test_open_options_pin_registry_identity(
    built_component: tuple[Path, Any], role: str
) -> None:
    from dataclasses import replace

    async def run() -> None:
        hass = FakeHomeAssistant()
        ents = _setup_matter_device(hass, "carport")
        power = hass.entity_registry.add(
            FakeRegistryEntry(
                "meter-a",
                "number.carport_limit",
                "number",
                "matter",
                "limit-a",
                "carport",
                translation_key="evse_user_max_charge_power",
            )
        )
        entry = FakeConfigEntry(
            entry_id="port",
            unique_id=ents["plug"].id,
            title="Carport",
            data={
                "backend": "matter",
                "device": "carport",
                "sources": {"plug": ents["plug"].id},
            },
            options={"control_sources": {"power_limit": power.id}},
        )
        flow = importlib.import_module("custom_components.chargeutils.config_flow")
        options = flow.ChargeutilsFlow.async_get_options_flow(entry)
        options.hass = hass
        options.config_entry = entry
        assert (await options.async_step_init())["type"] == "form"
        selected = {
            "manual_guard": GUARD,
            "power_limit": power.entity_id,
            "charge_control": ents["charge_control"].entity_id,
        }
        if role != "unchanged":
            original = hass.entity_registry.async_get(selected[role])
            assert original is not None
            del hass.entity_registry.entities[original.id]
            hass.entity_registry.add(
                replace(original, id="new-id", unique_id="replacement")
            )
        result = await options.async_step_init({"manual_enabled": True, **selected})
        if role == "unchanged":
            assert result["data"]["control_sources"]["power_limit"] == power.id
        else:
            assert result == {"type": "abort", "reason": "device_changed"}
            assert entry.options["control_sources"]["power_limit"] == power.id
        assert not hass.services.calls

    asyncio.run(run())


def test_rearming_cannot_authorize_work_from_before_rearm(
    built_component: tuple[Path, Any],
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        hass.services.gate.clear()
        first = asyncio.create_task(outlet.async_request_power(6900))
        await asyncio.sleep(0)
        previous = hass.states.require(GUARD).last_changed
        hass.states.set(GUARD, "off", fire=False)
        hass.states.set(
            GUARD, "on", last_changed=previous + timedelta(seconds=5), fire=False
        )
        second = asyncio.create_task(outlet.async_request_power(5520))
        await asyncio.sleep(0)
        outlet.set_manual_armed(True)
        hass.services.gate.set()
        assert (await first).sent_watts == 6900
        assert (await second).state == "not_sent"
        assert len(hass.services.calls) == 1
        assert (await outlet.async_request_power(5520)).sent_watts == 5520
        assert len(hass.services.calls) == 2

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["conflict", "disabled", "normal"])
def test_start_rejects_reuse_after_reload(
    built_component: tuple[Path, Any], mode: str
) -> None:
    async def run() -> None:
        c = built_component[1]
        h, o, _ = await armed_outlet(c)
        switch_id = o.ids["charge_control"]
        tx = 42 if mode == "normal" else 43
        attrs = dict(h.states.require(POWER).attributes, transaction_id=tx)
        if mode == "disabled":
            o.entry.options["manual_enabled"] = False
            await h.config_entries.async_reload(o.entry.entry_id)
            o = o.entry.runtime_data
            assert "session_power" not in o.all_sources
            h.states.set(POWER, "6900", attrs)
            o.entry.options["manual_enabled"] = True
        if mode == "conflict":
            h.states.set(POWER, "6900", attrs, fire=False)
            await h.config_entries.async_reload(o.entry.entry_id)
            o = o.entry.runtime_data
        h.states.remove(POWER)
        h.states.remove(o.ids["session_current"])
        h.states.set(o.ids["status"], "Preparing")
        h.states.set(switch_id, "off")
        await h.config_entries.async_reload(o.entry.entry_id)
        o = o.entry.runtime_data
        now = datetime.now(UTC)
        o._clock = lambda: now
        o.set_manual_armed(True)
        assert (await o.async_request_switch(c.Action.START)).state == "pending"
        now += timedelta(seconds=2)
        h.states.set(POWER, "6900", attrs, last_changed=now, last_updated=now)
        now += timedelta(seconds=2)
        h.states.set(
            o.ids["status"],
            "Charging",
            {"source_timestamp": now.isoformat()},
            last_changed=now,
        )
        assert o.evaluate_last_request().state == "context_changed"
        assert o.last_record.bound_session_id is None

    asyncio.run(run())


def test_full_session_history_blocks_start_after_reload(
    built_component: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        c = built_component[1]
        monkeypatch.setattr(c, "MAX_SESSIONS", 2)
        h, o, _ = await armed_outlet(c)
        o._remember("43")
        o._remember("44")
        assert o._seen_sessions == {"42", "43"}
        assert (await o.async_request_power(6900)).reason == "session_history_full"
        h.states.remove(POWER)
        h.states.remove(o.ids["session_current"])
        h.states.set(o.ids["status"], "Preparing")
        h.states.set(o.ids["charge_control"], "off")
        await h.config_entries.async_reload(o.entry.entry_id)
        o = o.entry.runtime_data
        o.set_manual_armed(True)
        assert (
            await o.async_request_switch(c.Action.START)
        ).reason == "session_history_full"
        assert not h.services.calls
        assert await c.async_unload_entry(h, o.entry)
        await c.async_remove_entry(h, o.entry)
        assert not h.saved

    asyncio.run(run())


@pytest.mark.parametrize("queued", [True, False])
def test_closed_profile_stays_blocked_after_reload(
    built_component: tuple[Path, Any], queued: bool
) -> None:
    async def run() -> None:
        h, o, _ = await armed_outlet(built_component[1])
        status = o.ids["status"]
        if queued:
            h.states.set(status, "Occupied", fire=False)
            h.bus.fire(
                "state_changed",
                {
                    "entity_id": status,
                    "new_state": FakeState(state="Available", attributes={}),
                },
            )
        else:
            h.states.set(status, "Available")
            h.states.set(status, "Occupied")
        for _ in range(2):
            o.set_manual_armed(True)
            assert (await o.async_request_power(6900)).state == "not_sent"
            assert not h.services.calls
            await h.config_entries.async_reload(o.entry.entry_id)
            o = o.entry.runtime_data

    asyncio.run(run())


def test_disabled_power_only_disconnect(built_component: tuple[Path, Any]) -> None:
    async def run() -> None:
        h, outlet, _ = await armed_outlet(built_component[1])
        entry = outlet.entry
        del entry.data["sources"]["session_current"]
        entry.options["manual_enabled"] = False
        await h.config_entries.async_reload(entry.entry_id)
        passive = entry.runtime_data
        assert not passive.manual_configured
        h.states.set(passive.ids["status"], "Available")
        h.states.set(passive.ids["status"], "Occupied")
        entry.options["manual_enabled"] = True
        await h.config_entries.async_reload(entry.entry_id)
        active = entry.runtime_data
        active.set_manual_armed(True)
        await active.async_request_power(6900)
        assert not h.services.calls
        assert "42" in active._closed_sessions

    asyncio.run(run())


@pytest.mark.parametrize("timer", [True, False])
def test_expiry_during_slow_handoff(
    built_component: tuple[Path, Any], timer: bool
) -> None:
    async def run() -> None:
        h, outlet, _ = await armed_outlet(built_component[1])
        now = datetime.now(UTC)
        outlet._clock = lambda: now
        h.services.gate.clear()
        task = asyncio.create_task(outlet.async_request_power(7000))
        await asyncio.sleep(0)
        now += timedelta(seconds=1)
        attrs = dict(
            h.states.require(POWER).attributes,
            confirmed_power=6900,
            source_timestamp=now.isoformat(),
        )
        h.states.set(POWER, "6900", attrs, last_changed=now)
        now += timedelta(seconds=100)
        if timer:
            assert h.timer
            h.timer[1](now)
        h.states.set(outlet.ids["status"], "unavailable", last_changed=now)
        h.services.gate.set()
        result = await task
        assert result.state == "confirmed"
        assert result.offered_limit_w == 6900
        assert not outlet.manual_armed
        assert outlet._window is None

    asyncio.run(run())


def test_late_amp_profile(built_component: tuple[Path, Any]) -> None:
    async def run() -> None:
        h, outlet, _ = await armed_outlet(built_component[1], profile=None)
        entry = outlet.entry
        del entry.options["control_sources"]["session_power"]
        await h.config_entries.async_reload(entry.entry_id)
        outlet = entry.runtime_data
        key = "current_limit_request"
        assert key not in _all_entities(h, entry)
        current = outlet.ids["session_current"]
        attrs = dict(h.states.require(current).attributes, charging_rate_unit="A")
        h.states.set(current, "12", attrs)
        assert outlet.data.adjustable_current is not None
        assert key in _all_entities(h, entry)
        h.states.set(current, "12", dict(attrs, charging_rate_unit="W"))
        assert not _all_entities(h, entry)[key].available
        h.states.set(current, "12", attrs)
        assert (
            sum(
                e.translation_key == key
                for items in h.config_entries.entities_by_entry[entry.entry_id].values()
                for e in items
            )
            == 1
        )
        assert not h.services.calls

    asyncio.run(run())


def test_duplicate_ordinary_start_keeps_first_transaction(
    built_component: tuple[Path, Any],
) -> None:
    async def run() -> None:
        c = built_component[1]
        h, o, _ = await armed_outlet(c)
        now = datetime.now(UTC)
        o._clock = lambda: now
        attrs = dict(h.states.require(POWER).attributes, transaction_id=43)
        h.states.set(o.ids["session_current"], "unavailable")
        h.states.set(POWER, "unavailable")
        h.states.set(o.ids["status"], "Preparing")
        h.states.set(o.ids["charge_control"], "off")
        o.set_manual_armed(True)
        first = await o.async_request_switch(c.Action.START)
        assert first.state == "pending"
        assert (await o.async_request_switch(c.Action.START)).state == "not_sent"
        assert o.last_record is first
        now += timedelta(seconds=1)
        h.states.set(
            o.ids["status"],
            "Charging",
            {"source_timestamp": now.isoformat()},
            last_changed=now,
        )
        h.states.set(POWER, "6900", attrs, last_changed=now, last_updated=now)
        assert o.last_record.state == "confirmed"
        assert len(h.services.calls) == 1

    asyncio.run(run())


def test_history_bound_checked_before_state_callbacks(
    built_component: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        c = built_component[1]
        monkeypatch.setattr(c, "MAX_SESSIONS", 1)
        h, o, _ = await armed_outlet(c)
        assert o._seen_sessions == {"42"}
        for entity in (POWER, o.ids["session_current"]):
            s = h.states.require(entity)
            h.states.set(
                entity, s.state, dict(s.attributes, transaction_id=43), fire=False
            )
        result = await o.async_request_power(6900)
        assert not h.services.calls
        assert result.reason == "session_history_full"
        assert o._history_full

    asyncio.run(run())


@pytest.mark.parametrize(
    "prior",
    ["Charging", "Faulted", "Reserved", "Unavailable", "SuspendedEV", "SuspendedEVSE"],
)
def test_delayed_preparing_retires_previous_session(
    built_component: tuple[Path, Any], prior: str
) -> None:
    async def run() -> None:
        h, o, _ = await armed_outlet(built_component[1])
        status = o.ids["status"]
        h.states.set(status, prior)
        previous = h.states.require(status)
        h.states.set(status, "Occupied", fire=False)
        h.bus.fire(
            "state_changed",
            {
                "entity_id": status,
                "old_state": previous,
                "new_state": FakeState(state="Preparing", attributes={}),
            },
        )
        o.set_manual_armed(True)
        await o.async_request_power(6900)
        assert not h.services.calls
        assert "42" in o._closed_sessions

    asyncio.run(run())


@pytest.mark.parametrize("reload_first", [False, True])
def test_disconnect_retires_id_seen_only_in_queue(
    built_component: tuple[Path, Any], reload_first: bool
) -> None:
    async def run() -> None:
        h, o, _ = await armed_outlet(built_component[1])
        attrs = dict(h.states.require(POWER).attributes, transaction_id=43)
        h.bus.fire(
            "state_changed",
            {
                "entity_id": POWER,
                "new_state": FakeState(state="6900", attributes=attrs),
            },
        )
        assert "43" in o._seen_sessions
        if reload_first:
            await h.config_entries.async_reload(o.entry.entry_id)
            o = o.entry.runtime_data
        h.states.set(o.ids["status"], "Available")
        h.states.set(o.ids["status"], "Occupied")
        h.states.set(POWER, "6900", attrs)
        current = o.ids["session_current"]
        h.states.set(
            current, "10", dict(h.states.require(current).attributes, transaction_id=43)
        )
        o.set_manual_armed(True)
        await o.async_request_power(6900)
        assert not h.services.calls
        assert "43" in o._closed_sessions
        for entity in (current, POWER):
            source = h.states.require(entity)
            h.states.set(
                entity, source.state, dict(source.attributes, transaction_id=44)
            )
        o.set_manual_armed(True)
        await o.async_request_power(6900)
        assert h.services.calls == [
            ("number", "set_value", {"entity_id": POWER, "value": 6900})
        ]

    asyncio.run(run())


@pytest.mark.parametrize("prior", ["Available", "Finishing"])
def test_delayed_plug_event_preserves_active_session(
    built_component: tuple[Path, Any],
    prior: str,
) -> None:
    async def run() -> None:
        h, o, _ = await armed_outlet(built_component[1])
        status = o.ids["status"]
        assert h.states.require(status).state == "Charging"
        # A queued attribute update repeats Preparing after the plug event.
        for previous in (prior, "Preparing"):
            h.bus.fire(
                "state_changed",
                {
                    "entity_id": status,
                    "old_state": FakeState(state=previous),
                    "new_state": FakeState(state="Preparing"),
                },
            )
        assert not o.manual_armed
        assert "42" not in o._closed_sessions
        o.set_manual_armed(True)
        await o.async_request_power(6900)
        assert h.services.calls == [
            ("number", "set_value", {"entity_id": POWER, "value": 6900})
        ]

    asyncio.run(run())


def test_history_bound_rechecked_after_queue(
    built_component: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        c = built_component[1]
        monkeypatch.setattr(c, "MAX_SESSIONS", 1)
        h, o, _ = await armed_outlet(c)
        current = o.ids["session_current"]
        h.states.set(current, "unavailable")
        o.set_manual_armed(True)
        async with o.adapter._lock:
            task = asyncio.create_task(o.async_request_power(6900))
            await asyncio.sleep(0)
            assert not task.done()
            # This source cannot authorize a write but still consumes history.
            h.states.set(current, "unavailable", {"transaction_id": 43}, fire=False)
            assert not o._history_full
        result = await task
        assert o._history_full
        assert result.reason == "session_history_full"
        assert not h.services.calls

    asyncio.run(run())


@pytest.mark.parametrize("guard", ["off", "unknown", None])
def test_arming_without_handover_raises(
    built_component: tuple[Path, Any], guard: str | None
) -> None:
    async def run() -> None:
        hass, outlet, entities = await armed_outlet(built_component[1])
        if guard is None:
            hass.states.remove(GUARD)
        else:
            hass.states.set(GUARD, guard)
        outlet._history_full = True
        with pytest.raises(FakeHomeAssistantError, match="guard_not_on"):
            await entities["manual_control"].async_turn_on()
        assert not outlet.manual_armed
        # Disarming must always succeed.
        await entities["manual_control"].async_turn_off()

    asyncio.run(run())


def test_failed_limit_raises_once_and_is_logged(
    built_component: tuple[Path, Any], caplog: pytest.LogCaptureFixture
) -> None:
    async def run() -> None:
        hass, outlet, entities = await armed_outlet(built_component[1])
        hass.services.fail = True
        with pytest.raises(FakeHomeAssistantError, match="unknown outcome"):
            await entities["power_limit_request"].async_set_native_value(7000.0)
        assert len(hass.services.calls) == 1
        assert outlet.last_record.state == "unknown"
        assert outlet.last_record.sent_watts == 6900
        assert "TimeoutError: simulated HA service timeout" in caplog.text

    asyncio.run(run())


@pytest.mark.parametrize("ambiguous_limit", [False, True])
def test_disabled_second_plug_prevents_guessing(
    built_component: tuple[Path, Any], ambiguous_limit: bool
) -> None:
    from dataclasses import replace

    hass = FakeHomeAssistant()
    ents = _setup_matter_device(hass)
    plug = ents["plug"]
    hass.entity_registry.add(
        replace(
            plug,
            id="second",
            entity_id="binary_sensor.second",
            unique_id="plug2",
            disabled=True,
        )
    )
    if ambiguous_limit:
        hass.entity_registry.add(
            replace(
                ents["current_limit"],
                id="meter",
                domain="sensor",
                entity_id="sensor.limit",
                unique_id="meter",
            )
        )
    flow = importlib.import_module("custom_components.chargeutils.config_flow")
    setup = flow.ChargeutilsFlow()
    setup.hass = hass
    form = asyncio.run(setup.async_step_matter())
    options = form["data_schema"].schema["plug"].config.options
    assert [item["value"] for item in options] == [plug.entity_id]
    result = asyncio.run(setup.async_step_matter({"plug": plug.entity_id}))
    assert result["type"] == "form"
    assert result["step_id"] == "measurements"
    assert all(key.description is None for key in result["data_schema"].schema)


@pytest.mark.parametrize("change", ["device", "replacement", "measurement"])
def test_open_setup_pins_outlet_and_measurements(
    built_component: tuple[Path, Any], change: str
) -> None:
    from dataclasses import replace

    hass = FakeHomeAssistant()
    ents = _setup_matter_device(hass)
    plug = ents["plug"]
    registry = hass.entity_registry
    flow = importlib.import_module("custom_components.chargeutils.config_flow")
    setup = flow.ChargeutilsFlow()
    setup.hass = hass
    if change == "measurement":
        registry.add(
            replace(plug, id="second", entity_id="binary_sensor.second", unique_id="p2")
        )
    asyncio.run(setup.async_step_matter())
    if change == "device":
        hass.device_registry.add(FakeDevice(id="other", name="Garage"))
        for item in ents.values():
            registry.add(replace(item, device_id="other"))
    elif change == "replacement":
        del registry.entities[plug.id]
        registry.add(replace(plug, id="new", unique_id="replacement"))
    result = asyncio.run(setup.async_step_matter({"plug": plug.entity_id}))
    if change == "measurement":
        assert result["step_id"] == "measurements"
        supply = ents["supply"]
        del registry.entities[supply.id]
        registry.add(replace(supply, id="new", unique_id="replacement"))
        result = asyncio.run(
            setup.async_step_measurements(
                {"charging": ents["charging"].entity_id, "supply": supply.entity_id}
            )
        )
    assert result == {"type": "abort", "reason": "device_changed"}
