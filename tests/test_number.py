"""Number entity tests, using pytest-homeassistant-custom-component's real `hass` fixture and
the shared factories in tests/_fixtures.py."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

import custom_components.pod_home.number as number
from tests._fixtures import PPID, make_charger, make_coordinator, make_vehicle

pytestmark = pytest.mark.asyncio



async def test_target_charge_native_value_and_attributes(hass: HomeAssistant) -> None:
    vehicle = make_vehicle(id="v1", charge_limit_percent=80, charge_limit_source="user")
    coordinator = make_coordinator(hass, {PPID: make_charger(vehicle=vehicle)})
    entity = number.PodHomeVehicleTargetChargeNumber(coordinator, "v1")
    assert entity.native_value == 80
    assert entity.extra_state_attributes == {"charge_limit_source": "user"}


async def test_target_charge_set_value_rounds_and_refreshes(hass: HomeAssistant) -> None:
    vehicle = make_vehicle(id="v1")
    coordinator = make_coordinator(hass, {PPID: make_charger(vehicle=vehicle)})
    coordinator.async_request_refresh = AsyncMock()
    entity = number.PodHomeVehicleTargetChargeNumber(coordinator, "v1")

    await entity.async_set_native_value(72.6)

    coordinator.api.async_set_vehicle_charge_limit.assert_called_once_with(PPID, "v1", 73)
    coordinator.async_request_refresh.assert_called_once()


async def test_target_charge_masks_stale_readback_until_second_update(
    hass: HomeAssistant,
) -> None:
    vehicle = make_vehicle(id="v1", charge_limit_percent=80)
    coordinator = make_coordinator(hass, {PPID: make_charger(vehicle=vehicle)})
    coordinator.async_request_refresh = AsyncMock()
    entity = number.PodHomeVehicleTargetChargeNumber(coordinator, "v1")
    entity.async_write_ha_state = lambda: None  # not added to hass in this test

    await entity.async_set_native_value(72.6)
    assert entity.native_value == 73  # optimistic, before any coordinator update at all

    # Simulate the write's own racy refresh landing with the read-back still stale.
    entity._handle_coordinator_update()
    assert entity.native_value == 73  # still masked

    # The natural next poll, whether it confirms or contradicts, is trusted.
    coordinator.data = {PPID: make_charger(vehicle=make_vehicle(id="v1", charge_limit_percent=73))}
    entity._handle_coordinator_update()
    assert entity.native_value == 73


async def test_target_charge_self_corrects_when_backend_contradicts(
    hass: HomeAssistant,
) -> None:
    vehicle = make_vehicle(id="v1", charge_limit_percent=80)
    coordinator = make_coordinator(hass, {PPID: make_charger(vehicle=vehicle)})
    coordinator.async_request_refresh = AsyncMock()
    entity = number.PodHomeVehicleTargetChargeNumber(coordinator, "v1")
    entity.async_write_ha_state = lambda: None  # not added to hass in this test

    await entity.async_set_native_value(72.6)
    entity._handle_coordinator_update()
    # Something else changed it in the meantime - the second update is trusted regardless.
    coordinator.data = {PPID: make_charger(vehicle=make_vehicle(id="v1", charge_limit_percent=50))}
    entity._handle_coordinator_update()
    assert entity.native_value == 50


async def test_target_charge_set_value_without_vehicle_raises(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass, {})
    entity = number.PodHomeVehicleTargetChargeNumber(coordinator, "v1")
    with pytest.raises(HomeAssistantError):
        await entity.async_set_native_value(50)


async def test_target_charge_available_only_in_smart_charging_mode(hass: HomeAssistant) -> None:
    vehicle = make_vehicle(id="v1")
    coordinator = make_coordinator(
        hass, {PPID: make_charger(vehicle=vehicle, delegated_control_status="ACTIVE")}
    )
    entity = number.PodHomeVehicleTargetChargeNumber(coordinator, "v1")
    assert entity.available is True

    coordinator.data = {
        PPID: make_charger(vehicle=vehicle, delegated_control_status="INACTIVE")
    }
    assert entity.available is False


async def test_target_charge_unique_id_and_no_value_without_a_vehicle(hass: HomeAssistant) -> None:
    from custom_components.pod_home.const import DOMAIN

    entity = number.PodHomeVehicleTargetChargeNumber(make_coordinator(hass, {}), "v1")
    assert entity.unique_id == f"{DOMAIN}_v1_target_charge"
    assert entity.native_value is None


async def test_target_charge_set_value_reports_a_connection_failure(hass: HomeAssistant) -> None:
    from custom_components.pod_home.podpoint_mobile_api import PodPointMobileConnectionError

    coordinator = make_coordinator(hass, {PPID: make_charger(vehicle=make_vehicle(id="v1"))})
    coordinator.api.async_set_vehicle_charge_limit.side_effect = PodPointMobileConnectionError("timed out")
    entity = number.PodHomeVehicleTargetChargeNumber(coordinator, "v1")
    entity.async_write_ha_state = lambda: None

    with pytest.raises(HomeAssistantError) as exc_info:
        await entity.async_set_native_value(70)
    assert exc_info.value.translation_key == "pod_point_unreachable"
