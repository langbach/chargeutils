"""Run the documented notification with synthetic states in HA Core."""

from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from homeassistant.setup import async_setup_component
from homeassistant.util import dt
from pytest_homeassistant_custom_component.common import (
    async_fire_time_changed,
    async_mock_service,
)

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.mark.parametrize(
    ("connected", "charging", "expected"),
    [
        ("on", "off", 1),
        ("off", "off", 0),
        ("on", "on", 0),
        ("unknown", "off", 0),
        ("on", "unavailable", 0),
    ],
)
async def test_planned_window(hass, freezer, connected, charging, expected):
    config = yaml.safe_load((EXAMPLES / "plan-without-charging.yaml").read_text())
    planner = "sensor.ev_smart_charging_charging"
    hass.states.async_set(planner, "off")
    hass.states.async_set("binary_sensor.garage_vehicle_connected", connected)
    hass.states.async_set("binary_sensor.garage_charging", charging)
    calls = async_mock_service(hass, "persistent_notification", "create")
    assert await async_setup_component(hass, "automation", {"automation": [config]})
    await hass.async_block_till_done()
    assert len(hass.states.async_entity_ids("automation")) == 1
    hass.states.async_set(planner, "on")
    await hass.async_block_till_done()
    freezer.tick(timedelta(minutes=4))
    async_fire_time_changed(hass, dt.utcnow())
    await hass.async_block_till_done()
    assert not calls
    freezer.tick(timedelta(seconds=61))
    async_fire_time_changed(hass, dt.utcnow())
    await hass.async_block_till_done()
    assert len(calls) == expected
    if calls:
        assert calls[0].data["notification_id"] == "garage_charging_window"


def test_history_card():
    card = yaml.safe_load((EXAMPLES / "planned-and-reported-power.yaml").read_text())
    assert card["type"] == "history-graph"
    assert card["hours_to_show"] == 12
    assert [row["entity"] for row in card["entities"]] == [
        "sensor.p_deferrable0",
        "sensor.garage_reported_power",
    ]
