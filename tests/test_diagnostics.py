"""Tests for diagnostics.py: output is JSON-serializable and redacts personal data."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers.json import json_dumps

from custom_components.pod_home.diagnostics import async_get_config_entry_diagnostics
from tests._fixtures import PPID, make_charger, make_coordinator, make_vehicle


async def test_diagnostics_serializable_and_redacted(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass, {PPID: make_charger(vehicle=make_vehicle())})
    entry = coordinator.config_entry
    entry.runtime_data = coordinator

    result = await async_get_config_entry_diagnostics(hass, entry)

    json_dumps(result)
    charger = result["chargers"][PPID]
    assert charger["timezone"] == "Europe/London"
    vehicle = charger["vehicle"]
    assert vehicle["display_name"] == "**REDACTED**"
    assert vehicle["brand"] == "**REDACTED**"
    assert vehicle["model"] == "**REDACTED**"
    assert vehicle["battery_capacity_kwh"] == "**REDACTED**"
    assert vehicle["battery_level_percent"] == "**REDACTED**"
    assert vehicle["range_km"] == "**REDACTED**"
    assert vehicle["odometer_km"] == "**REDACTED**"
    assert vehicle["id"] == "**REDACTED**"
    # Not personally identifying - left visible so the charger/vehicle link and Smart Charging
    # state can be read from diagnostics.
    assert vehicle["is_plugged_in_to_this_charger"] is True
    assert vehicle["is_charging"] is False
    assert vehicle["charge_limit_percent"] == 80


async def test_diagnostics_redacts_the_firmware_serial_number(hass: HomeAssistant) -> None:
    from tests._fixtures import make_firmware

    coordinator = make_coordinator(hass, {PPID: make_charger(firmware=make_firmware())})
    entry = coordinator.config_entry
    entry.runtime_data = coordinator

    result = await async_get_config_entry_diagnostics(hass, entry)

    assert result["chargers"][PPID]["firmware"]["serial_number"] == "**REDACTED**"
    assert result["chargers"][PPID]["firmware"]["manifest_id"] == "A30P-1.0"
