"""Async client for the Pod Point mobile API.

The write methods (async_create_charge_override, async_set_always_on, async_delete_charge_override,
async_set_remote_lock, async_set_vehicle_intents, async_set_vehicle_charge_limit and
async_set_charge_priority_max_price) change what a real charger or vehicle does. Call them only on
purpose.
"""

from __future__ import annotations

import datetime
from typing import Any, cast
from urllib.parse import quote

import aiohttp

from .auth import PodPointMobileAuth
from .const import MOBILE_API_BASE_URL, REQUEST_TIMEOUT_SECONDS
from .exceptions import (
    PodPointMobileApiError,
    PodPointMobileAuthError,
    PodPointMobileConnectionError,
)


def _q(value: object) -> str:
    """Escape a value for use as one URL path segment."""
    return quote(str(value), safe="")


# Statuses that mean the service is unavailable or rate limiting.
_CONNECTION_STATUSES = frozenset({429, 502, 503, 504})


class _NotJson(dict[str, str]):
    """A response body that wasn't JSON, as `{"raw": text}`."""


class PodPointMobileApiClient:
    """Client for the Pod Point mobile API, signing in through a PodPointMobileAuth."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        auth: PodPointMobileAuth,
        base_url: str = MOBILE_API_BASE_URL,
    ) -> None:
        self._session = session
        self._auth = auth
        self._base_url = base_url

    @staticmethod
    async def _read_body(resp: aiohttp.ClientResponse) -> Any:
        """Parse a response body as JSON, falling back to a raw-text wrapper if it isn't."""
        raw = await resp.read()
        if not raw:
            return None
        try:
            return await resp.json(content_type=None)
        except (aiohttp.ContentTypeError, ValueError):
            return _NotJson(raw=raw.decode(errors="replace"))

    async def _async_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> tuple[int, Any]:
        """Make a request, retrying once with a fresh token after a 401 or 403.

        Returns the status and the parsed body. If the retry is rejected too, raises
        PodPointMobileAuthError for a 401 and PodPointMobileApiError for a 403.
        """
        token = await self._auth.async_get_id_token()
        status, body = await self._async_request_once(token, method, path, params, json_body)
        if status in (401, 403):
            # A rejected request had no effect, so replaying it is safe.
            self._auth.invalidate_id_token(token)
            token = await self._auth.async_get_id_token()
            status, body = await self._async_request_once(token, method, path, params, json_body)
            if status == 401:
                raise PodPointMobileAuthError(f"mobile-api rejected the request: {status} {body}")
            if status == 403:
                raise PodPointMobileApiError(status, body)
        return status, body

    async def _async_request_once(
        self,
        token: str,
        method: str,
        path: str,
        params: dict[str, Any] | None,
        json_body: dict[str, Any] | None,
    ) -> tuple[int, Any]:
        """Make one request and return the status and the parsed body.

        Raises PodPointMobileConnectionError if no response arrives or the status is 429, 502,
        503 or 504. Raises PodPointMobileApiError for any other 4xx or 5xx except 401 and 403,
        and for a successful GET whose body isn't JSON.
        """
        url = self._base_url + path
        try:
            async with self._session.request(
                method,
                url,
                params=params,
                json=json_body,
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
            ) as resp:
                body = await self._read_body(resp)
                if resp.status in _CONNECTION_STATUSES:
                    raise PodPointMobileConnectionError(f"mobile-api returned {resp.status}")
                if resp.status >= 400 and resp.status not in (401, 403):
                    raise PodPointMobileApiError(resp.status, body)
                if method == "GET" and resp.status < 400 and isinstance(body, _NotJson):
                    raise PodPointMobileApiError(resp.status, body)
                return resp.status, body
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise PodPointMobileConnectionError(str(exc) or type(exc).__name__) from exc

    async def _async_get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        _status, body = await self._async_request("GET", path, params=params)
        return body

    async def _async_write(self, method: str, path: str, json_body: dict[str, Any] | None) -> None:
        """Shared by _async_put/_async_patch/_async_post/_async_delete - verb differs."""
        await self._async_request(method, path, json_body=json_body)

    async def _async_put(self, path: str, json_body: dict[str, Any]) -> None:
        await self._async_write("PUT", path, json_body)

    async def _async_patch(self, path: str, json_body: dict[str, Any]) -> None:
        await self._async_write("PATCH", path, json_body)

    async def _async_post(self, path: str, json_body: dict[str, Any] | None) -> None:
        await self._async_write("POST", path, json_body)

    async def _async_delete(self, path: str) -> None:
        await self._async_write("DELETE", path, None)

    async def _async_post_for_response(
        self, path: str, json_body: dict[str, Any]
    ) -> dict[str, Any]:
        """POST and return the parsed response body.

        Raises PodPointMobileApiError if the body isn't a JSON object.
        """
        status, body = await self._async_request("POST", path, json_body=json_body)
        if not isinstance(body, dict) or isinstance(body, _NotJson):
            raise PodPointMobileApiError(status, body)
        return body

    # Endpoints

    async def async_list_chargers(self) -> list[dict[str, Any]]:
        """GET /chargers - the account's chargers. Does not include live status."""
        return cast(list[dict[str, Any]], await self._async_get("/chargers"))

    async def async_connectivity_status(self, ppid: str) -> dict[str, Any]:
        """GET /chargers/{ppid}/connectivity-status-v2 - the live status poll."""
        return cast(
            dict[str, Any], await self._async_get(f"/chargers/{_q(ppid)}/connectivity-status-v2")
        )

    async def async_manual_schedules(self, ppid: str) -> dict[str, Any]:
        """GET /chargers/{ppid}/manual-schedules."""
        return cast(dict[str, Any], await self._async_get(f"/chargers/{_q(ppid)}/manual-schedules"))

    async def async_tariffs(self, ppid: str) -> dict[str, Any]:
        """GET /chargers/{ppid}/tariffs."""
        return cast(dict[str, Any], await self._async_get(f"/chargers/{_q(ppid)}/tariffs"))

    async def async_charge_statistics(
        self, ppid: str, date_from: datetime.date, date_to: datetime.date
    ) -> dict[str, Any]:
        """GET /chargers/{ppid}/charge-statistics?from=&to=."""
        return cast(
            dict[str, Any],
            await self._async_get(
                f"/chargers/{_q(ppid)}/charge-statistics",
                {"from": date_from.isoformat(), "to": date_to.isoformat()},
            ),
        )

    async def async_charges(
        self, date_from: datetime.date, date_to: datetime.date
    ) -> dict[str, Any]:
        """GET /charges?from=&to= - session history across all chargers on the account."""
        return cast(
            dict[str, Any],
            await self._async_get(
                "/charges", {"from": date_from.isoformat(), "to": date_to.isoformat()}
            ),
        )

    async def async_charges_stats(
        self, date_from: datetime.date, date_to: datetime.date
    ) -> dict[str, Any]:
        """GET /charges/stats?from=&to= - aggregated energy/cost/duration summary."""
        return cast(
            dict[str, Any],
            await self._async_get(
                "/charges/stats", {"from": date_from.isoformat(), "to": date_to.isoformat()}
            ),
        )

    # Further endpoints

    async def async_security_logs(self, ppid: str) -> dict[str, Any]:
        """GET /chargers/{ppid}/security-logs - paginated event log."""
        return cast(dict[str, Any], await self._async_get(f"/chargers/{_q(ppid)}/security-logs"))

    async def async_charger_detail_arch5(self, ppid: str) -> dict[str, Any] | None:
        """GET /chargers/arch5/{ppid} - only populated for newer hardware generations."""
        return cast("dict[str, Any] | None", await self._async_get(f"/chargers/arch5/{_q(ppid)}"))

    async def async_firmware(self, unit_id: int) -> dict[str, Any] | None:
        """GET /api3/v5/units/{unitId}/firmware, addressed by unitId.

        Response: `data: [{serialNumber, versionInfo: {architecture, details, manifestId},
        updateStatus: {isUpdateAvailable}}]`.
        """
        return cast(
            "dict[str, Any] | None",
            await self._async_get(f"/api3/v5/units/{_q(unit_id)}/firmware"),
        )

    async def async_pod_detail_api3(
        self, pod_id: int, include: str | None = None
    ) -> dict[str, Any]:
        """GET /api3/v5/pods/{podId}.

        podId is neither unitId nor ppid: get it from async_api3_pods() first.
        """
        params = {"include": include} if include else None
        return cast(dict[str, Any], await self._async_get(f"/api3/v5/pods/{_q(pod_id)}", params))

    async def async_create_api3_session(self, email: str, password: str) -> dict[str, Any]:
        """POST /api3/v5/sessions, a prerequisite for the other api3/v5 calls.

        Needs the Firebase bearer token (handled automatically) and the plain email and password
        again in the body. Returns `{"sessions": {"user_id": ..., "id": ...}}`; `user_id` is what
        async_api3_pods() needs.
        """
        return await self._async_post_for_response(
            "/api3/v5/sessions", {"email": email, "password": password}
        )

    async def async_api3_pods(
        self, user_id: int, *, perpage: int = 5, page: int = 1, include: str | None = None
    ) -> dict[str, Any]:
        """GET /api3/v5/users/{userId}/pods.

        `user_id` is the api3 user id from async_create_api3_session(). `include=charges` is
        accepted but always returns an empty list: charges are a separate endpoint, see
        async_api3_charges().
        """
        params: dict[str, Any] = {"perpage": perpage, "page": page}
        if include:
            params["include"] = include
        return cast(
            dict[str, Any], await self._async_get(f"/api3/v5/users/{_q(user_id)}/pods", params)
        )

    async def async_api3_charges(
        self, user_id: int, *, perpage: int = 5, page: int = 1
    ) -> dict[str, Any]:
        """GET /api3/v5/users/{userId}/charges, the charge history and current session.

        Returns `{"charges": [...]}`. Each entry has `id`, `kwh_used`, `duration`, `starts_at`,
        `ends_at`, `energy_cost`, `charging_duration`, `billing_event`, `location`, `pod` and
        `organisation`. `ends_at: null` with a live `kwh_used` marks the current session.
        """
        return cast(
            dict[str, Any],
            await self._async_get(
                f"/api3/v5/users/{_q(user_id)}/charges", {"perpage": perpage, "page": page}
            ),
        )

    async def async_get_users(self) -> dict[str, Any]:
        """GET /users - includes `balance: {currency, amount}`."""
        return cast(dict[str, Any], await self._async_get("/users"))

    # Other endpoints

    async def async_smart_schedule_active(self, ppid: str) -> dict[str, Any]:
        """GET /chargers/{ppid}/smart-schedules/active."""
        return cast(
            dict[str, Any], await self._async_get(f"/chargers/{_q(ppid)}/smart-schedules/active")
        )

    async def async_solar_preferences(self, ppid: str) -> dict[str, Any]:
        """GET /chargers/{ppid}/solar/preferences."""
        return cast(
            dict[str, Any], await self._async_get(f"/chargers/{_q(ppid)}/solar/preferences")
        )

    async def async_charger_subscription(self, ppid: str) -> dict[str, Any]:
        """GET /chargers/{ppid}/subscriptions."""
        return cast(dict[str, Any], await self._async_get(f"/chargers/{_q(ppid)}/subscriptions"))

    async def async_get_charge_overrides(self, ppid: str) -> dict[str, Any]:
        """GET /chargers/{ppid}/charge-overrides - reads the current override state."""
        return cast(dict[str, Any], await self._async_get(f"/chargers/{_q(ppid)}/charge-overrides"))

    async def async_create_charge_override(
        self, ppid: str, requested_at: datetime.datetime, end_at: datetime.datetime
    ) -> None:
        """POST /chargers/{ppid}/charge-overrides, which triggers a boost ("Charge Now").

        `requestedAt` is required and `endAt` is nullable (`ChargeOverrideRequestDTO`), but an
        explicit `endAt: null` is rejected (403), so `end_at` is required here; an override with no
        end is async_set_always_on(). A future `requestedAt` is stored as sent, and the
        entry's `receivedAt` copies it. Creating an override sets `deletedAt` on the existing one.
        An override created with the cable unplugged survives until plug-in. The charger starts it
        at its first check-in at or after `requestedAt`, not before, even when plugged in earlier.

        WRITE ENDPOINT with a real physical effect on the charger.
        """
        await self._async_post(
            f"/chargers/{_q(ppid)}/charge-overrides",
            {
                "requestedAt": requested_at.isoformat(),
                "endAt": end_at.isoformat(),
            },
        )

    async def async_set_always_on(self, ppid: str, requested_at: datetime.datetime) -> None:
        """POST /chargers/{ppid}/charge-overrides, which switches Basic Charging to Always On.

        Always On charges indefinitely, ignoring the schedule. The body must omit `endAt` entirely:
        an explicit `endAt: null` is rejected (403) even though the OpenAPI schema describes them as
        equivalent.

        WRITE ENDPOINT with a real physical effect on the charger.
        """
        await self._async_post(
            f"/chargers/{_q(ppid)}/charge-overrides", {"requestedAt": requested_at.isoformat()}
        )

    async def async_delete_charge_override(self, ppid: str) -> None:
        """DELETE /chargers/{ppid}/charge-overrides, cancelling the active boost or Always On.

        WRITE ENDPOINT with a real physical effect on the charger.
        """
        await self._async_delete(f"/chargers/{_q(ppid)}/charge-overrides")

    async def async_get_remote_lock_status(self, ppid: str) -> dict[str, Any]:
        """GET /remote-lock/{ppid}, the current lock state.

        Response (`RemoteLockDTO`): `{"offMode": bool | None}`. `offMode: null` is what a charger
        model without Remote Lock returns (observed on a Solo 3; the 3S is the model with it).
        """
        return cast(dict[str, Any], await self._async_get(f"/remote-lock/{_q(ppid)}"))

    async def async_set_remote_lock(self, ppid: str, off_mode: bool) -> None:
        """POST /remote-lock/{ppid}, setting Remote Lock.

        Body (`RemoteLockDTO`): `{"offMode": bool}`. `true` engages Remote Lock, which blocks
        starting a new session; `false` unlocks. Returns 501 for a charger model without Remote
        Lock. Unconfirmed: no Solo 3S has been available to test.

        WRITE ENDPOINT with a real physical-access effect on the charger.
        """
        await self._async_post(f"/remote-lock/{_q(ppid)}", {"offMode": off_mode})

    async def async_warranty(self, ppid: str) -> dict[str, Any]:
        """GET /warranties/{ppid}."""
        return cast(dict[str, Any], await self._async_get(f"/warranties/{_q(ppid)}"))

    async def async_access_status(self) -> dict[str, Any]:
        """GET /users/access-status."""
        return cast(dict[str, Any], await self._async_get("/users/access-status"))

    async def async_agreements(self) -> dict[str, Any]:
        """GET /users/agreements."""
        return cast(dict[str, Any], await self._async_get("/users/agreements"))

    async def async_energy_suppliers(self) -> dict[str, Any]:
        """GET /energy/suppliers."""
        return cast(dict[str, Any], await self._async_get("/energy/suppliers"))

    async def async_reward_wallet(self) -> dict[str, Any]:
        """GET /reward-wallet."""
        return cast(dict[str, Any], await self._async_get("/reward-wallet"))

    async def async_reward_wallet_transactions(self) -> dict[str, Any]:
        """GET /reward-wallet/transactions."""
        return cast(dict[str, Any], await self._async_get("/reward-wallet/transactions"))

    async def async_smart_charging_chargers_and_vehicles(self) -> list[dict[str, Any]]:
        """GET /smart-charging/delegated-controls/vehicles, one entry per charger.

        Each entry lists the charger's linked vehicles. The response
        isn't wrapped in a `data` object.
        """
        return cast(
            list[dict[str, Any]],
            await self._async_get("/smart-charging/delegated-controls/vehicles"),
        )

    async def async_smart_charging_preferences(self, ppid: str) -> dict[str, Any]:
        """GET /smart-charging/delegated-controls/{ppid}/preferences."""
        return cast(
            dict[str, Any],
            await self._async_get(f"/smart-charging/delegated-controls/{_q(ppid)}/preferences"),
        )

    async def async_subscriptions(self) -> dict[str, Any]:
        """GET /subscriptions."""
        return cast(dict[str, Any], await self._async_get("/subscriptions"))

    async def async_set_vehicle_intents(
        self, ppid: str, vehicle_id: str, intent_details: list[dict[str, Any]]
    ) -> None:
        """PUT /smart-charging/delegated-controls/{ppid}/vehicles/{vehicleId}/intents.

        Sets a vehicle's per-day Smart Charging targets (Target charge and Ready by). Body:
        `{"intentDetails": intent_details}`, each entry `{"dayOfWeek": ..., "chargeByTime":
        "HH:MM:SS", "chargeKWh": <energy, not percent>}`.

        WRITE ENDPOINT: changes what a real vehicle charges to and by when.
        """
        await self._async_put(
            f"/smart-charging/delegated-controls/{_q(ppid)}/vehicles/{_q(vehicle_id)}/intents",
            {"intentDetails": intent_details},
        )

    async def async_set_vehicle_charge_limit(
        self, ppid: str, vehicle_id: str, charge_limit_percent: float
    ) -> None:
        """PATCH /smart-charging/delegated-controls/{ppid}/vehicles/{vehicleId}.

        Sets chargeLimitPercent on the vehicle's charge state (Target charge): a vehicle-level
        percentage, distinct from the per-day energy figures async_set_vehicle_intents() writes for
        Ready by. A partial update: sending only chargeLimitPercent is valid.

        WRITE ENDPOINT: changes what percentage a real vehicle charges to.
        """
        await self._async_patch(
            f"/smart-charging/delegated-controls/{_q(ppid)}/vehicles/{_q(vehicle_id)}",
            {"vehicle": {"chargeState": {"chargeLimitPercent": charge_limit_percent}}},
        )

    async def async_set_charge_priority_max_price(self, ppid: str, max_price: float) -> None:
        """PATCH /smart-charging/delegated-controls/{ppid}/preferences.

        Sets the charger's Charge Priority by writing maxPrice directly, computed client-side from
        the account's tariff rates. A partial update: sending only maxPrice is valid.

        WRITE ENDPOINT: changes how Smart Charging prioritizes cost against completion.
        """
        await self._async_patch(
            f"/smart-charging/delegated-controls/{_q(ppid)}/preferences",
            {"maxPrice": max_price},
        )

    async def async_charger_restrictions(self, ppid: str) -> dict[str, Any]:
        """GET /chargers/{ppid}/restrictions, the allowance for the authenticated user."""
        return cast(dict[str, Any], await self._async_get(f"/chargers/{_q(ppid)}/restrictions"))

    async def async_charger_model_info(self, ppid: str) -> dict[str, Any]:
        """GET /chargers/{ppid}/model-info - a dedicated model-info endpoint."""
        return cast(dict[str, Any], await self._async_get(f"/chargers/{_q(ppid)}/model-info"))

    async def async_charger_firmware(self, ppid: str) -> list[dict[str, Any]]:
        """GET /chargers/{ppid}/firmware, addressed by ppid.

        Response is a bare list: `[{serialNumber, versionInfo: {architecture, details, manifestId},
        updateStatus: {isUpdateAvailable}}]`.
        """
        return cast(list[dict[str, Any]], await self._async_get(f"/chargers/{_q(ppid)}/firmware"))

    async def async_flex_enrolment(self, ppid: str) -> dict[str, Any]:
        """GET /chargers/{ppid}/flex-enrolment, the charger's grid-flexibility enrolment."""
        return cast(dict[str, Any], await self._async_get(f"/chargers/{_q(ppid)}/flex-enrolment"))

    async def async_flex_requests(self, ppid: str) -> dict[str, Any]:
        """GET /chargers/{ppid}/flex-requests, active grid-flexibility requests."""
        return cast(dict[str, Any], await self._async_get(f"/chargers/{_q(ppid)}/flex-requests"))

    async def async_dno_region(self, ppid: str) -> dict[str, Any]:
        """GET /chargers/{ppid}/dnoregion - the charger's Distribution Network Operator region."""
        return cast(dict[str, Any], await self._async_get(f"/chargers/{_q(ppid)}/dnoregion"))

    async def async_delegated_control(self, ppid: str) -> dict[str, Any]:
        """GET /smart-charging/delegated-controls/{ppid}, the single-charger view.

        The response shape is unconfirmed.
        """
        return cast(
            dict[str, Any], await self._async_get(f"/smart-charging/delegated-controls/{_q(ppid)}")
        )

    async def async_vehicle_interventions(self, vehicle_id: str) -> dict[str, Any]:
        """GET /vehicles/{vehicleId}/interventions. Not yet exercised against a real account."""
        return cast(
            dict[str, Any], await self._async_get(f"/vehicles/{_q(vehicle_id)}/interventions")
        )
