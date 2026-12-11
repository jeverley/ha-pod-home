"""The Pod Home integration."""
from __future__ import annotations

import datetime
from collections.abc import Callable
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, device_registry as dr, entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType
from .podpoint_mobile_api import PodPointMobileApiClient, PodPointMobileAuth

from .const import (
    AUTH_STORAGE_VERSION,
    CONF_EMAIL,
    CONF_PASSWORD,
    CONF_TOKENS,
    DOMAIN,
    STICKY_STATE_STORAGE_VERSION,
    auth_store_key,
    status_store_key,
    total_energy_store_key,
)
from .coordinator import PodHomeDataUpdateCoordinator
from .services import async_setup_services
from .storage import async_clear_auth_tokens, async_remove_store

_LOGGER = logging.getLogger(__name__)

# pod_home is config-entry-only (async_setup here just registers services.py's domain-wide
# actions) - no YAML configuration is supported; hassfest requires this stated explicitly.
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.NUMBER,
    Platform.TIME,
    Platform.SELECT,
    Platform.CALENDAR,
    Platform.BUTTON,
    Platform.LOCK,
]

# Firebase refresh token, persisted across restarts (AUTH_STORAGE_VERSION/auth_store_key in
# const.py, shared with config_flow.py which must clear this Store on a successful reauth).
AUTH_SAVE_DELAY = 5  # seconds, coalesced

type PodHomeConfigEntry = ConfigEntry[PodHomeDataUpdateCoordinator]


class _AuthTokenSaver:
    """Persists Firebase auth tokens on change, coalesced via async_call_later and guarded
    against a delayed write landing after reauth has since changed the password."""

    def __init__(
        self,
        hass: HomeAssistant,
        auth_store: Store[dict[str, Any]],
        entry: PodHomeConfigEntry,
        signed_in_password: str | None,
    ) -> None:
        self._hass = hass
        self._auth_store = auth_store
        self._entry = entry
        self._signed_in_password = signed_in_password
        self._cancel_delayed_save: Callable[[], None] | None = None
        self._pending_tokens: dict[str, Any] | None = None

    def save(self, tokens: dict[str, Any]) -> None:
        """on_token_change callback passed to PodPointMobileAuth."""
        if self._cancel_delayed_save is not None:
            self._cancel_delayed_save()
        self._pending_tokens = tokens
        self._cancel_delayed_save = async_call_later(
            self._hass, AUTH_SAVE_DELAY, self._save_if_still_current
        )

    async def _save_if_still_current(self, _now: datetime.datetime) -> None:
        self._cancel_delayed_save = None
        if self._entry.data.get(CONF_PASSWORD) != self._signed_in_password:
            return
        assert self._pending_tokens is not None
        await self._auth_store.async_save(self._pending_tokens)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register domain-wide services (start_boost/cancel_boost, services.py) once, hass-level -
    not gated on any config entry existing yet or being loaded. Called at most once regardless
    of how many config entries exist."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: PodHomeConfigEntry) -> bool:
    """Set up Pod Home from a config entry."""
    session = async_get_clientsession(hass)

    auth_store: Store[dict[str, Any]] = Store(
        hass, AUTH_STORAGE_VERSION, auth_store_key(entry.entry_id)
    )
    if CONF_TOKENS in entry.data:
        auth_data = entry.data[CONF_TOKENS]
        await auth_store.async_save(auth_data)
        hass.config_entries.async_update_entry(
            entry, data={k: v for k, v in entry.data.items() if k != CONF_TOKENS}
        )
    else:
        try:
            auth_data = await auth_store.async_load()
        except Exception:  # noqa: BLE001 - a corrupt/unreadable store file must not block setup
            _LOGGER.warning("Couldn't load saved auth tokens, signing in fresh", exc_info=True)
            auth_data = None

    # Captured now; compared against entry.data live at write time to detect a reauth that
    # changed the password mid-flight.
    signed_in_password = entry.data.get(CONF_PASSWORD)

    token_saver = _AuthTokenSaver(hass, auth_store, entry, signed_in_password)
    auth = PodPointMobileAuth(
        session,
        entry.data[CONF_EMAIL],
        signed_in_password,
        on_token_change=token_saver.save,
    )
    auth.import_tokens(auth_data)
    api = PodPointMobileApiClient(session, auth)

    coordinator = PodHomeDataUpdateCoordinator(
        hass, entry, api, email=entry.data[CONF_EMAIL], password=signed_in_password
    )
    await coordinator.async_load_sticky_state()
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator

    await _async_migrate_charge_unique_ids(hass, entry)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


# Unique-ID suffixes of the Charge duration/energy/cost sensors before 0.3.7, and now.
_CHARGE_UNIQUE_ID_SUFFIXES = {
    "_last_charge_duration": "_charge_duration",
    "_last_charge_energy": "_charge_energy",
    "_last_charge_cost": "_charge_cost",
}


async def _async_migrate_charge_unique_ids(hass: HomeAssistant, entry: PodHomeConfigEntry) -> None:
    """Move the Charge sensors' registry entries to their current unique IDs."""
    registry = er.async_get(hass)

    @callback
    def _migrate(entity_entry: er.RegistryEntry) -> dict[str, Any] | None:
        for old_suffix, new_suffix in _CHARGE_UNIQUE_ID_SUFFIXES.items():
            if not entity_entry.unique_id.endswith(old_suffix):
                continue
            new_unique_id = entity_entry.unique_id.removesuffix(old_suffix) + new_suffix
            if registry.async_get_entity_id(entity_entry.domain, DOMAIN, new_unique_id):
                return None  # the new ID is already taken
            return {"new_unique_id": new_unique_id}
        return None

    await er.async_migrate_entries(hass, entry.entry_id, _migrate)


async def async_unload_entry(hass: HomeAssistant, entry: PodHomeConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: PodHomeConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow removing a device only once it's no longer on the account."""
    identifiers = {
        identifier for domain, identifier in device_entry.identifiers if domain == DOMAIN
    }
    return not identifiers & entry.runtime_data.active_device_identifiers


async def async_remove_entry(hass: HomeAssistant, entry: PodHomeConfigEntry) -> None:
    """Delete the entry's saved sign-in tokens, charger Status timestamps and Total energy."""
    await async_clear_auth_tokens(hass, entry.entry_id)
    for key in (status_store_key(entry.entry_id), total_energy_store_key(entry.entry_id)):
        await async_remove_store(hass, STICKY_STATE_STORAGE_VERSION, key)
