"""Select entity tests, using pytest-homeassistant-custom-component's real `hass` fixture and
the shared factories in tests/_fixtures.py."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

import custom_components.pod_home.select as select
from custom_components.pod_home.const import (
    CHARGE_PRIORITY_ALWAYS_ON,
    CHARGE_PRIORITY_COMPLETE_CHARGE,
    CHARGE_PRIORITY_LOWEST_COST,
    CHARGE_PRIORITY_SCHEDULE,
)
from tests._fixtures import PPID, make_charger, make_coordinator, make_tariff_window

pytestmark = pytest.mark.asyncio


def _windows():
    return [make_tariff_window(price=0.10), make_tariff_window(price=0.30)]


async def test_current_option_reads_from_max_price(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(
        hass, {PPID: make_charger(max_price=0.10, tariff_windows=_windows())}
    )
    entity = select.PodHomeChargeModeSelect(coordinator, PPID)
    assert entity.current_option == CHARGE_PRIORITY_LOWEST_COST


async def test_select_option_writes_max_price_and_refreshes(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(
        hass, {PPID: make_charger(max_price=None, tariff_windows=_windows())}
    )
    coordinator.async_request_refresh = AsyncMock()
    entity = select.PodHomeChargeModeSelect(coordinator, PPID)

    await entity.async_select_option(CHARGE_PRIORITY_COMPLETE_CHARGE)

    coordinator.api.async_set_charge_priority_max_price.assert_called_once_with(PPID, 0.30)
    coordinator.async_request_refresh.assert_called_once()


async def test_select_option_masks_stale_readback_until_second_update(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(
        hass, {PPID: make_charger(max_price=0.10, tariff_windows=_windows())}
    )
    coordinator.async_request_refresh = AsyncMock()
    entity = select.PodHomeChargeModeSelect(coordinator, PPID)
    entity.async_write_ha_state = lambda: None  # not added to hass in this test

    assert entity.current_option == CHARGE_PRIORITY_LOWEST_COST
    await entity.async_select_option(CHARGE_PRIORITY_COMPLETE_CHARGE)
    assert entity.current_option == CHARGE_PRIORITY_COMPLETE_CHARGE  # optimistic

    # The write's own racy refresh - read-back still shows the pre-write value.
    entity._handle_coordinator_update()
    assert entity.current_option == CHARGE_PRIORITY_COMPLETE_CHARGE  # still masked

    # The natural next poll actually reflects the write - now trusted.
    coordinator.data = {PPID: make_charger(max_price=0.30, tariff_windows=_windows())}
    entity._handle_coordinator_update()
    assert entity.current_option == CHARGE_PRIORITY_COMPLETE_CHARGE


async def test_select_option_self_corrects_when_backend_contradicts(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(
        hass, {PPID: make_charger(max_price=0.10, tariff_windows=_windows())}
    )
    coordinator.async_request_refresh = AsyncMock()
    entity = select.PodHomeChargeModeSelect(coordinator, PPID)
    entity.async_write_ha_state = lambda: None  # not added to hass in this test

    await entity.async_select_option(CHARGE_PRIORITY_COMPLETE_CHARGE)
    entity._handle_coordinator_update()
    # Something else changed it in the meantime - the second update is trusted regardless.
    coordinator.data = {PPID: make_charger(max_price=0.10, tariff_windows=_windows())}
    entity._handle_coordinator_update()
    assert entity.current_option == CHARGE_PRIORITY_LOWEST_COST


async def test_select_option_without_tariff_data_raises(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass, {PPID: make_charger(max_price=None, tariff_windows=None)})
    entity = select.PodHomeChargeModeSelect(coordinator, PPID)
    with pytest.raises(HomeAssistantError):
        await entity.async_select_option(CHARGE_PRIORITY_LOWEST_COST)


async def test_available_unless_tariff_confirmed_single_rate(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass, {PPID: make_charger(tariff_windows=_windows())})
    entity = select.PodHomeChargeModeSelect(coordinator, PPID)
    assert entity.available is True  # two-rate tariff

    single_rate = [make_tariff_window(price=0.15), make_tariff_window(price=0.15)]
    coordinator.data = {PPID: make_charger(tariff_windows=single_rate)}
    assert entity.available is False

    # Not yet known - defaults available, not guessed unavailable.
    coordinator.data = {PPID: make_charger(tariff_windows=None)}
    assert entity.available is True


async def test_options_switch_between_modes(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass, {PPID: make_charger(delegated_control_status="ACTIVE")})
    entity = select.PodHomeChargeModeSelect(coordinator, PPID)
    assert entity.options == [CHARGE_PRIORITY_LOWEST_COST, CHARGE_PRIORITY_COMPLETE_CHARGE]

    coordinator.data = {PPID: make_charger(delegated_control_status="INACTIVE")}
    assert entity.options == [CHARGE_PRIORITY_SCHEDULE, CHARGE_PRIORITY_ALWAYS_ON]


async def test_basic_mode_current_option_from_always_on_active(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(
        hass,
        {PPID: make_charger(delegated_control_status="INACTIVE", always_on_active=False)},
    )
    entity = select.PodHomeChargeModeSelect(coordinator, PPID)
    assert entity.current_option == CHARGE_PRIORITY_SCHEDULE

    coordinator.data = {
        PPID: make_charger(delegated_control_status="INACTIVE", always_on_active=True)
    }
    assert entity.current_option == CHARGE_PRIORITY_ALWAYS_ON


async def test_basic_mode_available_regardless_of_tariff_shape(hass: HomeAssistant) -> None:
    single_rate = [make_tariff_window(price=0.15), make_tariff_window(price=0.15)]
    coordinator = make_coordinator(
        hass,
        {PPID: make_charger(delegated_control_status="INACTIVE", tariff_windows=single_rate)},
    )
    entity = select.PodHomeChargeModeSelect(coordinator, PPID)
    assert entity.available is True


async def test_basic_mode_select_always_on_writes_when_not_already_active(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(
        hass,
        {PPID: make_charger(delegated_control_status="INACTIVE", always_on_active=False)},
    )
    coordinator.async_request_refresh = AsyncMock()
    entity = select.PodHomeChargeModeSelect(coordinator, PPID)

    await entity.async_select_option(CHARGE_PRIORITY_ALWAYS_ON)

    coordinator.api.async_set_always_on.assert_called_once()
    assert coordinator.api.async_set_always_on.call_args.args[0] == PPID
    coordinator.async_request_refresh.assert_called_once()


async def test_basic_mode_select_always_on_skips_write_when_already_active(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(
        hass,
        {PPID: make_charger(delegated_control_status="INACTIVE", always_on_active=True)},
    )
    coordinator.async_request_refresh = AsyncMock()
    entity = select.PodHomeChargeModeSelect(coordinator, PPID)

    await entity.async_select_option(CHARGE_PRIORITY_ALWAYS_ON)

    coordinator.api.async_set_always_on.assert_not_called()
    coordinator.async_request_refresh.assert_not_called()


async def test_basic_mode_select_schedule_deletes_when_always_on_active(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(
        hass,
        {PPID: make_charger(delegated_control_status="INACTIVE", always_on_active=True)},
    )
    coordinator.async_request_refresh = AsyncMock()
    entity = select.PodHomeChargeModeSelect(coordinator, PPID)

    await entity.async_select_option(CHARGE_PRIORITY_SCHEDULE)

    coordinator.api.async_delete_charge_override.assert_called_once_with(PPID)
    coordinator.async_request_refresh.assert_called_once()


async def test_basic_mode_select_schedule_skips_delete_when_not_active(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(
        hass,
        {PPID: make_charger(delegated_control_status="INACTIVE", always_on_active=False)},
    )
    coordinator.async_request_refresh = AsyncMock()
    entity = select.PodHomeChargeModeSelect(coordinator, PPID)

    await entity.async_select_option(CHARGE_PRIORITY_SCHEDULE)

    coordinator.api.async_delete_charge_override.assert_not_called()
    coordinator.async_request_refresh.assert_not_called()


async def test_basic_mode_select_unrecognized_option_raises(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(
        hass, {PPID: make_charger(delegated_control_status="INACTIVE")}
    )
    entity = select.PodHomeChargeModeSelect(coordinator, PPID)
    with pytest.raises(HomeAssistantError):
        await entity.async_select_option(CHARGE_PRIORITY_LOWEST_COST)
    coordinator.api.async_set_charge_priority_max_price.assert_not_called()


async def test_charge_mode_without_a_charger(hass: HomeAssistant) -> None:
    entity = select.PodHomeChargeModeSelect(make_coordinator(hass, {}), PPID)
    assert entity.available is False
    assert entity.current_option is None
    with pytest.raises(HomeAssistantError) as exc_info:
        await entity.async_select_option(CHARGE_PRIORITY_ALWAYS_ON)
    assert exc_info.value.translation_key == "no_charger_for_charge_mode"


async def test_charge_mode_reports_a_connection_failure(hass: HomeAssistant) -> None:
    from custom_components.pod_home.podpoint_mobile_api import PodPointMobileConnectionError

    coordinator = make_coordinator(
        hass, {PPID: make_charger(delegated_control_status="INACTIVE", always_on_active=False)}
    )
    coordinator.api.async_set_always_on.side_effect = PodPointMobileConnectionError("timed out")
    entity = select.PodHomeChargeModeSelect(coordinator, PPID)

    with pytest.raises(HomeAssistantError) as exc_info:
        await entity.async_select_option(CHARGE_PRIORITY_ALWAYS_ON)
    assert exc_info.value.translation_key == "pod_point_unreachable"
