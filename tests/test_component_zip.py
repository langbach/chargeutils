"""Offline tests of the built HA component ZIP with fake HA objects.

Tests both OCPP and Matter adapters, per-outlet opt-in manual control,
hand-over guard enforcement, Watt-only enforcement, visible request results,
disabling, reload and simulated restart, without Home Assistant installed.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import sys
import types
from collections.abc import Callable, Mapping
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

    @property
    def last_reported(self) -> datetime:
        return self.last_updated or self.last_changed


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

    async_fire = fire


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

    def is_state(self, entity_id: str, state: str) -> bool:
        current = self.get(entity_id)
        return current is not None and current.state == state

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

    def async_get_entry(self, entry_id: str) -> FakeConfigEntry | None:
        return self.entries.get(entry_id)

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
        KILO_WATT = "kW"

    class UnitOfEnergy(StrEnum):
        KILO_WATT_HOUR = "kWh"

    class UnitOfElectricCurrent(StrEnum):
        AMPERE = "A"

    const.STATE_UNAVAILABLE = "unavailable"  # type: ignore[attr-defined]
    const.Platform = Platform  # type: ignore[attr-defined]
    const.UnitOfPower = UnitOfPower  # type: ignore[attr-defined]
    const.UnitOfEnergy = UnitOfEnergy  # type: ignore[attr-defined]
    const.UnitOfElectricCurrent = UnitOfElectricCurrent  # type: ignore[attr-defined]

    core.callback = lambda fn: fn  # type: ignore[attr-defined]

    class _BaseFlow:
        domain: str | None
        hass: FakeHomeAssistant
        config_entry: FakeConfigEntry

        def __init_subclass__(cls, domain: str | None = None, **kwargs: Any) -> None:
            cls.domain = domain

        @staticmethod
        def add_suggested_values_to_schema(
            schema: _Schema, values: dict[str, Any]
        ) -> _Schema:
            for key in schema.schema:
                if key.schema in values:
                    key.description = {"suggested_value": values[key.schema]}
            return schema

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

    monkeypatch.setattr(
        er,
        "EVENT_ENTITY_REGISTRY_UPDATED",
        "entity_registry_updated",
        raising=False,
    )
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
    monkeypatch.setattr(
        event_mod,
        "async_track_state_change_event",
        async_track_state_change_event,
        raising=False,
    )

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
        options: list[dict[str, str]] | list[str]
        translation_key: str | None = None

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

    monkeypatch.setattr(
        coord_mod,
        "DataUpdateCoordinator",
        DataUpdateCoordinator,
        raising=False,
    )
    coord_mod.CoordinatorEntity = CoordinatorEntity  # type: ignore[attr-defined]

    class SensorDeviceClass(StrEnum):
        ENUM = "enum"
        POWER = "power"
        ENERGY = "energy"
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
    """Build, extract and import the real distribution ZIP."""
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
        for language, labels in (
            (da, ("Hvile", "Oplader", "Aflader")),
            (en, ("Idle", "Charging", "Discharging")),
        ):
            state = language["entity"]["sensor"]["charging_activity"]["state"]
            assert state == dict(
                zip(("idle", "charging", "discharging"), labels, strict=True)
            )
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

        # 2. No calls with a missing, off, unknown or unavailable guard.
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

        # Fresh confirmation and measured power after dispatch.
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
        trace = entry.runtime_data.traces.records[-1]
        assert trace["steps"][0]["unit"] == "A"
        assert trace["steps"][-1]["source_at"] == now.isoformat()
        assert trace["steps"][-1]["value"] == 10000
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
        duplicate = await o.async_request_switch(c.Action.START)
        assert duplicate.state == "not_sent"
        (trace,) = o.traces.records
        assert trace["last_step"] == "ordering"
        assert trace["reason"] == trace["detail"] == duplicate.reason == "superseded"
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


def _register_source(
    hass: FakeHomeAssistant,
    entity_id: str,
    state: str,
    unit: str | None = None,
    *,
    platform: str = "charger",
    device: str | None = "garage",
) -> FakeRegistryEntry:
    item = FakeRegistryEntry(
        id=f"uid-{entity_id}",
        entity_id=entity_id,
        domain=entity_id.split(".")[0],
        platform=platform,
        unique_id=entity_id,
        device_id=device,
    )
    hass.states.set(entity_id, state, {"unit_of_measurement": unit} if unit else {})
    return hass.entity_registry.add(item)


async def _mapped_outlet(
    hass: FakeHomeAssistant, component: Any, **values: Any
) -> FakeConfigEntry:
    module = importlib.import_module("custom_components.chargeutils.config_flow")
    setup = module.ChargeutilsFlow()
    setup.hass = hass
    assert "entities" in (await setup.async_step_user())["menu_options"]
    form = await setup.async_step_entities()
    schema = form["data_schema"].schema
    assert schema["connected"].config.domain == ["binary_sensor", "sensor"]
    assert schema["limit"].config.domain == ["sensor", "number"]
    assert schema["limit_scope"].config.options == ["outlet", "site"]
    result = await setup.async_step_entities(values)
    assert result["type"] == "create_entry", result.get("errors")
    entry = FakeConfigEntry(
        entry_id="mapped",
        unique_id=setup._unique_id,
        title=result["title"],
        data=result["data"],
        # Even stale options cannot enable manual control on a mapping.
        options={"manual_enabled": True, "manual_guard": "input_boolean.manual"},
    )
    options = module.ChargeutilsOptionsFlow()
    options.config_entry = entry
    assert (await options.async_step_init())["reason"] == "read_only"
    hass.config_entries.register_component(component)
    hass.config_entries.entries[entry.entry_id] = entry
    assert await component.async_setup_entry(hass, entry)
    assert not entry.runtime_data.manual_configured
    return entry


async def _reject_mapped_tagged_start(
    hass: FakeHomeAssistant, entry: FakeConfigEntry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale but otherwise valid start button must fail the backend check."""
    from unittest.mock import Mock

    register = Mock()
    service = types.ModuleType("homeassistant.helpers.service")
    monkeypatch.setattr(
        service, "async_register_admin_service", register, raising=False
    )
    monkeypatch.setitem(sys.modules, "homeassistant.helpers.service", service)
    monkeypatch.setattr(
        sys.modules["homeassistant.helpers"], "config_validation", Mock(), raising=False
    )
    for name in ("All", "Length"):
        monkeypatch.setattr(sys.modules["probatio"], name, Mock(), raising=False)
    loaded = object()
    monkeypatch.setattr(
        sys.modules["homeassistant.config_entries"],
        "ConfigEntryState",
        types.SimpleNamespace(LOADED=loaded),
        raising=False,
    )
    monkeypatch.setattr(entry, "state", loaded, raising=False)
    button = _register_source(hass, "button.start", "unknown", platform="chargeutils")
    button.translation_key = "start_charging"
    monkeypatch.setattr(button, "config_entry_id", entry.entry_id, raising=False)

    tagged = importlib.import_module("custom_components.chargeutils.tagged_start")
    tagged.register(hass)
    register.assert_called_once()
    assert register.call_args.args[:3] == (hass, "chargeutils", "start_transaction")
    start = register.call_args.args[3]
    call = types.SimpleNamespace(data={"outlet": button.entity_id, "id_tag": "test"})
    events: list[Any] = []
    hass.bus.async_listen("chargeutils_request", events.append)
    history = list(entry.runtime_data.traces.records)
    with monkeypatch.context() as patch:
        patch.setattr(entry, "runtime_data", object())
        with pytest.raises(FakeHomeAssistantError, match="loaded OCPP outlet"):
            await start(call)
    with pytest.raises(FakeHomeAssistantError, match="loaded OCPP outlet"):
        await start(call)
    assert list(entry.runtime_data.traces.records) == history
    trace = events[-1].data
    assert trace["last_step"] == "target"
    assert trace["outcome"] == "not_sent"
    assert trace["steps"][0]["caller"] == "chargeutils.start_transaction"
    assert "id_tag" not in json.dumps(trace)
    with monkeypatch.context() as patch:
        patch.setitem(entry.data, "backend", "ocpp")
        with pytest.raises(FakeHomeAssistantError, match="No matching idle"):
            await start(call)
        patch.setattr(entry.runtime_data, "target", None)
        with pytest.raises(FakeHomeAssistantError, match="No matching idle"):
            await start(call)
        patch.delattr(entry.runtime_data, "target")
        with pytest.raises(FakeHomeAssistantError, match="No matching idle"):
            await start(call)
        patch.delattr(entry.runtime_data, "traces")
        with pytest.raises(FakeHomeAssistantError, match="No matching idle"):
            await start(call)
    assert len(events) == 6


def test_mapping_shaped_after_v2c(
    built_component: tuple[Path, Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Shaped after V2C. A paused switch is never a control path."""
    from unittest.mock import AsyncMock

    _, component = built_component
    hass = FakeHomeAssistant()
    call = AsyncMock(side_effect=AssertionError("Unexpected HA service call"))
    monkeypatch.setattr(hass.services, "async_call", call)
    _register_source(hass, "binary_sensor.connected", "on")
    _register_source(hass, "binary_sensor.charging", "off")
    switch = _register_source(hass, "switch.paused", "on")
    _register_source(hass, "number.max_intensity", "16", "A")
    _register_source(hass, "sensor.power", "0", "W")
    _register_source(hass, "sensor.energy", "1234", "Wh")
    hass.states.set("input_boolean.manual", "on")

    async def run() -> None:
        entry = await _mapped_outlet(
            hass,
            component,
            connected="binary_sensor.connected",
            charging="binary_sensor.charging",
            enabled="switch.paused",
            inverted=True,
            limit="number.max_intensity",
            limit_scope="outlet",
            phases="3",
            voltage=240,
            power="sensor.power",
            energy="sensor.energy",
        )
        entities = _all_entities(hass, entry)
        assert set(entities) == {
            "connected",
            "charging",
            "enabled",
            "charging_activity",
            "current_limit",
            "power_limit",
            "power",
            "energy",
        }
        assert entities["connected"].is_on is True
        assert entities["charging"].is_on is False
        assert entities["enabled"].is_on is False
        assert entities["current_limit"].native_value == 16
        assert entities["power_limit"].native_value == 11.52
        assert entities["power"].native_value == 0
        assert entities["energy"].native_value == 1.234
        assert entities["energy"]._attr_native_unit_of_measurement == "kWh"
        assert entities["power_limit"]._attr_native_unit_of_measurement == "kW"
        with monkeypatch.context() as patch:
            patch.setattr(entry.runtime_data, "data", None)
            for key in ("current_limit", "power_limit", "power", "energy"):
                assert entities[key].native_value is None
        hass.states.set("switch.paused", "off")
        hass.states.set("binary_sensor.charging", "on")
        hass.states.set("sensor.power", "5600", {"unit_of_measurement": "W"})
        assert entities["enabled"].is_on is True
        assert entities["charging"].is_on is True
        assert entities["power"].native_value == 5.6
        activity = entities["charging_activity"]
        assert activity.native_value == "charging"
        hass.states.remove("number.max_intensity")
        assert entities["power_limit"].available
        assert entities["power_limit"].native_value is None
        assert entities["current_limit"].native_value is None
        hass.states.remove("binary_sensor.connected")
        assert entities["connected"].available
        assert entities["connected"].is_on is None
        assert activity.native_value is None
        assert entities["power"].native_value == 5.6
        switch.entity_id = "switch.renamed"
        hass.bus.fire("entity_registry_updated", {"entity_id": switch.entity_id})
        hass.states.set("switch.renamed", "on")
        assert entities["enabled"].is_on is False
        assert await hass.config_entries.async_reload(entry.entry_id)
        outlet = entry.runtime_data
        with pytest.raises(FakeHomeAssistantError, match="not_configured"):
            outlet.arm()
        assert (await outlet.async_request_current(6000)).reason == "not_configured"
        assert (await outlet.async_request_power(3000)).reason == "not_configured"
        for action in (component.Action.START, component.Action.STOP):
            record = await outlet.async_request_switch(action)
            assert record.reason == "not_configured"
        with caplog.at_level(logging.INFO, logger="chargeutils"):
            await _reject_mapped_tagged_start(hass, entry, monkeypatch)
        assert "target=button.start" in caplog.text
        assert f"target={{'station': '{outlet.target.station}'" in caplog.text
        assert await component.async_unload_entry(hass, entry)

    asyncio.run(run())
    call.assert_not_called()


def test_mapping_shaped_after_wallbox(built_component: tuple[Path, Any]) -> None:
    """Shaped after Wallbox. The simulated paused switch is on for resume."""
    _, component = built_component
    hass = FakeHomeAssistant()
    status = _register_source(hass, "sensor.status_description", "Paused")
    _register_source(hass, "switch.paused", "on")
    _register_source(hass, "number.max_charging_current", "7", "A")
    entry = asyncio.run(
        _mapped_outlet(
            hass,
            component,
            connected=status.entity_id,
            connected_states="Paused, Charging, Waiting for car",
            charging_states="Charging",
            enabled="switch.paused",
            limit="number.max_charging_current",
            limit_scope="outlet",
        )
    )
    entities = _all_entities(hass, entry)
    assert entities["connected"].is_on is True
    assert entities["charging"].is_on is False
    assert entities["enabled"].is_on is True
    assert entities["current_limit"].native_value == 7
    assert entities["power_limit"].native_value is None
    hass.states.set(status.entity_id, "Charging")
    assert entities["charging"].is_on is True
    hass.states.set(status.entity_id, "unavailable")
    assert entities["connected"].available
    assert entities["connected"].is_on is None
    assert entities["charging"].is_on is None
    hass.states.set(status.entity_id, "Waiting for car")
    assert entities["connected"].is_on is True
    del hass.entity_registry.entities[status.id]
    hass.bus.fire("entity_registry_updated", {"entity_id": status.entity_id})
    assert entities["connected"].is_on is None
    assert entities["charging_activity"].native_value is None
    assert not hass.services.calls


@pytest.mark.parametrize("scope", ["site", "outlet"])
def test_mapping_shaped_after_zaptec(
    built_component: tuple[Path, Any], scope: str
) -> None:
    """Shaped after Zaptec, with a synthetic site limit on a separate device."""
    _, component = built_component
    hass = FakeHomeAssistant()
    status = _register_source(hass, "sensor.charger_operation_mode", "Charging")
    site = _register_source(hass, "sensor.site_limit", "32", device="site")
    charger = _register_source(hass, "number.charger_max_current", "16", "A")
    entry = asyncio.run(
        _mapped_outlet(
            hass,
            component,
            connected=status.entity_id,
            connected_states="Connected,Charging",
            charging=status.entity_id,
            charging_states="Charging",
            limit=site.entity_id if scope == "site" else charger.entity_id,
            limit_scope=scope,
            limit_unit="A",
        )
    )
    entities = _all_entities(hass, entry)
    assert entities["charging"].is_on is True
    assert entities["enabled"].is_on is None
    if scope == "site":
        assert "current_limit" not in entities and "power_limit" not in entities
        assert entities["site_current_limit"].native_value == 32
        assert entities["site_power_limit"].native_value is None
        hass.states.set(site.entity_id, "6400", {"unit_of_measurement": "W"})
        assert entities["site_current_limit"].native_value is None
        assert entities["site_power_limit"].native_value == 6.4
        assert entry.runtime_data.data.snapshot.current_limit_ma is None
    else:
        assert "site_current_limit" not in entities
        assert entities["current_limit"].native_value == 16
        hass.states.set(site.entity_id, "0")
        assert entities["current_limit"].native_value == 16
    assert not hass.services.calls


def test_mapping_validation_and_minimal_entry(
    built_component: tuple[Path, Any],
) -> None:
    _, component = built_component
    hass = FakeHomeAssistant()
    plug = _register_source(hass, "binary_sensor.plug", "off", device=None)
    _register_source(hass, "sensor.status", "Idle")
    _register_source(hass, "sensor.own", "0", platform="chargeutils")
    module = importlib.import_module("custom_components.chargeutils.config_flow")
    setup = module.ChargeutilsFlow()
    setup.hass = hass
    base = {"connected": plug.entity_id}
    cases: list[tuple[dict[str, object], str]] = [
        ({}, "connected"),
        ({"connected": "sensor.status"}, "connected_states"),
        ({**base, "charging": "sensor.status"}, "charging_states"),
        ({**base, "connected_states": "on"}, "connected_states"),
        (
            {"connected": "sensor.status", "connected_states": "unknown"},
            "connected_states",
        ),
        ({**base, "enabled": "sensor.status"}, "enabled"),
        (
            {
                **base,
                "charging": "sensor.status",
                "charging_states": "A, B",
                "idle_states": "A",
            },
            "idle_states",
        ),
        (
            {
                **base,
                "charging": "sensor.status",
                "idle_states": "A",
                "discharging_states": "A",
            },
            "discharging_states",
        ),
        (
            {
                "connected": "sensor.status",
                "connected_states": "A",
                "discharging_states": "B",
            },
            "discharging_states",
        ),
        (
            {
                "connected": "sensor.status",
                "connected_states": "A",
                "disconnected_states": "A",
            },
            "disconnected_states",
        ),
        ({**base, "power": "sensor.own"}, "power"),
        ({**base, "power": "sensor.missing"}, "power"),
        ({**base, "limit": "sensor.status"}, "limit_scope"),
        ({**base, "power": "sensor.status", "energy": "sensor.status"}, "energy"),
        ({**base, "voltage": 0}, "voltage"),
    ]
    for values, error_key in cases:
        result = asyncio.run(setup.async_step_entities(values))
        assert error_key in result["errors"]
        for key in result["data_schema"].schema:
            if key.schema in values:
                assert key.description == {"suggested_value": values[key.schema]}
    entry = asyncio.run(_mapped_outlet(hass, component, **base, phases=None))
    assert entry.data["mapping"]["phases"] is None
    assert entry.unique_id == plug.id
    entities = _all_entities(hass, entry)
    assert entities["connected"].is_on is False
    assert entities["enabled"].is_on is entities["charging"].is_on is None
    assert "power" not in entities and "energy" not in entities
    del hass.entity_registry.entities[plug.id]
    plug.id = "replacement"
    hass.entity_registry.add(plug)
    assert asyncio.run(setup.async_step_entities(base))["reason"] == "device_changed"


async def _control_mapping(
    component: Any, hass: FakeHomeAssistant, **values: Any
) -> tuple[Any, dict[str, Any]]:
    """Exercise setup, hand-over, opt-in and reload using only the packaged code."""
    module = importlib.import_module("custom_components.chargeutils.config_flow")
    setup = module.ChargeutilsFlow()
    setup.hass = hass
    _register_source(hass, "binary_sensor.connected", "on")
    hass.states.set("input_boolean.manual", "on")
    await setup.async_step_entities()
    result = await setup.async_step_entities(
        {"connected": "binary_sensor.connected", **values}
    )
    assert result["type"] == "create_entry", result.get("errors")
    entry = FakeConfigEntry(
        entry_id="control",
        unique_id=setup._unique_id,
        title=result["title"],
        data=result["data"],
    )
    hass.config_entries.register_component(component)
    hass.config_entries.entries[entry.entry_id] = entry
    assert await component.async_setup_entry(hass, entry)
    assert "manual_control" not in _all_entities(hass, entry)
    with pytest.raises(FakeHomeAssistantError, match="not_configured"):
        entry.runtime_data.arm()
    await entry.runtime_data.async_request_current(10000)
    await entry.runtime_data.async_request_switch(component.Action.START)
    options = module.ChargeutilsOptionsFlow()
    options.config_entry = entry
    options.hass = hass
    form = await options.async_step_init()
    assert set(k.schema for k in form["data_schema"].schema) == {
        "manual_enabled",
        "manual_guard",
    }
    invalid = await options.async_step_init(
        {"manual_enabled": True, "manual_guard": "binary_sensor.connected"}
    )
    assert invalid["errors"] == {"manual_guard": "invalid_guard"}
    result = await options.async_step_init(
        {"manual_enabled": True, "manual_guard": "input_boolean.manual"}
    )
    assert result["type"] == "create_entry"
    entry.options = result["data"]
    assert await hass.config_entries.async_reload(entry.entry_id)
    outlet = entry.runtime_data
    entities = _all_entities(hass, entry)
    assert outlet.manual_configured and not outlet.manual_armed
    for key in ("start_charging", "stop_charging", "phases_1", "clear_limit"):
        if key in entities:
            with pytest.raises(FakeHomeAssistantError, match="manual_disabled"):
                await entities[key].async_press()
    if "current_limit_request" in entities:
        with pytest.raises(FakeHomeAssistantError, match="manual_disabled"):
            await entities["current_limit_request"].async_set_native_value(10.0)
    assert not hass.services.calls
    await entities["manual_control"].async_turn_on()
    assert not hass.services.calls
    return outlet, entities


@pytest.mark.parametrize("inverted", [True, False], ids=["V2C", "Wallbox"])
def test_mapped_switch_directions(
    built_component: tuple[Path, Any], inverted: bool
) -> None:
    """Shaped after V2C and Wallbox, with opposite meanings of paused."""
    hass = FakeHomeAssistant()
    _register_source(hass, "switch.paused", "on" if inverted else "off")

    async def run() -> None:
        outlet, entities = await _control_mapping(
            built_component[1],
            hass,
            enabled="switch.paused",
            charge_control="switch.paused",
            inverted=inverted,
        )
        assert "current_limit_request" not in entities
        await entities["start_charging"].async_press()
        assert entities["last_request"].native_value == "pending"
        expected = "off" if inverted else "on"
        assert hass.services.calls == [
            ("switch", f"turn_{expected}", {"entity_id": "switch.paused"})
        ]
        hass.states.set("switch.paused", expected)
        assert entities["enabled"].is_on
        assert entities["last_request"].native_value == "confirmed"
        await entities["stop_charging"].async_press()
        assert hass.services.calls[-1][1] == ("turn_on" if inverted else "turn_off")
        hass.states.set("input_boolean.manual", "off")
        hass.states.set("input_boolean.manual", "on")
        assert not outlet.manual_armed
        with pytest.raises(FakeHomeAssistantError, match="manual_disabled"):
            await entities["start_charging"].async_press()
        assert len(hass.services.calls) == 2

    asyncio.run(run())


def test_mapped_nrgkick_control(built_component: tuple[Path, Any]) -> None:
    """Shaped after NRGkick. Only a fresh current setting confirms the limit."""
    hass = FakeHomeAssistant()
    _register_source(hass, "switch.charging_enabled", "off")
    _register_source(hass, "number.current_set", "10", "A")
    _register_source(hass, "number.phase_count", "3")
    _register_source(hass, "sensor.power", "0", "W")
    attrs = {"min": 6, "max": 16, "step": 1, "unit_of_measurement": "A"}
    hass.states.set("number.current_set", "10", attrs)

    async def run() -> None:
        outlet, entities = await _control_mapping(
            built_component[1],
            hass,
            charge_control="switch.charging_enabled",
            limit_control="number.current_set",
            control_scope="outlet",
            active_phases="number.phase_count",
            phase_control="number.phase_count",
            voltage=230,
            power="sensor.power",
        )
        assert entities["active_phases"].native_value == 3
        assert entities["current_limit_request"].native_value == 10
        power = entities["power_limit_request_kw"]
        assert power.available and power._attr_native_unit_of_measurement == "kW"
        assert (power.native_min_value, power.native_max_value) == (4.14, 11.04)
        assert power.native_step == 0.69 and power.native_value == 6.9
        await power.async_set_native_value(7.0)
        assert hass.services.calls == [
            ("number", "set_value", {"entity_id": "number.current_set", "value": 10})
        ]
        assert outlet.last_record.state == "pending"
        stamp = datetime.now(UTC).isoformat()
        hass.states.set(
            "sensor.power", "6950", {"unit_of_measurement": "W", "measured_at": stamp}
        )
        assert outlet.last_record.power_evidence == "above_limit"
        assert outlet.last_record.state == "pending"
        hass.states.set("number.current_set", "10.0", attrs)
        assert outlet.last_record.state == "confirmed"
        await entities["phases_1"].async_press()
        assert hass.services.calls[-1][2] == {
            "entity_id": "number.phase_count",
            "value": 1,
        }
        hass.states.set("number.phase_count", "1")
        assert outlet.last_record.state == "confirmed"
        assert entities["active_phases"].native_value == 1
        await entities["start_charging"].async_press()
        assert hass.services.calls[-1][2] == {"entity_id": "switch.charging_enabled"}
        hass.services.fail = True
        with pytest.raises(FakeHomeAssistantError, match="rejected"):
            await entities["clear_limit"].async_press()
        assert outlet.last_record.ha_reply == "rejected"

    asyncio.run(run())


def test_mapped_go_e_control(built_component: tuple[Path, Any]) -> None:
    """Shaped after go-e. The auto setting cannot supply a phase count."""
    hass = FakeHomeAssistant()
    _register_source(hass, "number.amp", "8", "A")
    hass.states.require("number.amp").attributes.update(min=6, max=32, step=1)
    _register_source(hass, "select.psm", "0")
    options = {"options": ["0", "1", "2"]}
    hass.states.set("select.psm", "0", options)

    async def run() -> None:
        outlet, entities = await _control_mapping(
            built_component[1],
            hass,
            limit_control="number.amp",
            control_scope="outlet",
            active_phases="select.psm",
            phase_control="select.psm",
            phase_one="1",
            phase_three="2",
            voltage=230,
        )
        assert entities["active_phases"].native_value is None
        assert (await outlet.async_request_power(6900)).reason == "unknown_phases"
        assert not hass.services.calls
        await entities["phases_3"].async_press()
        assert hass.services.calls == [
            ("select", "select_option", {"entity_id": "select.psm", "option": "2"})
        ]
        hass.states.set("select.psm", "2", options)
        assert entities["active_phases"].native_value == 3
        assert outlet.last_record.state == "confirmed"
        await entities["current_limit_request"].async_set_native_value(12)
        phase_trace = outlet.traces.records[-1]
        assert phase_trace["steps"][0]["caller"] == "button"
        assert any(
            step.get("mapping") == {"1": "1", "3": "2"} for step in phase_trace["steps"]
        )
        assert phase_trace["steps"][-1]["reading"] == "phase_setting"
        assert phase_trace["steps"][-1]["value"] == 3
        assert hass.services.calls[-1][2] == {"entity_id": "number.amp", "value": 12}

    asyncio.run(run())


def test_mapped_zaptec_control(built_component: tuple[Path, Any]) -> None:
    """Shaped after Zaptec. The installation limit is always read-only."""
    hass = FakeHomeAssistant()
    _register_source(hass, "number.installation", "32", "A")
    _register_source(hass, "number.charger", "8", "A")
    hass.states.require("number.charger").attributes.update(min=6, max=16, step=1)
    module = importlib.import_module("custom_components.chargeutils.config_flow")
    setup = module.ChargeutilsFlow()
    setup.hass = hass

    async def run() -> None:
        outlet, entities = await _control_mapping(
            built_component[1],
            hass,
            limit="number.installation",
            limit_scope="site",
            limit_control="number.charger",
            control_scope="outlet",
            limit_max_age=10,
        )
        assert "start_charging" not in entities
        assert entities["site_current_limit"].native_value == 32
        assert entities["current_limit_request"].native_value == 8
        await entities["clear_limit"].async_press()
        assert hass.services.calls == [
            ("number", "set_value", {"entity_id": "number.charger", "value": 16})
        ]
        hass.states.set("number.installation", "16", {"unit_of_measurement": "A"})
        assert outlet.last_record.state == "pending"
        now = datetime.now(UTC) + timedelta(seconds=11)
        outlet._clock = lambda: now
        outlet._expire_sources(now)
        assert entities["site_current_limit"].native_value is None
        assert entities["current_limit_request"].native_value == 8
        retry = await setup.async_step_entities(
            {
                "connected": "binary_sensor.connected",
                "limit_control": "number.installation",
                "control_scope": "site",
                "limit_control_max_age": 0,
            }
        )
        assert retry["errors"] == {
            "control_scope": "outlet_only",
            "limit_control_max_age": "invalid_age",
        }

    asyncio.run(run())


def test_mapped_native_watts_and_disabling(built_component: tuple[Path, Any]) -> None:
    hass = FakeHomeAssistant()
    _register_source(hass, "number.watts", "4000", "W")
    attrs = {"min": 1000, "max": 7600, "step": 100, "unit_of_measurement": "W"}
    hass.states.set("number.watts", "4000", attrs)

    async def run() -> None:
        outlet, entities = await _control_mapping(
            built_component[1],
            hass,
            limit_control="number.watts",
            control_scope="outlet",
        )
        assert "current_limit_request" not in entities
        power = entities["power_limit_request_kw"]
        assert power.native_value == 4 and power.native_step == 0.1
        await power.async_set_native_value(4.59)
        assert hass.services.calls == [
            ("number", "set_value", {"entity_id": "number.watts", "value": 4500})
        ]
        hass.states.set("number.watts", "4500", attrs, fire=False)
        outlet._expire_sources(datetime.now(UTC))
        assert outlet.last_record.state == "confirmed"
        assert outlet.last_record.sent_watts == 4500
        assert outlet.last_record.requested_watts == 4590
        assert (await outlet.async_request_power(7601)).reason == "out_of_range"
        entry = outlet.entry
        entry.options["manual_enabled"] = False
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert "manual_control" not in _all_entities(hass, entry)
        for instance in (outlet, entry.runtime_data):
            await instance.async_request_power(5000)
        assert len(hass.services.calls) == 1

    asyncio.run(run())


@pytest.mark.parametrize(
    ("age", "elapsed", "dated", "expected"),
    [(10, 30, True, None), (120, 90, True, "charging"), (120, 90, False, None)],
)
def test_activity_uses_role_age(
    built_component: tuple[Path, Any],
    age: int,
    elapsed: int,
    dated: bool,
    expected: str | None,
) -> None:
    hass = FakeHomeAssistant()
    _register_source(hass, "binary_sensor.plug", "on")
    _register_source(hass, "binary_sensor.charging", "on")
    _register_source(hass, "sensor.power", "2300", "W")
    entry = asyncio.run(
        _mapped_outlet(
            hass,
            built_component[1],
            connected="binary_sensor.plug",
            charging="binary_sensor.charging",
            power="sensor.power",
            charging_max_age=10,
            power_kind="import",
            power_max_age=age,
        )
    )
    if dated:
        hass.states.set(
            "sensor.power",
            "2300",
            {"unit_of_measurement": "W", "measured_at": datetime.now(UTC).isoformat()},
        )
    now = datetime.now(UTC) + timedelta(seconds=elapsed)
    outlet = entry.runtime_data
    outlet._clock = lambda: now
    outlet._expire_sources(now)
    entities = _all_entities(hass, entry)
    activity = entities["charging_activity"]
    assert entities["charging"].is_on is None
    assert entities["power"].native_value == (2.3 if elapsed <= age else None)
    assert activity.native_value == expected
    assert activity.native_value == outlet.data.snapshot.charging_activity


def test_phase_change_invalidates_converted_limit(
    built_component: tuple[Path, Any],
) -> None:
    hass = FakeHomeAssistant()
    _register_source(hass, "number.amps", "8", "A")
    _register_source(hass, "sensor.phases", "1")
    attrs = hass.states.require("number.amps").attributes
    attrs.update(min=6, max=16, step=1)

    async def run() -> None:
        outlet, _ = await _control_mapping(
            built_component[1],
            hass,
            limit_control="number.amps",
            control_scope="outlet",
            active_phases="sensor.phases",
            voltage=230,
        )
        result = await outlet.async_request_power(2300)
        assert result.sent_ma == 10000
        hass.states.set("number.amps", "10", attrs, last_updated=result.sent_at)
        assert outlet.last_record.state == "pending"
        hass.states.set("sensor.phases", "3")
        hass.states.set("number.amps", "10", attrs)
        assert outlet.last_record.state == "context_changed"

    asyncio.run(run())


def test_kw_request_missing_data(built_component: tuple[Path, Any]) -> None:
    hass = FakeHomeAssistant()
    watts = _register_source(hass, "number.watts", "4000", "W")
    hass.states.require(watts.entity_id).attributes.update(min=0, max=7600, step=100)

    async def run() -> None:
        outlet, entities = await _control_mapping(
            built_component[1],
            hass,
            limit_control=watts.entity_id,
            control_scope="outlet",
        )
        power = next(
            entity
            for key, entity in entities.items()
            if "request" in key
            and getattr(entity, "_attr_native_unit_of_measurement", None) == "kW"
        )
        outlet.async_set_updated_data(None)
        assert not power.available and power.native_value is None
        assert (power.native_min_value, power.native_max_value) == (0, 0)
        assert power.native_step == 0.001
        for invalid in ("invalid", "NaN", "1.0001"):
            with pytest.raises(FakeHomeAssistantError):
                await power.async_set_native_value(invalid)
        assert not hass.services.calls

    asyncio.run(run())


def test_mapped_registry_disarms_and_keeps_feedback(
    built_component: tuple[Path, Any],
) -> None:
    hass = FakeHomeAssistant()
    control = _register_source(hass, "number.phases", "1")
    _register_source(hass, "select.active", "2")

    async def run() -> None:
        outlet, entities = await _control_mapping(
            built_component[1],
            hass,
            active_phases="select.active",
            phase_control=control.entity_id,
            phase_one="1",
            phase_three="2",
        )
        assert entities["active_phases"].native_value == 3
        control.disabled = True
        outlet.bind(types.SimpleNamespace(data={"entity_id": control.entity_id}))
        assert not outlet.manual_armed
        assert entities["active_phases"].native_value == 3
        with pytest.raises(FakeHomeAssistantError):
            await entities["phases_1"].async_press()
        assert not hass.services.calls

    asyncio.run(run())


def test_mapped_queued_status_and_independent_meter(
    built_component: tuple[Path, Any],
) -> None:
    hass = FakeHomeAssistant()
    _register_source(hass, "sensor.status", "connected")
    _register_source(hass, "sensor.energy", "10", "kWh")
    _register_source(hass, "number.site", "16", "A")
    _register_source(hass, "switch.enable", "off")

    async def run() -> None:
        outlet, _ = await _control_mapping(
            built_component[1],
            hass,
            connected="sensor.status",
            connected_states="connected, charging",
            energy="sensor.energy",
            limit="number.site",
            limit_scope="site",
            charge_control="switch.enable",
        )
        await outlet.async_request_switch(built_component[1].Action.START)
        first = hass.states.require("sensor.status")
        hass.states.set("sensor.status", "charging", fire=False)
        event = {"entity_id": "sensor.status", "new_state": first}
        hass.bus.fire("state_changed", event)
        assert outlet.manual_armed
        for meter in ("sensor.energy", "number.site"):
            hass.states.set(meter, "unavailable")
            assert outlet.manual_armed
            assert outlet.last_record.state == "pending"
        hass.states.set("switch.enable", "on")
        assert outlet.last_record.state == "confirmed"
        event["new_state"] = FakeState("idle")
        hass.bus.fire("state_changed", event)
        assert not outlet.manual_armed
        assert outlet.last_record.state == "context_changed"

    asyncio.run(run())


def test_blank_phase_values(built_component: tuple[Path, Any]) -> None:
    hass = FakeHomeAssistant()
    _register_source(hass, "number.phases", "1")
    outlet, _ = asyncio.run(
        _control_mapping(
            built_component[1],
            hass,
            phase_control="number.phases",
            phase_one="",
            phase_three="",
        )
    )
    assert outlet.data.phase_setting == 1
    assert outlet.entry.data["mapping"]["phase_values"] == ["1", "3"]


@pytest.mark.parametrize(
    ("entity", "attrs", "reason"),
    [
        ("select.phase", {"options": ["1"]}, "unsupported"),
        ("number.phase", {"min": 1, "max": 2, "step": 1}, "out_of_range"),
        ("number.limit", {"unit_of_measurement": "A", "step": 0}, "unsupported"),
    ],
)
def test_mapped_refusal_reason(
    built_component: tuple[Path, Any],
    entity: str,
    attrs: dict[str, Any],
    reason: str,
) -> None:
    hass = FakeHomeAssistant()
    _register_source(hass, entity, "1")
    hass.states.require(entity).attributes.update(attrs)
    clear = entity == "number.limit"
    values = (
        {"limit_control": entity, "control_scope": "outlet"}
        if clear
        else {"phase_control": entity}
    )

    async def run() -> None:
        _, entities = await _control_mapping(built_component[1], hass, **values)
        with pytest.raises(FakeHomeAssistantError, match=reason):
            await entities["clear_limit" if clear else "phases_3"].async_press()
        assert not hass.services.calls

    asyncio.run(run())


def test_legacy_invalid_phase_feedback_on_rebind(
    built_component: tuple[Path, Any],
) -> None:
    hass = FakeHomeAssistant()
    control = _register_source(hass, "number.phases", "1")
    switch = _register_source(hass, "switch.single", "on")
    outlet, _ = asyncio.run(
        _control_mapping(built_component[1], hass, phase_control=control.entity_id)
    )
    # Recreate an entry saved when only the control labels were checked.
    outlet.sources["active_phases"] = switch.id
    control.disabled = True
    hass.bus.fire("entity_registry_updated", {"entity_id": control.entity_id})
    assert not outlet.manual_armed
    assert outlet.data.snapshot.connected
    assert outlet.data.active_phases is None
    assert "phase_control" not in outlet.ids
    assert not hass.services.calls


def test_trace_event_diagnostics_and_logbook(
    built_component: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock

    async def run() -> None:
        hass, outlet, entities = await armed_outlet(built_component[1])
        service = AsyncMock(return_value={"status": "Rejected"})
        monkeypatch.setattr(hass.services, "async_call", service)
        events: list[Any] = []
        hass.bus.async_listen("chargeutils_request", events.append)
        sensor = entities["last_request"]
        await entities["power_limit_request"].async_set_native_value(7000)
        trace_id = sensor.extra_state_attributes["trace_id"]
        assert trace_id and sensor.native_value == "pending"
        assert not events
        record = outlet.last_record
        stamp = record.sent_at + timedelta(seconds=1)
        meter = stamp + timedelta(seconds=1)
        outlet._clock = lambda: meter
        attrs = dict(
            hass.states.require(POWER).attributes,
            confirmed_power=6900,
            source_timestamp=stamp.isoformat(),
        )
        hass.states.set(POWER, "6900", attrs, last_changed=stamp)
        hass.states.set(
            "sensor.garage_power",
            "0",
            {"unit_of_measurement": "W", "source_timestamp": meter.isoformat()},
            last_changed=meter,
        )
        assert sensor.native_value == "confirmed"
        outlet._clock = lambda: record.deadline
        outlet.evaluate_last_request()
        outlet.evaluate_last_request()
        assert len(events) == 1
        data = events[0].data
        assert data["trace_id"] == trace_id
        assert data["last_step"] == sensor.extra_state_attributes["last_step"]
        assert data["steps"][0]["caller"] == "number"
        assert data["steps"][0]["value"] == 7000
        assert data["verdict"] == sensor.native_value == "confirmed"
        assert data["ha_reply"] == "ha_completed"
        assert data["outcome"] == "unknown"
        assert data["protocol_status"] == "not_observed"
        acceptance = sensor.extra_state_attributes["protocol_acceptance"]
        assert data["protocol_status"] == acceptance
        evidence = data["steps"][-1]
        assert evidence["step"] == "confirmation"
        assert evidence["reading"] == "offered_power_w"
        assert evidence["value"] == 6900
        assert evidence["source_at"] == stamp.isoformat()
        assert evidence["measured_power_w"] == 0
        assert evidence["power_source_at"] == meter.isoformat()
        assert evidence["power_evidence"] == "within_limit"

        await entities["manual_control"].async_turn_off()
        await outlet.async_request_power(7000)
        assert len(events) == 2
        refused = events[1].data
        assert refused["trace_id"] != trace_id
        assert refused["trace_id"] == sensor.extra_state_attributes["trace_id"]
        assert refused["last_step"] == "gate"
        assert refused["detail"] == "manual_disabled"
        assert refused["outcome"] == sensor.native_value == "not_sent"
        assert not any(e["step"] == "call" for e in refused["steps"])

        diagnostics = importlib.import_module(
            "custom_components.chargeutils.diagnostics"
        )
        download = diagnostics.async_get_config_entry_diagnostics
        result = await download(hass, outlet.entry)
        assert result == {"requests": [data, refused]}
        json.dumps(result, allow_nan=False)
        result["requests"][0]["steps"].clear()
        assert (await download(hass, outlet.entry))["requests"][0] == data
        assert await download(hass, types.SimpleNamespace(runtime_data=None)) == {
            "requests": []
        }

        logbook = importlib.import_module("custom_components.chargeutils.logbook")
        messages: list[str] = []

        def register(domain: str, event: str, describe: Any) -> None:
            assert (domain, event) == ("chargeutils", "chargeutils_request")
            messages.append(describe(events[0])["message"])

        for lang, label in (("en", "Request"), ("da", "Anmodning")):
            host = types.SimpleNamespace(config=types.SimpleNamespace(language=lang))
            logbook.async_describe_events(host, register)
            assert trace_id in messages[-1] and label in messages[-1]

    asyncio.run(run())


def test_each_superseded_or_interrupted_trace_finishes_once(
    built_component: tuple[Path, Any],
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        events: list[Any] = []
        hass.bus.async_listen("chargeutils_request", events.append)
        first = await outlet.async_request_power(7000)
        hass.services.gate.clear()
        second = asyncio.create_task(outlet.async_request_power(5000))
        await asyncio.sleep(0)
        assert len(events) == 1
        assert events[0].data["trace_id"] == first.as_attributes()["trace_id"]
        assert events[0].data["detail"] == "superseded"
        outlet.close()
        hass.services.gate.set()
        result = await second
        assert len(events) == 2
        assert events[1].data["trace_id"] == result.as_attributes()["trace_id"]
        assert events[1].data["verdict"] == result.state == "context_changed"
        assert events[1].data["ha_reply"] == "ha_completed"

    asyncio.run(run())


def test_trace_keeps_adapter_refusal_step(built_component: tuple[Path, Any]) -> None:
    async def run() -> None:
        _, outlet, entities = await armed_outlet(built_component[1])
        await outlet.async_request_power(1)
        record = outlet.traces.records[-1]
        assert record["reason"] == "out_of_range"
        assert record["last_step"] == "range"
        assert entities["last_request"].extra_state_attributes["last_step"] == "range"

    asyncio.run(run())


def test_unbound_outlet_refuses_before_bind(built_component: tuple[Path, Any]) -> None:
    async def run() -> None:
        component = built_component[1]
        hass, bound, _ = await armed_outlet(component)
        outlet = component.Outlet(hass, bound.entry)
        result = await outlet.async_request_power(7000)
        assert result.ha_reply is component.Handoff.NOT_SENT
        assert result.reason == "not_configured"
        (record,) = outlet.traces.records
        assert record["detail"] == result.reason

    asyncio.run(run())


@pytest.mark.parametrize("source", ["read", "_remember_sources"])
@pytest.mark.parametrize("error", [RuntimeError(), asyncio.CancelledError()])
def test_outlet_early_abort(
    built_component: tuple[Path, Any],
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    error: BaseException,
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])

        def fail() -> None:
            raise error

        owner = outlet.adapter if source == "read" else outlet
        monkeypatch.setattr(owner, source, fail)
        with pytest.raises(type(error)) as caught:
            await outlet.async_request_power(7000)
        assert caught.value is error
        (record,) = outlet.traces.records
        assert record["outcome"] == "not_sent"
        assert record["last_step"] == (
            "cancelled" if isinstance(error, asyncio.CancelledError) else "error"
        )
        assert not hass.services.calls

    asyncio.run(run())


def test_logbook_handles_incomplete_events(built_component: tuple[Path, Any]) -> None:
    logbook = importlib.import_module("custom_components.chargeutils.logbook")
    hass = types.SimpleNamespace(config=types.SimpleNamespace(language="da"))

    def register(domain: str, event: str, describe: Any) -> None:
        data: Mapping[str, object]
        for data in ({}, {"verdict": "future"}, {"outcome": []}):
            message = describe(types.SimpleNamespace(data=data))["message"]
            assert message == "Anmodning · Ukendt"
        missing_id = {"trace_id": None, "outcome": "not_sent"}
        message = describe(types.SimpleNamespace(data=missing_id))["message"]
        assert message == "Anmodning · Ikke sendt"

    logbook.async_describe_events(hass, register)


@pytest.mark.parametrize(
    ("role", "detail"),
    [("current_limit", "not_adjustable"), ("power_limit", "no_session_power")],
)
def test_queued_matter_refusal_detail(
    built_component: tuple[Path, Any], role: str, detail: str
) -> None:
    async def run() -> None:
        hass = FakeHomeAssistant()
        ents = _setup_matter_device(hass, "carport")
        power = hass.entity_registry.add(
            FakeRegistryEntry(
                "watts",
                "number.carport_limit",
                "number",
                "matter",
                "watts",
                "carport",
                translation_key="evse_user_max_charge_power",
            )
        )
        hass.states.set(
            power.entity_id,
            "6900",
            {"unit_of_measurement": "W", "min": 4140, "max": 11040, "step": 1},
        )
        entry = FakeConfigEntry(
            entry_id="test",
            unique_id=ents["plug"].id,
            title="Carport",
            data={
                "backend": "matter",
                "device": "carport",
                "sources": {
                    key: ents[key].id
                    for key in ("plug", "supply", "charging", "current_limit")
                },
            },
            options={
                "manual_enabled": True,
                "manual_guard": GUARD,
                "control_sources": {"power_limit": power.id},
                "profile_type": "W" if role == "power_limit" else "A",
                "phases": 3,
            },
        )
        await built_component[1].async_setup_entry(hass, entry)
        hass.states.set(GUARD, "on")
        outlet = entry.runtime_data
        outlet.arm()
        async with outlet.adapter._lock:
            request = (
                outlet.async_request_power(6900)
                if role == "power_limit"
                else outlet.async_request_current(10000)
            )
            task = asyncio.create_task(request)
            await asyncio.sleep(0)
            assert not task.done()
            hass.states.set(outlet.ids[role], "unavailable", fire=False)
        record = await task
        (trace,) = outlet.traces.records
        assert trace["reason"] == "unsupported"
        assert trace["detail"] == record.reason == detail
        assert not hass.services.calls

    asyncio.run(run())


@pytest.mark.parametrize(
    ("profile", "detail"), [(None, "watt_only_profile"), ("A", "not_adjustable")]
)
def test_queued_ocpp_refusal_detail(
    built_component: tuple[Path, Any], profile: str | None, detail: str
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1], profile)
        hass.states.require(POWER).attributes.pop("charging_rate_unit")
        current = hass.states.require(outlet.ids["session_current"])
        current.attributes["charging_rate_unit"] = "A"
        async with outlet.adapter._lock:
            task = asyncio.create_task(outlet.async_request_current(10000))
            await asyncio.sleep(0)
            assert not task.done()
            current.attributes["charging_rate_unit"] = "W"
        record = await task
        (trace,) = outlet.traces.records
        assert trace["reason"] == "unsupported"
        assert trace["detail"] == record.reason == detail
        assert not hass.services.calls

    asyncio.run(run())


def test_outlet_gate_and_translation(built_component: tuple[Path, Any]) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1], "A")
        await outlet.async_request_phases(3)
        await outlet.async_request_power(6900)
        for trace in outlet.traces.records:
            assert trace["last_step"] == "translation"
            assert trace["steps"][-1]["guard_on"] is True
        hass.states.set(GUARD, "off")
        await outlet.async_request_phases(3)
        gate = outlet.traces.records[-1]["steps"][-1]
        assert gate["step"] == "gate"
        assert gate["guard_on"] is False
        assert not hass.services.calls

    asyncio.run(run())


def test_refusal_does_not_repeat_checks(
    built_component: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        adapter = outlet.adapter
        read = Mock(wraps=adapter.read)
        resolve = Mock(wraps=adapter.resolve_power_limit)
        yielding = Mock(wraps=adapter.yielding)
        monkeypatch.setattr(adapter, "read", read)
        monkeypatch.setattr(adapter, "resolve_power_limit", resolve)
        monkeypatch.setattr(adapter, "yielding", yielding)
        record = await outlet.async_request_power(1)
        assert record.reason == "out_of_range"
        assert read.call_count == 2  # Outlet and adapter admission.
        resolve.assert_called_once()
        assert yielding.call_count == 2  # Handover and admission.
        outlet.set_manual_armed(False)
        read.reset_mock()
        yielding.reset_mock()
        record = await outlet.async_request_power(7000)
        read.assert_called_once()
        yielding.assert_called_once()
        trace = outlet.traces.records[-1]
        assert trace["detail"] == record.reason == "manual_disabled"
        assert trace["reason"] == "unguarded"
        assert trace["steps"][-1]["guard_on"] is True
        assert [s["step"] for s in trace["steps"]].count("gate") == 1
        outlet._history_full = True
        yielding.reset_mock()
        record = await outlet.async_request_power(7000)
        assert record.reason == "session_history_full"
        assert outlet.traces.records[-1]["steps"][-1]["guard_on"] is True
        yielding.assert_not_called()
        assert not hass.services.calls

    asyncio.run(run())


def test_full_history_with_unreadable_guard(
    built_component: tuple[Path, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        outlet.set_manual_armed(False)
        outlet._history_full = True

        def fail() -> datetime:
            raise RuntimeError("guard unavailable")

        monkeypatch.setattr(outlet.adapter, "guard_started_at", fail)
        record = await outlet.async_request_power(7000)
        assert record.reason == "session_history_full"
        trace = outlet.traces.records[-1]
        assert trace["reason"] == "unguarded"
        assert trace["steps"][-1]["guard_on"] is None
        assert not hass.services.calls

    asyncio.run(run())


def test_expiry_error_ends_trace_once(built_component: tuple[Path, Any]) -> None:
    async def run() -> None:
        hass, outlet, _ = await armed_outlet(built_component[1])
        request = await outlet.async_request_power(7000)
        assert hass.timer is not None
        _, expire = hass.timer

        def fail() -> datetime:
            raise RuntimeError("timer failure")

        outlet._clock = fail
        with pytest.raises(RuntimeError, match="timer failure"):
            expire(request.deadline)
        outlet.close()
        (record,) = outlet.traces.records
        assert record["last_step"] == "error"
        assert record["outcome"] == "unknown"
        assert record["ha_reply"] == "ha_completed"

    asyncio.run(run())


def test_preparing_display_keeps_activity_unknown(
    built_component: tuple[Path, Any],
) -> None:
    hass = FakeHomeAssistant()
    _, component = built_component
    status = _setup_ocpp_device(hass)["status"]
    entry = FakeConfigEntry(
        entry_id="test",
        unique_id=status.id,
        title="Garage",
        data={
            "backend": "ocpp",
            "device": status.device_id,
            "sources": {"status": status.id},
        },
        options={"preparing_connected": True},
    )
    assert asyncio.run(component.async_setup_entry(hass, entry))
    entities = _all_entities(hass, entry)
    for phase in ("Preparing", "Finishing"):
        hass.states.set(status.entity_id, phase)
        assert entities["connected"].is_on is True
        assert entry.runtime_data.data.snapshot.connected is None
        assert entry.runtime_data.data.snapshot.charging_activity is None
        assert entities["charging_activity"].available
        assert entities["charging_activity"].native_value is None


def test_native_activity_expiry_and_export_binding(
    built_component: tuple[Path, Any],
) -> None:
    hass = FakeHomeAssistant()
    _, component = built_component
    hass.config_entries.register_component(component)
    items = _setup_ocpp_device(hass)
    status = items["status"]
    export = hass.entity_registry.add(
        FakeRegistryEntry(
            "export",
            "sensor.export",
            "sensor",
            "ocpp",
            "ocpp.dev_garage.conn1.power_active_export.sensor",
            device_id=status.device_id,
        )
    )
    now = datetime.now(UTC)
    hass.states.set(status.entity_id, "Occupied", last_changed=now)
    entry = FakeConfigEntry(
        entry_id="test",
        unique_id=status.id,
        title="Garage",
        data={
            "backend": "ocpp",
            "device": status.device_id,
            "sources": {"status": status.id, "export_power": export.id},
        },
    )
    hass.config_entries.entries[entry.entry_id] = entry
    assert asyncio.run(component.async_setup_entry(hass, entry))
    outlet = entry.runtime_data
    outlet._clock = lambda: now
    activity = _all_entities(hass, entry)["charging_activity"]
    assert activity._attr_unique_id == f"{status.id}_charging_activity"
    assert activity.native_value is None
    attrs = {"unit_of_measurement": "W", "source_timestamp": now.isoformat()}
    hass.states.set(export.entity_id, "0.1", attrs)
    assert activity.native_value == "discharging"
    assert activity.native_value is outlet.data.snapshot.charging_activity
    assert hass.timer is not None
    delay, expire = hass.timer
    assert delay == 60
    now += timedelta(seconds=90)
    expire(now)
    assert activity.native_value is None
    hass.states.set(status.entity_id, "Available", last_changed=now)
    attrs = {**attrs, "source_timestamp": now.isoformat()}
    hass.states.set(export.entity_id, "1", attrs)
    assert activity.native_value is None
    assert hass.timer is not None
    now += timedelta(seconds=60)
    hass.timer[1](now)
    assert activity.native_value == "idle"
    del hass.entity_registry.entities[status.id]
    hass.bus.fire("entity_registry_updated", {"entity_id": status.entity_id})
    assert not activity.available
    assert activity.native_value is None


def test_mapped_activity_lists_and_legacy_entry(
    built_component: tuple[Path, Any],
) -> None:
    hass = FakeHomeAssistant()
    mode = _register_source(hass, "sensor.mode", "Waiting")
    entry = asyncio.run(
        _mapped_outlet(
            hass,
            built_component[1],
            connected=mode.entity_id,
            connected_states="Waiting, In, Out",
            charging_states="In",
            idle_states="Waiting",
            discharging_states="Out",
            disconnected_states="Gone",
        )
    )
    activity = _all_entities(hass, entry)["charging_activity"]
    assert activity.native_value == "idle"
    hass.states.set(mode.entity_id, "Out")
    assert activity.native_value == "discharging"
    hass.states.set(mode.entity_id, "New")
    assert activity.available and activity.native_value is None
    mode.disabled = True
    entry.runtime_data.bind()
    assert activity.native_value is None
    mode.disabled = False
    entry.runtime_data.bind()
    hass.states.set(mode.entity_id, "Gone")
    assert activity.native_value == "idle"
    for name in (
        "idle_states",
        "discharging_states",
        "disconnected_states",
        "power_kind",
    ):
        del entry.data["mapping"][name]
    entry.runtime_data.bind()
    hass.states.set(mode.entity_id, "Out")
    assert activity.native_value is None
    hass.states.set(mode.entity_id, "In")
    assert activity.native_value == "charging"


def test_matter_discharge_and_loss_of_required_binding(
    built_component: tuple[Path, Any],
) -> None:
    _, component = built_component
    hass = FakeHomeAssistant()
    hass.config_entries.register_component(component)
    items = _setup_matter_device(hass)
    plug = items["plug"]
    plug.translation_key = "evse_plug"
    discharge = hass.entity_registry.add(
        FakeRegistryEntry(
            "discharge",
            "binary_sensor.discharge",
            "binary_sensor",
            "matter",
            "discharge",
            device_id=plug.device_id,
            translation_key="evse_discharging_status",
        )
    )
    hass.states.set(discharge.entity_id, "on")
    module = importlib.import_module("custom_components.chargeutils.config_flow")
    flow = module.ChargeutilsFlow()
    flow.hass = hass
    result = asyncio.run(flow.async_step_matter({"plug": plug.entity_id}))
    assert result["data"]["sources"]["discharging"] == discharge.id
    entry = FakeConfigEntry(
        entry_id="test",
        unique_id=plug.id,
        title="Carport",
        data=result["data"],
    )
    hass.config_entries.entries[entry.entry_id] = entry
    assert asyncio.run(component.async_setup_entry(hass, entry))
    activity = _all_entities(hass, entry)["charging_activity"]
    assert activity.available and activity.native_value is None
    hass.states.set(items["charging"].entity_id, "off")
    assert activity.native_value == "discharging"
    hass.states.set(discharge.entity_id, "off")
    assert activity.available and activity.native_value is None
    del hass.entity_registry.entities[items["charging"].id]
    hass.bus.fire("entity_registry_updated", {"entity_id": items["charging"].entity_id})
    assert not activity.available
    assert activity.native_value is None
