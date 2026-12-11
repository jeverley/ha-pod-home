"""Lock entity tests, using pytest-homeassistant-custom-component's real `hass` fixture and the
shared factories in tests/_fixtures.py."""
from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

import custom_components.pod_home.lock as lock
from custom_components.pod_home.podpoint_mobile_api import PodPointMobileApiError
from tests._fixtures import PPID, make_charger, make_coordinator

pytestmark = pytest.mark.asyncio



async def test_is_locked_reflects_off_mode(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass, {PPID: make_charger(remote_lock_off_mode=True)})
    entity = lock.PodHomeRemoteLock(coordinator, PPID)
    assert entity.is_locked is True

    coordinator.data = {PPID: make_charger(remote_lock_off_mode=False)}
    assert entity.is_locked is False


async def test_is_locked_none_when_unsupported(hass: HomeAssistant) -> None:
    """offMode: null - confirmed live for a charger model that doesn't support Remote Lock."""
    coordinator = make_coordinator(hass, {PPID: make_charger(remote_lock_off_mode=None)})
    entity = lock.PodHomeRemoteLock(coordinator, PPID)
    assert entity.is_locked is None


async def test_async_lock_sends_off_mode_true_and_refreshes(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass, {PPID: make_charger()})
    coordinator.async_request_refresh = AsyncMock()
    entity = lock.PodHomeRemoteLock(coordinator, PPID)

    await entity.async_lock()

    coordinator.api.async_set_remote_lock.assert_called_once_with(PPID, True)
    coordinator.async_request_refresh.assert_called_once()


async def test_async_unlock_sends_off_mode_false_and_refreshes(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass, {PPID: make_charger()})
    coordinator.async_request_refresh = AsyncMock()
    entity = lock.PodHomeRemoteLock(coordinator, PPID)

    await entity.async_unlock()

    coordinator.api.async_set_remote_lock.assert_called_once_with(PPID, False)
    coordinator.async_request_refresh.assert_called_once()


async def test_lock_masks_stale_readback_until_second_update(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass, {PPID: make_charger(remote_lock_off_mode=False)})
    coordinator.async_request_refresh = AsyncMock()
    entity = lock.PodHomeRemoteLock(coordinator, PPID)
    entity.async_write_ha_state = lambda: None  # not added to hass in this test

    await entity.async_lock()
    assert entity.is_locked is True  # optimistic

    entity._handle_coordinator_update()  # the write's own racy refresh, still stale
    assert entity.is_locked is True  # still masked

    coordinator.data = {PPID: make_charger(remote_lock_off_mode=True)}
    entity._handle_coordinator_update()
    assert entity.is_locked is True


async def test_async_lock_raises_clean_error_when_charger_unsupported(
    hass: HomeAssistant,
) -> None:
    coordinator = make_coordinator(hass, {PPID: make_charger()})
    coordinator.api.async_set_remote_lock.side_effect = PodPointMobileApiError(501, {})
    entity = lock.PodHomeRemoteLock(coordinator, PPID)

    with pytest.raises(HomeAssistantError) as exc_info:
        await entity.async_lock()
    assert exc_info.value.translation_key == "remote_lock_unsupported"


async def test_async_lock_other_api_errors_raise_home_assistant_error(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass, {PPID: make_charger()})
    coordinator.api.async_set_remote_lock.side_effect = PodPointMobileApiError(500, {})
    entity = lock.PodHomeRemoteLock(coordinator, PPID)

    with pytest.raises(HomeAssistantError) as exc_info:
        await entity.async_lock()
    assert exc_info.value.translation_key == "pod_point_request_failed"


async def test_async_lock_raises_without_charger(hass: HomeAssistant) -> None:
    coordinator = make_coordinator(hass, {})
    entity = lock.PodHomeRemoteLock(coordinator, PPID)

    with pytest.raises(HomeAssistantError) as exc_info:
        await entity.async_lock()
    assert exc_info.value.translation_key == "no_charger_to_lock"


async def test_remote_lock_unique_id(hass: HomeAssistant) -> None:
    from custom_components.pod_home.const import DOMAIN

    entity = lock.PodHomeRemoteLock(make_coordinator(hass, {PPID: make_charger()}), PPID)
    assert entity.unique_id == f"{DOMAIN}_{PPID}_remote_lock"


async def test_async_lock_reports_a_connection_failure(hass: HomeAssistant) -> None:
    from custom_components.pod_home.podpoint_mobile_api import PodPointMobileConnectionError

    coordinator = make_coordinator(hass, {PPID: make_charger()})
    coordinator.api.async_set_remote_lock.side_effect = PodPointMobileConnectionError("timed out")
    entity = lock.PodHomeRemoteLock(coordinator, PPID)

    with pytest.raises(HomeAssistantError) as exc_info:
        await entity.async_lock()
    assert exc_info.value.translation_key == "pod_point_unreachable"
