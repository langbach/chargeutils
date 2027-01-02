from dataclasses import dataclass, replace

import pytest

from chargeutils.sources import SOURCES, matches


@dataclass
class Entry:
    platform: str
    domain: str
    unique_id: str
    translation_key: str | None = None
    device_class: str | None = None
    original_device_class: str | None = None


@pytest.mark.parametrize("prefix", ["ocpp.garage", "ocpp.garage.conn2"])
def test_match_only_the_selected_connector(prefix: str) -> None:
    anchor = Entry("ocpp", "sensor", f"{prefix}.status_connector.sensor")
    limit = Entry("ocpp", "number", f"number.{prefix}.session_current_limit")
    assert matches(anchor, "status", anchor)
    assert matches(limit, "session_current", anchor)
    export = Entry("ocpp", "sensor", f"{prefix}.power_active_export.sensor")
    assert matches(export, "export_power", anchor)
    assert not matches(export, "power", anchor)
    other = replace(export, unique_id="ocpp.other.conn2.power_active_export.sensor")
    assert not matches(other, "export_power", anchor)
    for wrong in (
        "number.ocpp.garage.maximum_current",
        "number.ocpp.garage.conn1.session_current_limit",
    ):
        assert not matches(replace(limit, unique_id=wrong), "session_current", anchor)
    assert not matches(replace(limit, domain="sensor"), "session_current", anchor)
    assert not matches(limit, "unknown", anchor)


def test_matter_requires_independent_signals() -> None:
    plug = Entry("matter", "binary_sensor", "p", "evse_plug_state")
    supply = Entry("matter", "binary_sensor", "s", "evse_supply_state")
    assert matches(supply, "supply", plug)
    assert not matches(supply, "charging", plug)
    assert not matches(supply, "other", plug)
    assert not matches(replace(supply, platform="other"), "supply", plug)
    assert not matches(supply, "supply", replace(plug, translation_key=None))
    assert not SOURCES["matter"].required <= {"plug", "supply"}
    assert not SOURCES["matter"].required <= {"plug", "charging"}
    assert SOURCES["matter"].required <= {"plug", "supply", "charging"}


def test_ocpp_anchor_must_be_a_connector_status() -> None:
    power = Entry("ocpp", "sensor", "ocpp.garage.power_active_import.sensor")
    assert not matches(power, "status", power)


def test_matter_power_needs_a_power_device_class() -> None:
    plug = Entry("matter", "binary_sensor", "p", "evse_plug_state")
    sensor = Entry("matter", "sensor", "s")
    assert not matches(sensor, "power", plug)
    assert matches(replace(sensor, device_class="power"), "power", plug)
    assert matches(replace(sensor, original_device_class="power"), "power", plug)


def test_matter_v2x_flag_requires_the_discharge_key() -> None:
    plug = Entry("matter", "binary_sensor", "p", "evse_plug")
    discharge = Entry("matter", "binary_sensor", "d", "evse_discharging_status")
    assert matches(plug, "plug", plug)
    assert matches(discharge, "discharging", plug)
    assert not matches(discharge, "charging", plug)
    assert not matches(plug, "discharging", plug)
    assert "discharging" not in SOURCES["matter"].required
