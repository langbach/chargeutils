"""Exercise the published OCPP entities without a charger or network access."""

import asyncio
from pathlib import Path
from unittest.mock import Mock

import pytest
from custom_components.ocpp.number import SessionCurrentLimitNumber
from custom_components.ocpp.switch import SWITCHES, ChargePointSwitch
from homeassistant.core import HomeAssistant

from chargeutils.home_assistant import OcppAdapter
from chargeutils.model import Target


@pytest.mark.parametrize("port", [1, 2])
def test_connector_contract(tmp_path: Path, port: int) -> None:
    async def exercise() -> None:
        hass = HomeAssistant(str(tmp_path))
        try:
            central = Mock(spec=["charger_generation", "session_transaction_id"])
            central.charger_generation.return_value = 7
            central.session_transaction_id.return_value = None
            control = ChargePointSwitch(
                central,
                "garage",
                next(s for s in SWITCHES if s.key == "charge_control"),
                connector_id=port,
                flatten_single=port == 1,
            )
            suffix = "" if port == 1 else f".conn{port}"
            assert control.unique_id == f"switch.ocpp.garage{suffix}.charge_control"
            limit = SessionCurrentLimitNumber(hass, central, "garage", port, port, 16)
            target = Target("garage", str(port))
            adapter = OcppAdapter(
                hass,
                target,
                status="sensor.status",
                charge_control=control.entity_id,
                session_current="number.limit",
                profile_type="A",
            )
            await control.async_update()
            hass.states.async_set(
                control.entity_id, "off", control.extra_state_attributes
            )
            assert adapter._start_address() == ("garage", port, 7)

            central.session_transaction_id.return_value = "42"
            await control.async_update()
            hass.states.async_set(
                control.entity_id, "on", control.extra_state_attributes
            )
            hass.states.async_set("sensor.status", "Charging")
            hass.states.async_set(
                "number.limit",
                "unknown",
                {
                    **limit.extra_state_attributes,
                    "unit_of_measurement": limit.native_unit_of_measurement,
                    "min": limit.native_min_value,
                    "max": limit.native_max_value,
                    "step": limit.native_step,
                },
            )
            assert limit.extra_state_attributes["transaction_id"] == "42"
            assert limit.extra_state_attributes["charger_generation"] == 7
            assert adapter._start_address() is None
            assert (await adapter.snapshot(target)).context.session_id == "42"
            assert adapter.read().adjustable_current is not None

            central.session_transaction_id.return_value = "43"
            await control.async_update()
            hass.states.async_set(
                control.entity_id, "on", control.extra_state_attributes
            )
            changed = adapter.read()
            assert changed.transaction_conflict
            assert changed.adjustable_current is None
        finally:
            await hass.async_stop(force=True)

    asyncio.run(exercise())
