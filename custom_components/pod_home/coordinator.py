"""DataUpdateCoordinator for the Pod Home integration."""
from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine, Iterator
import dataclasses
from dataclasses import dataclass
import datetime
import logging
from typing import TYPE_CHECKING, Any, NamedTuple

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from .podpoint_mobile_api import (
    PodPointMobileApiClient,
    PodPointMobileApiError,
    PodPointMobileAuthError,
    PodPointMobileConnectionError,
)

from .const import (
    CHARGING_STATE_CABLE_CONNECTED,
    CHARGING_STATE_CHARGING,
    CHARGING_STATE_OPTIONS,
    CHARGING_STATE_SUSPENDED_EV,
    CHARGING_STATE_UNKNOWN,
    DELEGATED_CONTROL_ACTIVE,
    DELEGATED_CONTROL_OPTIONS,
    DOMAIN,
    STICKY_STATE_STORAGE_VERSION,
    status_store_key,
    total_energy_store_key,
)
from .helpers import (
    current_charging_seconds,
    datetime_to_schedule_date,
    expand_manual_schedule_events,
    is_momentarily_unplugged,
    same_session_start,
    select_last_charge,
    smart_schedule_events,
)

if TYPE_CHECKING:
    from . import PodHomeConfigEntry

_LOGGER = logging.getLogger(__name__)

# /charges lookback - 31 calendar days, since its from/to dates are both inclusive.
RECENT_CHARGES_LOOKBACK = datetime.timedelta(days=30)

# Adaptive polling constants. Polls are timed from the latest charger check-in (lastSeenAt):
# the charger checks in at most every 5 minutes, more often around a plug-in or charging ending.
FAST_POLL_INTERVAL = datetime.timedelta(seconds=60)
SLOW_POLL_INTERVAL = datetime.timedelta(seconds=300)
# Fast polling runs this long after a plug-in or a boost's start, until charging starts.
AWAITING_CHARGE_WINDOW = datetime.timedelta(minutes=5)
CHECK_IN_BUFFER = datetime.timedelta(seconds=5)
# How far back charge-overrides entries are debug-logged.
OVERRIDE_LOG_WINDOW = datetime.timedelta(hours=24)
# Longest gap between two consecutive charger check-ins, plus margin.
CHECK_IN_GAP_TOLERANCE = datetime.timedelta(minutes=6)
# Longest gap between check-ins that misses at most one check-in, plus margin.
MISSED_CHECK_IN_TOLERANCE = datetime.timedelta(minutes=11)
# How far back an open session's Charging energy readings are kept.
ENERGY_TRACE_WINDOW = datetime.timedelta(minutes=30)
# The largest api3 energy step over this span of charging is taken to bound what a later
# update can still add for it (unconfirmed).
ENERGY_STEP_WINDOW = datetime.timedelta(minutes=15)
# Shortest span of readings a charge rate is measured over.
ENERGY_RATE_MIN_SPAN = datetime.timedelta(minutes=15)
# How far back _charging_state_transitions_by_ppid keeps entries - bounds an otherwise
# unbounded-over-uptime list; a real charging session never spans this long.
CHARGING_STATE_TRANSITION_RETENTION = datetime.timedelta(days=2)

# Firmware/tariffs rarely change; re-checked on this cadence.
FIRMWARE_TARIFF_REFRESH_INTERVAL = datetime.timedelta(hours=6)

# /charges lists a session once its cable is unplugged: fetched every poll after an unplug (see
# _cable_unplugged_since_last_poll) until it lists that charger's newest closed api3 session, for
# at most CHARGES_AFTER_UNPLUG_WINDOW, otherwise on CHARGES_SAFETY_REFRESH_INTERVAL as a safety net for a
# missed unplug or a billing correction.
CHARGES_AFTER_UNPLUG_WINDOW = datetime.timedelta(minutes=30)
CHARGES_SAFETY_REFRESH_INTERVAL = datetime.timedelta(hours=6)

# How long a session api3 has closed but /charges hasn't listed yet stays the current charge.
API3_UNLISTED_SESSION_HOLD = datetime.timedelta(hours=24)

# api3's session/pod-id mapping (see async_create_api3_session()'s docstring) - account-level,
# rarely changes, same cadence as firmware/tariffs above.
API3_ACCOUNT_REFRESH_INTERVAL = datetime.timedelta(hours=6)

# A PodPointMobileConnectionError on GET /chargers, the one call whose failure is fatal to the whole
# poll, gets a few quick retries before giving up. That covers 429, 502, 503 and 504 as well as
# failed connections; other HTTP errors and auth errors aren't retried.
CONNECTION_RETRY_ATTEMPTS = 3
CONNECTION_RETRY_DELAY_SECONDS = 2

_NEVER_FETCHED = datetime.datetime.min.replace(tzinfo=datetime.timezone.utc)

# Errors from one API call that an optional fetch survives. PodPointMobileAuthError isn't one of them.
_FETCH_ERRORS = (PodPointMobileApiError, PodPointMobileConnectionError)

# Status's sticky timestamps persist across HA restarts via HA's own Store helper - they
# change every poll (up to once a minute), so the save is delayed/coalesced.
STICKY_STATE_SAVE_DELAY = 10  # seconds


async def _no_response() -> dict[str, Any]:
    """Stands in for a skipped call inside an asyncio.gather of _safe_call results."""
    return {}


def _safe_dict(value: object) -> dict[str, Any]:
    """Coerce a JSON value to a dict, discarding anything else. Guards nested .get() chains on
    response data that isn't guaranteed to match the expected shape at every level."""
    return value if isinstance(value, dict) else {}


@dataclass
class PodHomeCharge:
    """One charge session - a finished entry from mobile-api's /charges (latest_charge), or the
    live in-progress one from api3's charges endpoint (current_charge). ended_at is None on a
    current_charge; duration/energy_total/cost_amount are computed/read live rather than
    finalized.

    current_charge.duration is unset until _current_charge_duration() derives it (same poll)
    from this scheme's schedule/override data - frozen at the last known value on a poll where
    nothing can be refined against, or left None if nothing has ever been available to refine
    against for this session (see current_charging_seconds() in helpers.py)."""

    id: str
    started_at: datetime.datetime | None
    ended_at: datetime.datetime | None
    duration: int | None
    energy_total: float | None
    cost_amount: int | None
    cost_currency: str | None
    plugged_in_at: datetime.datetime | None
    unplugged_at: datetime.datetime | None


@dataclass
class PodHomeTariffWindow:
    """One recurring price window from /chargers/{ppid}/tariffs. `price` is whole currency
    units per kWh (e.g. 0.0863 = 8.63p). `end` can be earlier than `start` (wraps past
    midnight)."""

    days: list[str]
    start: str
    end: str
    price: float | None


@dataclass
class PodHomeRewards:
    """Account-wide rewards balance, from GET /reward-wallet - no per-charger dimension. GBP-
    denominated regardless of the account's own billing currency (a UK-specific rewards scheme
    with its own fixed unit). balance_miles/balance_points are the same balance in other units,
    kept as sensor attributes. allowance_balance_gbp/
    annual_allowance_gbp are an annual earnings cap, distinct from the balance itself;
    payout_threshold_gbp is the minimum balance needed before a payout can be requested."""

    balance_gbp: float | None
    balance_miles: float | None
    balance_points: int | None
    allowance_balance_gbp: float | None
    annual_allowance_gbp: float | None
    payout_threshold_gbp: float | None


@dataclass
class PodHomeFirmware:
    """From /chargers/{ppid}/firmware - a ppid-addressed replacement for the legacy
    /api3/v5/units/{unitId}/firmware path."""

    manifest_id: str | None
    update_available: bool | None
    serial_number: str | None


@dataclass
class PodHomeManualScheduleWindow:
    """One entry from /chargers/{ppid}/manual-schedules - a fixed, recurring charge window
    independent of Smart Charging. start_day/end_day are ISO day-of-week integers (1=Monday,
    7=Sunday); a window can in principle span two days (not observed live)."""

    uid: str | None
    start_day: int | None
    start_time: str | None
    end_day: int | None
    end_time: str | None
    is_active: bool | None


@dataclass
class PodHomeSmartScheduleWindow:
    """One entry from /chargers/{ppid}/smart-schedules/active - Smart Charging's concrete plan
    for the current plugged-in session. type is PLUGGED_IN (a point-in-time marker: only
    `timestamp` is set) or PAUSED/CHARGING (a window: `from_timestamp`/`to_timestamp`,
    `tariff_rate` only meaningful for CHARGING)."""

    type: str | None
    timestamp: datetime.datetime | None
    from_timestamp: datetime.datetime | None
    to_timestamp: datetime.datetime | None
    tariff_rate: str | None


@dataclass
class PodHomeVehicle:
    """The primary vehicle currently linked (via Enode) to a charger, from
    /smart-charging/delegated-controls/vehicles. Persists across plug/unplug -
    is_plugged_in/is_plugged_in_to_this_charger are the only fields that reflect that."""

    id: str
    display_name: str | None
    brand: str | None
    model: str | None
    battery_capacity_kwh: float | None
    battery_level_percent: int | None
    range_km: float | None
    is_charging: bool | None
    odometer_km: float | None
    ready_by: datetime.datetime | None
    # The vehicle's own plug state (chargeState.isPluggedIn) - true whenever it's plugged into
    # any charger, not necessarily a Pod Point one this account knows about. Distinct from
    # is_plugged_in_to_this_charger below, which comes from the charger-side link instead.
    is_plugged_in: bool | None
    is_plugged_in_to_this_charger: bool | None
    # Target charge level and who/what set it. charge_limit_source's confirmed values: "vehicle",
    # "user", "default". Only "default" additionally seen live.
    charge_limit_percent: int | None
    charge_limit_source: str | None
    # Smart Charging's live prediction for the current ready_by target, given constraints like
    # Charge Priority - distinct from charge_limit_percent (what was asked for).
    # cannot_meet_target_reason's confirmed values: "PRICE", "TIME". Only "PRICE" additionally
    # seen live.
    expected_charge_percent: int | None
    can_meet_target: bool | None
    cannot_meet_target_reason: str | None
    # Raw chargeState fields not otherwise surfaced - back the debug sensors. power_delivery_state
    # candidates: PLUGGED_IN:CHARGING/COMPLETE/FAULT/INITIALIZING/NO_POWER/STOPPED - only STOPPED
    # confirmed live. charge_rate/max_current only ever observed null on this account - unit/shape
    # unconfirmed. charge_time_remaining has been observed non-null live, including in Basic
    # Charging - unit still unconfirmed (minutes assumed).
    power_delivery_state: str | None
    is_fully_charged: bool | None
    charge_rate: float | None
    max_current: float | None
    charge_time_remaining: int | None
    # The literal per-day Smart Charging config from intents.details[] - what the Target
    # Charge/Ready By write entities actually read and write. All 7 days are confirmed live to
    # always be identical - representative day picked from whichever entry is first.
    intent_charge_by_time: str | None
    intent_charge_kwh: float | None
    # When Enode itself last synced this vehicle's chargeState, not when we last polled it -
    # confirmed live to lag the real world by a variable amount, exposed as an attribute
    # (Battery sensor).
    synced_at: datetime.datetime | None


@dataclass
class PodHomeCharger:
    """Aggregated view of one charger, built from several endpoint responses each poll."""

    ppid: str
    unit_id: int | None
    # The charger's reported timezone, or HA's default if missing or unknown.
    timezone: datetime.tzinfo
    model_style: str | None
    model_colour: str | None
    architecture: str | None
    connection_state: str | None
    charging_state: str | None
    delegated_control_status: str | None
    # When delegated_control_status last changed, from GET /smart-charging/delegated-controls/
    # {ppid} - the server's own record, not when pod_home itself first noticed.
    delegated_control_status_effective_from: datetime.datetime | None
    # Sticky signals backing Status's SuspendedEV/SuspendedEVSE handling (see charger_status() in
    # helpers.py) - the wall-clock time WE last observed each condition true, not a value from
    # the API itself. Whichever timestamp is most recent wins: Finished is only reported while
    # charge_finished_at is more recent than the other two, letting it survive chargingState
    # later wandering through Finishing/Preparing/SuspendedEVSE. Persisted across HA restarts via
    # Store (see _sticky_store below).
    charging_started_at: datetime.datetime | None
    cable_unplugged_at: datetime.datetime | None
    charge_finished_at: datetime.datetime | None
    connection_quality: int | None
    last_seen_at: datetime.datetime | None
    latest_charge: PodHomeCharge | None
    # The live in-progress charge, if one is active right now - from api3's charges endpoint,
    # not mobile-api's own /charges (which only shows finalized sessions). The Charge
    # duration/energy/cost sensors prefer this over latest_charge when set - see
    # PodHomeChargeDurationSensor's docstring in sensor.py. None when nothing is currently
    # charging, or api3 couldn't be reached this poll (non-fatal).
    current_charge: PodHomeCharge | None
    # Month-to-date figures - finalized charges only, matching what the app shows. Cost in minor
    # units (e.g. pence for GBP), matching cost_amount elsewhere - divided down in the sensor.
    month_energy_kwh: float | None
    month_cost_amount: int | None
    # Running lifetime-since-tracking-started totals - see PodHomeTotalEnergySensor's docstring
    # (sensor.py): incrementally accumulated from newly-finalized charges only, persisted via
    # Store, NOT including current_charge (the sensor adds that on top at display time).
    # total_started_at is the wall-clock time THIS ppid was first seen with no persisted total
    # yet, not the account's real charging history.
    total_energy_kwh: float | None
    total_started_at: datetime.datetime | None
    firmware: PodHomeFirmware | None
    tariff_windows: list[PodHomeTariffWindow] | None
    manual_schedule_windows: list[PodHomeManualScheduleWindow] | None
    smart_schedule_windows: list[PodHomeSmartScheduleWindow] | None
    vehicle: PodHomeVehicle | None
    # Smart Charging's account-level preference (GET/PATCH .../delegated-controls/{ppid}/
    # preferences) driving the Charge Priority select - both read and write. See
    # charging_priority_label()/max_price_for_charging_priority() in helpers.py.
    max_price: float | None
    # The active or upcoming boost ("Charge Now")'s end time - from
    # GET /chargers/{ppid}/charge-overrides, see _parse_charge_overrides() above for how "current"
    # is decided. None when there's no boost.
    boost_end_at: datetime.datetime | None
    # That boost's start (its requestedAt). None when there's no boost or it has no requestedAt.
    boost_start_at: datetime.datetime | None
    # Whether the charger's currently-configured tariff supports Smart Charging at all - a
    # tariff with more than two rates, or one where the supplier controls charging directly,
    # forces Basic Charging. From the same already-fetched tariffs response as tariff_windows
    # above. Not the source of truth for current mode (delegated_control_status is - see
    # schedule_mode() in helpers.py).
    smart_charging_supported: bool | None
    # Remote Lock's current state - GET /remote-lock/{ppid}, `RemoteLockDTO.offMode`. True
    # locked, False unlocked, None when the charger model doesn't support Remote Lock.
    remote_lock_off_mode: bool | None
    # Basic Charging's "Always on" mode - a non-deleted GET /chargers/{ppid}/charge-overrides
    # entry with no endAt at all (a Boost always has one - see _parse_charge_overrides() below).
    # Drives Charge Priority's Basic-mode read side (charge_priority_label_basic(), helpers.py) -
    # kept separate from boost_end_at, not folded in, since the two are different mechanisms.
    # None when charge-overrides has never successfully fetched for this ppid.
    always_on_active: bool | None
    # requestedAt of the newest boost or Always On entry still in effect. None when there isn't
    # one.
    override_requested_at: datetime.datetime | None


class _DurationSnapshot(NamedTuple):
    """An open session's last schedule/override-derived duration and its energy at the time."""

    session_id: str
    duration: int
    energy_total: float | None


# Absorbs float error when comparing kWh values reported to 0.1 kWh.
ENERGY_EPSILON = 1e-6


def _energy_step(readings: list[tuple[datetime.datetime, float]]) -> float:
    """The largest rise between consecutive readings over the last ENERGY_STEP_WINDOW."""
    if not readings:
        return 0.0
    cutoff = readings[-1][0] - ENERGY_STEP_WINDOW
    return max(
        (
            later[1] - earlier[1]
            for earlier, later in zip(readings, readings[1:])
            if later[0] >= cutoff
        ),
        default=0.0,
    )


def _energy_rate(readings: list[tuple[datetime.datetime, float]]) -> float | None:
    """kWh per second across the readings, or None over less than ENERGY_RATE_MIN_SPAN."""
    if len(readings) < 2:
        return None
    span = readings[-1][0] - readings[0][0]
    rise = readings[-1][1] - readings[0][1]
    if span < ENERGY_RATE_MIN_SPAN or rise <= 0:
        return None
    return rise / span.total_seconds()


class _EnergyTrace(NamedTuple):
    """An open session's (lastSeenAt, energy) readings at its recent Charging check-ins."""

    session_id: str
    readings: list[tuple[datetime.datetime, float]]


@dataclass
class _ChargingGap:
    """A gap in check-ins with Charging on both sides, and the charging time within it that
    the energy delivered proves."""

    session_id: str
    start: datetime.datetime
    end: datetime.datetime
    start_energy: float
    rate: float | None  # kWh per second; None credits nothing
    step: float  # kWh
    credited: float  # seconds


def _is_int(value: object) -> bool:
    """Whether value is an int (bools excluded)."""
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_dt(value: object) -> datetime.datetime | None:
    """Parse an ISO-8601 timestamp. Always returns a timezone-aware datetime (assumes UTC if
    the string has no offset), so a naive value never propagates into a comparison later."""
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        _LOGGER.debug("Couldn't parse timestamp %r", value)
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    return parsed


@dataclass
class PodHomeChargeOverrideState:
    """The account's currently-active boost or Always On override for one ppid, if any - a
    boost and Always On are mutually exclusive, classified together by _parse_charge_overrides()
    since both come from the same GET /chargers/{ppid}/charge-overrides list. Fetched every poll
    alongside preferences (not staleness-cached); only overwritten in the cache on a genuine
    list response, so a transient fetch failure doesn't flap an in-progress boost to None."""

    # The active or upcoming boost's end time - whichever non-deleted, not-yet-ended entry has
    # the latest requestedAt (list order isn't trusted). An entry with no endAt is never a boost.
    boost_end_at: datetime.datetime | None
    # That same boost entry's requestedAt, None if it has none.
    boost_start_at: datetime.datetime | None
    # Whether any non-deleted entry has no endAt at all.
    always_on_active: bool
    # requestedAt of the newest non-deleted boost or Always On entry still in effect.
    requested_at: datetime.datetime | None
    # Every override entry's real coverage interval (requestedAt -> earliest of endAt/deletedAt/
    # now) that could overlap the current session - deleted (cancelled) entries included, since
    # a cancelled override still charged for real up to when it was cancelled. Feeds the live
    # charge duration (current_charging_seconds(), helpers.py).
    override_events: list[tuple[datetime.datetime, datetime.datetime, str]]


def _parse_charge_overrides(
    charge_overrides_raw: list[Any],
    now: datetime.datetime,
    session_start: datetime.datetime | None,
) -> PodHomeChargeOverrideState:
    """Single pass over GET /chargers/{ppid}/charge-overrides - see PodHomeChargeOverrideState's
    docstring for what each field means. `session_start`, if known, skips building an event for
    an entry that couldn't possibly overlap the current session - a plain optimization (the
    account's full override history is returned every time, unbounded, confirmed live), not a
    correctness filter - current_charging_seconds() clips every event to [session_start, now]
    regardless."""
    best: tuple[datetime.datetime, datetime.datetime, datetime.datetime | None] | None = None
    always_on_active = False
    newest_requested_at: datetime.datetime | None = None
    override_events: list[tuple[datetime.datetime, datetime.datetime, str]] = []
    for raw_entry in charge_overrides_raw:
        entry = _safe_dict(raw_entry)
        requested_at = _parse_dt(entry.get("requestedAt"))
        end_at = _parse_dt(entry.get("endAt"))
        deleted_at = _parse_dt(entry.get("deletedAt"))

        if requested_at is not None:
            candidates = [t for t in (end_at, deleted_at) if t is not None]
            event_end = min(candidates) if candidates else now
            if event_end > requested_at and (session_start is None or event_end >= session_start):
                override_events.append(
                    (requested_at, event_end, "Always on" if end_at is None else "Boost")
                )

        # Current override state - deleted entries never count towards this.
        if deleted_at is not None:
            continue
        if end_at is not None and end_at <= now:
            continue
        if requested_at is not None and (
            newest_requested_at is None or requested_at > newest_requested_at
        ):
            newest_requested_at = requested_at
        if end_at is None:
            always_on_active = True
            continue
        resolved_requested_at = requested_at or end_at
        if best is None or resolved_requested_at > best[0]:
            best = (resolved_requested_at, end_at, requested_at)

    return PodHomeChargeOverrideState(
        boost_end_at=best[1] if best else None,
        boost_start_at=best[2] if best else None,
        always_on_active=always_on_active,
        requested_at=newest_requested_at,
        override_events=override_events,
    )


class PodHomeDataUpdateCoordinator(DataUpdateCoordinator[dict[str, PodHomeCharger]]):
    """Polls mobile-api.pod-point.com and builds a PodHomeCharger per ppid."""

    config_entry: "PodHomeConfigEntry"

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: "PodHomeConfigEntry",
        api: PodPointMobileApiClient,
        *,
        email: str,
        password: str | None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=config_entry,
            # Overwritten every poll by _async_adjust_poll_interval.
            update_interval=FAST_POLL_INTERVAL,
        )
        self.api = api
        # Needed for the api3 session call below (POST .../sessions requires the plain
        # email/password, not just the Firebase bearer token used to build `api` above).
        self._email = email
        self._password = password
        # Account-level billing currency, fetched once (not every poll). None until then.
        self.currency: str | None = None
        # The account's preferred distance unit ("mi"/"km", via GET /users'
        # preferences.unitOfDistance) - used to pick Range/Odometer's suggested display unit
        # (sensor.py). None until the first successful fetch.
        self.unit_of_distance: str | None = None
        # Staleness cadence for the fetch above.
        self._account_preferences_fetched_at: datetime.datetime | None = None
        # Account-wide rewards balance - see PodHomeRewards' docstring above. None until the
        # first successful fetch.
        self.rewards: PodHomeRewards | None = None
        self._rewards_fetched_at: datetime.datetime | None = None
        # Linked-vehicle data (battery/range/odometer/charge state) - one account-wide call, every
        # poll. Kept across a failed fetch.
        self._vehicle_by_ppid: dict[str, PodHomeVehicle] = {}
        # Per-charger data that rarely changes - fetched on FIRMWARE_TARIFF_REFRESH_INTERVAL and
        # cached, not gathered every poll. Retried sooner while still missing.
        self._firmware_by_ppid: dict[str, PodHomeFirmware] = {}
        self._firmware_fetched_at: dict[str, datetime.datetime] = {}
        self._timezones: dict[str, datetime.tzinfo | None] = {}
        self._tariff_windows_by_ppid: dict[str, list[PodHomeTariffWindow]] = {}
        self._tariff_windows_fetched_at: dict[str, datetime.datetime] = {}
        self._manual_schedules_by_ppid: dict[str, list[PodHomeManualScheduleWindow]] = {}
        self._manual_schedules_fetched_at: dict[str, datetime.datetime] = {}
        self._status_effective_from_by_ppid: dict[str, datetime.datetime | None] = {}
        self._status_effective_from_fetched_at: dict[str, datetime.datetime] = {}
        # offMode from GET /remote-lock/{ppid}: True locked, False unlocked, None unsupported by
        # this charger model (confirmed on a Solo 3; whether a supported model can also report
        # None is unconfirmed). Fetched every poll alongside preferences/charge_overrides below
        # once known to be set, otherwise on FIRMWARE_TARIFF_REFRESH_INTERVAL.
        self._remote_lock_off_mode_by_ppid: dict[str, bool | None] = {}
        self._remote_lock_fetched_at: dict[str, datetime.datetime] = {}
        # Fetched every poll alongside connectivity.
        self._max_price_by_ppid: dict[str, float | None] = {}
        # The account's active boost/Always On override, if any - also fetched every poll, same
        # reasoning as max_price above. See PodHomeChargeOverrideState's docstring.
        self._charge_override_by_ppid: dict[str, PodHomeChargeOverrideState] = {}
        # No separate staleness tracking - piggybacks on the tariffs fetch/cache below, since
        # it's parsed from that same already-fetched response, not a second API call.
        self._smart_charging_supported_by_ppid: dict[str, bool | None] = {}
        # The last successful /charges response's entries - Month energy/cost are summed from
        # these each poll. None until the first successful fetch.
        self._charge_entries: list[tuple[str, dict[str, Any], dict[str, Any]]] | None = None
        # /charges (latest_charge) is one account-wide call, not per-ppid, so its own staleness
        # is tracked as a single timestamp - see CHARGES_SAFETY_REFRESH_INTERVAL for cadence.
        self._charges_fetched_at: datetime.datetime | None = None
        # Each charger's last observed unplug, cleared once its session is listed - see
        # CHARGES_AFTER_UNPLUG_WINDOW.
        self._unplugged_at_by_ppid: dict[str, datetime.datetime] = {}
        # Merged across polls and persisted in the sticky Store, so a charge older than
        # RECENT_CHARGES_LOOKBACK survives restarts.
        self._latest_charge_by_ppid: dict[str, PodHomeCharge] = {}
        # Running lifetime-since-tracking-started totals - see PodHomeTotalEnergySensor's
        # docstring (sensor.py) and _accumulate_total_energy() below. Persisted via Store (same
        # file as the sticky Charger Status signals - see _sticky_store below), fed from the
        # same /charges response fetched above. _total_watermark_by_ppid holds each ppid's most
        # recently counted finalized charge's endedAt, so a poll never re-adds an already-counted
        # charge.
        self._total_energy_kwh_by_ppid: dict[str, float] = {}
        self._total_watermark_by_ppid: dict[str, datetime.datetime] = {}
        self._total_started_at_by_ppid: dict[str, datetime.datetime] = {}
        # api3 (mobile-api's proxy to the account's older backend generation) account-level
        # session/pod-id mapping. Rarely changes - refreshed on the same cadence as
        # firmware/tariffs below. `_api3_user_id` is None until the first successful session
        # call; `_api3_pod_id_by_ppid` maps this account's chargers to the id api3's /charges
        # endpoint uses to identify them - /pods' own `unit_id` field, NOT its `id` field, despite
        # /charges naming its own field `pod.id` (two different api3 endpoints using "id" for
        # different underlying values).
        self._api3_user_id: int | None = None
        self._api3_pod_id_by_ppid: dict[str, int] = {}
        self._api3_account_fetched_at: datetime.datetime | None = None
        # The live in-progress charge, if any (one account-wide call, filtered per-ppid by api3
        # pod id) - see _async_refresh_account_level_data for cadence.
        self._current_charge_by_ppid: dict[str, PodHomeCharge] = {}
        # Each charger's last derived open-session duration, persisted - see
        # _derive_charging_seconds().
        self._duration_snapshot_by_ppid: dict[str, _DurationSnapshot] = {}
        # Session id per charger whose duration is unknown: a gap in check-ins may hide when
        # charging stopped - see _check_check_in_gap().
        self._duration_unknown_by_ppid: dict[str, str] = {}
        # Each charger's latest lastSeenAt.
        self._last_seen_at_by_ppid: dict[str, datetime.datetime] = {}
        # Each charger's latest check-in with a known chargingState, and latest Charging
        # check-in, persisted - see _record_check_in().
        self._last_known_seen_at_by_ppid: dict[str, datetime.datetime] = {}
        self._last_known_state_by_ppid: dict[str, str] = {}
        self._last_charging_seen_at_by_ppid: dict[str, datetime.datetime] = {}
        # The (lastSeenAt, chargingState) before a check-in gap, awaiting a successful api3
        # charges fetch - see _record_check_in().
        self._pending_gap_by_ppid: dict[str, tuple[datetime.datetime, str]] = {}
        # Each charger's energy readings while charging, and the gaps charging on both sides in
        # its open session, persisted - see _record_energy().
        self._energy_trace_by_ppid: dict[str, _EnergyTrace] = {}
        self._charging_gaps_by_ppid: dict[str, list[_ChargingGap]] = {}
        # Each charger's newest closed api3 session, from the last successful api3 charges fetch.
        self._api3_newest_finished_by_ppid: dict[str, PodHomeCharge] = {}
        self._logged_api3_session_by_ppid: dict[str, tuple[Any, Any, Any, str]] = {}
        # Last value debug-logged per ppid by _log_if_changed().
        self._logged_by_key: dict[str, Any] = {}
        # False after a failed api3 charges fetch - retried every poll until it succeeds.
        self._api3_charges_ok = True
        # Whether api3 charges have been fetched successfully since startup.
        self._api3_charges_fetched = False
        self._warned_keys: set[str] = set()
        # The last charge-overrides entries logged per charger - see _log_recent_overrides().
        self._logged_overrides_by_ppid: dict[str, list[dict[str, Any]]] = {}
        # Wall-clock time WE observed each charger being plugged in, kept until it charges or is
        # unplugged. Drives adaptive polling.
        self._plugged_in_at: dict[str, datetime.datetime] = {}
        # Per-ppid (lastSeenAt, chargingState) pairs, recorded on genuine change - see
        # _record_charging_state_transition()/_confirmed_override_events().
        self._charging_state_transitions_by_ppid: dict[
            str, list[tuple[datetime.datetime, str]]
        ] = {}
        # Sticky signals for Status - see PodHomeCharger's docstring on these three fields.
        # Updated every poll.
        self._charging_started_at_by_ppid: dict[str, datetime.datetime] = {}
        self._cable_unplugged_at_by_ppid: dict[str, datetime.datetime] = {}
        self._charge_finished_at_by_ppid: dict[str, datetime.datetime] = {}
        # Scoped per config entry so a second Pod Home account gets its own file.
        self._sticky_store: Store[dict[str, Any]] = Store(
            hass, STICKY_STATE_STORAGE_VERSION, status_store_key(config_entry.entry_id)
        )
        # Separate Store (and separate load/save try/except below) from the sticky Charger
        # Status signals above.
        self._total_energy_store: Store[dict[str, Any]] = Store(
            hass, STICKY_STATE_STORAGE_VERSION, total_energy_store_key(config_entry.entry_id)
        )
        # Live PodHomeBoostDurationTime instances, keyed by ppid, used by button.py to reset the
        # entity after a boost.
        self.boost_duration_entities: dict[str, Any] = {}

    async def async_load_sticky_state(self) -> None:
        """Restore Status's sticky timestamps, each charger's latest charge and the Total Energy
        running total from a previous run. Called once, before the first refresh, from
        async_setup_entry. The two Stores are loaded independently - a failure loading one
        doesn't affect the other."""
        try:
            data = await self._sticky_store.async_load()
        except Exception:  # noqa: BLE001 - a corrupt/unreadable store file must not block setup
            _LOGGER.warning("Couldn't load saved charge-status state, starting fresh", exc_info=True)
            data = None
        if isinstance(data, dict):
            self._charging_started_at_by_ppid = self._parse_sticky_dict(data.get("charging_started_at"))
            self._cable_unplugged_at_by_ppid = self._parse_sticky_dict(data.get("cable_unplugged_at"))
            self._charge_finished_at_by_ppid = self._parse_sticky_dict(data.get("charge_finished_at"))
            self._latest_charge_by_ppid = self._parse_charge_dict(data.get("latest_charge"))
            self._charging_state_transitions_by_ppid = self._parse_transitions(
                data.get("charging_state_transitions")
            )
            self._load_check_ins(data)
            self._duration_snapshot_by_ppid = self._parse_duration_snapshots(
                data.get("duration_snapshot")
            )
            self._duration_unknown_by_ppid = self._parse_str_dict(data.get("duration_unknown"))
            self._energy_trace_by_ppid = self._parse_energy_traces(data.get("energy_trace"))
            self._charging_gaps_by_ppid = self._parse_charging_gaps(data.get("charging_gaps"))

        try:
            total_data = await self._total_energy_store.async_load()
        except Exception:  # noqa: BLE001 - a corrupt/unreadable store file must not block setup
            _LOGGER.warning("Couldn't load saved total-energy state, starting fresh", exc_info=True)
            return
        if not isinstance(total_data, dict):
            return
        self._total_watermark_by_ppid = self._parse_sticky_dict(total_data.get("total_watermark"))
        self._total_started_at_by_ppid = self._parse_sticky_dict(total_data.get("total_started_at"))
        self._total_energy_kwh_by_ppid = self._parse_number_dict(total_data.get("total_energy_kwh"))

    @staticmethod
    def _parse_number_dict(raw: object) -> dict[str, float]:
        if not isinstance(raw, dict):
            return {}
        result: dict[str, float] = {}
        for ppid, value in raw.items():
            if isinstance(value, (int, float)):
                result[ppid] = value
        return result

    def _load_check_ins(self, data: dict[str, Any]) -> None:
        """Restore the latest known and Charging check-ins, or derive them from the older
        last_seen_at and transitions keys."""
        if "last_known_seen_at" in data:
            self._last_known_seen_at_by_ppid = self._parse_sticky_dict(
                data.get("last_known_seen_at")
            )
            self._last_known_state_by_ppid = self._parse_str_dict(data.get("last_known_state"))
            self._last_charging_seen_at_by_ppid = self._parse_sticky_dict(
                data.get("last_charging_seen_at")
            )
            return
        last_seen_at = self._parse_sticky_dict(data.get("last_seen_at"))
        for ppid, transitions in self._charging_state_transitions_by_ppid.items():
            for (charging_at, state), (next_at, _) in zip(transitions, transitions[1:]):
                if state == CHARGING_STATE_CHARGING:
                    # The last Charging check-in is at most one check-in before the next entry.
                    self._last_charging_seen_at_by_ppid[ppid] = max(
                        charging_at, next_at - CHECK_IN_GAP_TOLERANCE
                    )
            known = [t for t in transitions if t[1] != CHARGING_STATE_UNKNOWN]
            if not known:
                continue
            state = known[-1][1]
            if transitions[-1][1] != CHARGING_STATE_UNKNOWN and ppid in last_seen_at:
                seen_at = last_seen_at[ppid]
                if state == CHARGING_STATE_CHARGING:
                    self._last_charging_seen_at_by_ppid[ppid] = seen_at
            elif state == CHARGING_STATE_CHARGING:
                seen_at = self._last_charging_seen_at_by_ppid.get(ppid, known[-1][0])
            else:
                seen_at = known[-1][0]
            self._last_known_seen_at_by_ppid[ppid] = seen_at
            self._last_known_state_by_ppid[ppid] = state

    @staticmethod
    def _parse_sticky_dict(raw: object) -> dict[str, datetime.datetime]:
        if not isinstance(raw, dict):
            return {}
        result: dict[str, datetime.datetime] = {}
        for ppid, value in raw.items():
            parsed = _parse_dt(value)
            if parsed:
                result[ppid] = parsed
        return result

    @staticmethod
    def _parse_charge_dict(raw: object) -> dict[str, PodHomeCharge]:
        if not isinstance(raw, dict):
            return {}
        result: dict[str, PodHomeCharge] = {}
        for ppid, value in raw.items():
            if not isinstance(value, dict) or not isinstance(value.get("id"), str):
                continue
            result[ppid] = PodHomeCharge(
                id=value["id"],
                started_at=_parse_dt(value.get("started_at")),
                ended_at=_parse_dt(value.get("ended_at")),
                duration=value["duration"] if _is_int(value.get("duration")) else None,
                energy_total=value.get("energy_total"),
                cost_amount=value.get("cost_amount"),
                cost_currency=value.get("cost_currency"),
                plugged_in_at=_parse_dt(value.get("plugged_in_at")),
                unplugged_at=_parse_dt(value.get("unplugged_at")),
            )
        return result

    @staticmethod
    def _parse_str_dict(raw: object) -> dict[str, str]:
        if not isinstance(raw, dict):
            return {}
        return {
            key: value
            for key, value in raw.items()
            if isinstance(key, str) and isinstance(value, str)
        }

    @staticmethod
    def _parse_duration_snapshots(raw: object) -> dict[str, _DurationSnapshot]:
        if not isinstance(raw, dict):
            return {}
        return {
            ppid: _DurationSnapshot(
                value["id"],
                value["duration"],
                value["energy"] if isinstance(value.get("energy"), (int, float)) else None,
            )
            for ppid, value in raw.items()
            if isinstance(value, dict)
            and isinstance(value.get("id"), str)
            and _is_int(value.get("duration"))
        }

    @staticmethod
    def _parse_energy_traces(raw: object) -> dict[str, _EnergyTrace]:
        if not isinstance(raw, dict):
            return {}
        result: dict[str, _EnergyTrace] = {}
        for ppid, value in raw.items():
            if not isinstance(value, dict) or not isinstance(value.get("id"), str):
                continue
            entries = value.get("readings")
            readings = [
                (seen_at, float(entry[1]))
                for entry in (entries if isinstance(entries, list) else [])
                if isinstance(entry, list)
                and len(entry) == 2
                and isinstance(entry[1], (int, float))
                and not isinstance(entry[1], bool)
                and (seen_at := _parse_dt(entry[0])) is not None
            ]
            if readings:
                result[ppid] = _EnergyTrace(value["id"], readings)
        return result

    @staticmethod
    def _parse_charging_gaps(raw: object) -> dict[str, list[_ChargingGap]]:
        if not isinstance(raw, dict):
            return {}
        result: dict[str, list[_ChargingGap]] = {}
        def number(value: object) -> bool:
            return isinstance(value, (int, float)) and not isinstance(value, bool)

        for ppid, entries in raw.items():
            gaps = [
                _ChargingGap(
                    entry["id"],
                    start,
                    end,
                    float(entry["start_energy"]),
                    float(entry["rate"]) if entry.get("rate") is not None else None,
                    float(entry["step"]),
                    float(entry["credited"]),
                )
                for entry in (entries if isinstance(entries, list) else [])
                if isinstance(entry, dict)
                and isinstance(entry.get("id"), str)
                and all(number(entry.get(key)) for key in ("start_energy", "step", "credited"))
                and (entry.get("rate") is None or (number(entry["rate"]) and entry["rate"] > 0))
                and (start := _parse_dt(entry.get("start"))) is not None
                and (end := _parse_dt(entry.get("end"))) is not None
            ]
            if gaps:
                result[ppid] = gaps
        return result

    @staticmethod
    def _parse_transitions(raw: object) -> dict[str, list[tuple[datetime.datetime, str]]]:
        if not isinstance(raw, dict):
            return {}
        result: dict[str, list[tuple[datetime.datetime, str]]] = {}
        for ppid, entries in raw.items():
            if not isinstance(entries, list):
                continue
            parsed = [
                (seen_at, entry[1])
                for entry in entries
                if isinstance(entry, list)
                and len(entry) == 2
                and isinstance(entry[1], str)
                and (seen_at := _parse_dt(entry[0])) is not None
            ]
            if parsed:
                result[ppid] = parsed
        return result

    @staticmethod
    def _charge_for_storage(charge: PodHomeCharge) -> dict[str, Any]:
        return {
            key: value.isoformat() if isinstance(value, datetime.datetime) else value
            for key, value in dataclasses.asdict(charge).items()
        }

    async def async_shutdown(self) -> None:
        """Write the saved state now, so an unload keeps it and no delayed save fires later."""
        await super().async_shutdown()
        for store, data in (
            (self._sticky_store, self._sticky_state_for_storage()),
            (self._total_energy_store, self._total_energy_state_for_storage()),
        ):
            try:
                await store.async_save(data)
            except Exception:  # noqa: BLE001 - a failed write must not block the unload
                _LOGGER.warning("Couldn't save %s on unload", store.key, exc_info=True)

    def _sticky_state_for_storage(self) -> dict[str, Any]:
        return {
            "charging_started_at": {
                p: dt.isoformat() for p, dt in self._charging_started_at_by_ppid.items()
            },
            "cable_unplugged_at": {
                p: dt.isoformat() for p, dt in self._cable_unplugged_at_by_ppid.items()
            },
            "charge_finished_at": {
                p: dt.isoformat() for p, dt in self._charge_finished_at_by_ppid.items()
            },
            "latest_charge": {
                p: self._charge_for_storage(c) for p, c in self._latest_charge_by_ppid.items()
            },
            "charging_state_transitions": {
                p: [[seen_at.isoformat(), state] for seen_at, state in entries]
                for p, entries in self._charging_state_transitions_by_ppid.items()
            },
            "last_known_seen_at": {
                p: dt.isoformat() for p, dt in self._last_known_seen_at_by_ppid.items()
            },
            "last_known_state": dict(self._last_known_state_by_ppid),
            "last_charging_seen_at": {
                p: dt.isoformat() for p, dt in self._last_charging_seen_at_by_ppid.items()
            },
            "duration_snapshot": {
                p: {"id": snap.session_id, "duration": snap.duration, "energy": snap.energy_total}
                for p, snap in self._duration_snapshot_by_ppid.items()
            },
            "duration_unknown": dict(self._duration_unknown_by_ppid),
            "energy_trace": {
                p: {
                    "id": trace.session_id,
                    "readings": [[seen_at.isoformat(), kwh] for seen_at, kwh in trace.readings],
                }
                for p, trace in self._energy_trace_by_ppid.items()
            },
            "charging_gaps": {
                p: [
                    {
                        "id": gap.session_id,
                        "start": gap.start.isoformat(),
                        "end": gap.end.isoformat(),
                        "start_energy": gap.start_energy,
                        "rate": gap.rate,
                        "step": gap.step,
                        "credited": gap.credited,
                    }
                    for gap in gaps
                ]
                for p, gaps in self._charging_gaps_by_ppid.items()
            },
        }

    def _total_energy_state_for_storage(self) -> dict[str, Any]:
        return {
            "total_watermark": {
                p: dt.isoformat() for p, dt in self._total_watermark_by_ppid.items()
            },
            "total_started_at": {
                p: dt.isoformat() for p, dt in self._total_started_at_by_ppid.items()
            },
            "total_energy_kwh": dict(self._total_energy_kwh_by_ppid),
        }

    def _warn_once(self, key: str, message: str) -> None:
        if key in self._warned_keys:
            _LOGGER.debug(message)
            return
        _LOGGER.warning(message)
        self._warned_keys.add(key)

    def _clear_warning(self, key: str) -> None:
        if key in self._warned_keys:
            _LOGGER.info("Recovered: %s", key)
            self._warned_keys.discard(key)

    @staticmethod
    def _stale(
        fetched_at: dict[str, datetime.datetime],
        ppid: str,
        now: datetime.datetime,
        interval: datetime.timedelta = FIRMWARE_TARIFF_REFRESH_INTERVAL,
    ) -> bool:
        return PodHomeDataUpdateCoordinator._value_stale(
            fetched_at.get(ppid, _NEVER_FETCHED), now, interval
        )

    @staticmethod
    def _value_stale(
        fetched_at: datetime.datetime | None,
        now: datetime.datetime,
        interval: datetime.timedelta = FIRMWARE_TARIFF_REFRESH_INTERVAL,
    ) -> bool:
        """Same staleness test as _stale(), for a single fetched_at value rather than a
        per-ppid dict."""
        return fetched_at is None or now - fetched_at >= interval

    async def _safe_call(
        self, key: str, message: str, coro: Coroutine[Any, Any, dict[str, Any] | list[Any]]
    ) -> dict[str, Any] | list[Any]:
        """Await `coro`; on an API or connection error, log (deduped) and return {} instead of
        raising.
        Most endpoints here return a dict; a couple (e.g. GET /chargers/{ppid}/firmware) return
        a bare list instead, passed through unchanged even when empty. Does not catch
        PodPointMobileAuthError, which propagates to _async_update_data.
        """
        try:
            result = await coro
            self._clear_warning(key)
            return result if isinstance(result, list) else result or {}
        except _FETCH_ERRORS as exc:
            self._warn_once(key, f"{message}: {exc}")
            return {}

    async def _fetch_smart_schedule(self, ppid: str) -> dict[str, Any]:
        """Like _safe_call, but one of these error responses is an expected, common state, not a
        real problem - logged at debug, not warning. Any other failure still goes through the
        normal _warn_once path.

        - 404 NO_ACTIVE_CHARGING_SESSION: nothing currently plugged in/scheduled.
        - 404 AFTER_INTENT_TIME: fires once the current Ready By target has passed, before a new
          one is set.
        - 412 NO_READY_BY_TIME: briefly, right after a plug-in."""
        key = f"smart_schedule:{ppid}"
        expected_errors = {
            (404, "NO_ACTIVE_CHARGING_SESSION"),
            (404, "AFTER_INTENT_TIME"),
            (412, "NO_READY_BY_TIME"),
        }
        try:
            result = await self.api.async_smart_schedule_active(ppid)
            self._clear_warning(key)
            return result or {}
        except _FETCH_ERRORS as exc:
            if (
                isinstance(exc, PodPointMobileApiError)
                and isinstance(exc.body, dict)
                and (exc.status, exc.body.get("error")) in expected_errors
            ):
                _LOGGER.debug("No active smart schedule for %s (%s): %s", ppid, exc.body.get("error"), exc)
                return {}
            self._warn_once(
                key, f"Couldn't fetch active smart schedule for {ppid} (non-fatal): {exc}"
            )
            return {}

    async def _async_fetch_account_preferences(self, now: datetime.datetime) -> None:
        """Fetch the account's billing currency and preferred distance unit together, from GET
        /users. Sets self.currency/self.unit_of_distance directly; leaves whichever was already
        known alone on a partial/failed response. Stamps _account_preferences_fetched_at on any
        successful response, even one where a field is legitimately absent."""
        try:
            users = await self.api.async_get_users()
        except _FETCH_ERRORS as exc:
            self._warn_once(
                "account_preferences", f"Couldn't fetch account preferences (will retry): {exc}"
            )
            return
        self._account_preferences_fetched_at = now
        currency = ((users or {}).get("balance") or {}).get("currency")
        if currency:
            self.currency = currency
        unit_of_distance = ((users or {}).get("preferences") or {}).get("unitOfDistance")
        if unit_of_distance:
            self.unit_of_distance = unit_of_distance

    async def _async_refresh_rewards(self, now: datetime.datetime) -> None:
        """Refresh the account-wide rewards balance (see PodHomeRewards' docstring above).
        Non-fatal - a failure leaves self.rewards unchanged. Doesn't stamp _rewards_fetched_at
        on failure, so a genuine fetch error gets retried next poll."""
        try:
            raw = await self.api.async_reward_wallet()
        except _FETCH_ERRORS as exc:
            self._warn_once("rewards", f"Couldn't fetch rewards balance (non-fatal): {exc}")
            return
        self._clear_warning("rewards")
        rewards = raw.get("rewards") or {}
        allowance = raw.get("allowance") or {}
        payments = raw.get("payments") or {}
        self.rewards = PodHomeRewards(
            balance_gbp=rewards.get("balanceGbp"),
            balance_miles=rewards.get("balanceMiles"),
            balance_points=rewards.get("balancePoints"),
            allowance_balance_gbp=allowance.get("balanceGbp"),
            annual_allowance_gbp=allowance.get("allowancePoundsEstimated"),
            payout_threshold_gbp=payments.get("thresholdGbp"),
        )
        self._rewards_fetched_at = now

    async def _async_refresh_api3_account(self, now: datetime.datetime) -> None:
        """Refresh api3's user_id and ppid->pod_id mapping. Non-fatal throughout: a failure means
        current_charge stays unavailable this poll. Doesn't stamp _api3_account_fetched_at
        unless both calls succeed, so a partial failure gets retried next poll."""
        if self._password is None:
            self._warn_once(
                "api3_session",
                "No password saved, so the live charge in progress isn't available (non-fatal)",
            )
            return
        try:
            session_resp = await self.api.async_create_api3_session(self._email, self._password)
        except _FETCH_ERRORS as exc:
            self._warn_once("api3_session", f"Couldn't create api3 session (non-fatal): {exc}")
            return
        user_id = ((session_resp or {}).get("sessions") or {}).get("user_id")
        if user_id is None:
            self._warn_once("api3_session", "api3 session response had no user_id (non-fatal)")
            return
        self._clear_warning("api3_session")
        self._api3_user_id = user_id

        try:
            pods_resp = await self.api.async_api3_pods(user_id)
        except _FETCH_ERRORS as exc:
            self._warn_once("api3_pods", f"Couldn't fetch api3 pods (non-fatal): {exc}")
            return
        self._clear_warning("api3_pods")
        self._api3_pod_id_by_ppid = {
            pod["ppid"]: pod["unit_id"]
            for pod in (pods_resp or {}).get("pods") or []
            if pod.get("ppid") and pod.get("unit_id") is not None
        }
        self._api3_account_fetched_at = now

    async def _async_refresh_api3_charges(self, api3_user_id: int, now: datetime.datetime) -> bool:
        """Refresh the live in-progress charge per ppid, from api3's charges endpoint - filtered
        by _api3_pod_id_by_ppid, since the endpoint returns every one of the account's pods'
        charges together, not scoped to one charger. Non-fatal. Entries come back newest-first,
        so the first open (ends_at is None) entry seen for a given ppid is the current one; with
        none open, the newest finished entry stays current while _awaiting_charges_listing()
        holds. An open entry's duration is derived separately, see _current_charge_duration().

        `api3_user_id` is passed in already-narrowed by the caller (self._api3_user_id, only
        called once it's confirmed set). Returns whether the fetch succeeded."""
        try:
            charges_resp = await self.api.async_api3_charges(api3_user_id)
        except _FETCH_ERRORS as exc:
            self._warn_once("api3_charges", f"Couldn't fetch api3 charges (non-fatal): {exc}")
            return False
        self._clear_warning("api3_charges")

        pod_id_to_ppid = {pod_id: ppid for ppid, pod_id in self._api3_pod_id_by_ppid.items()}
        current_by_ppid: dict[str, PodHomeCharge] = {}
        newest_finished_by_ppid: dict[str, PodHomeCharge] = {}
        raw_by_charge_id: dict[str, dict[str, Any]] = {}
        open_entry_seen = False
        unmatched_pod_ids: set[Any] = set()
        for entry in (charges_resp or {}).get("charges") or []:
            raw_pod_id = (entry.get("pod") or {}).get("id")
            ppid = pod_id_to_ppid.get(raw_pod_id) if raw_pod_id is not None else None
            if entry.get("ends_at") is not None:
                if ppid and ppid not in newest_finished_by_ppid:
                    finished = self._parse_api3_charge(entry)
                    if finished is not None:
                        newest_finished_by_ppid[ppid] = finished
                        raw_by_charge_id[finished.id] = entry
                continue
            open_entry_seen = True
            if not ppid:
                unmatched_pod_ids.add(raw_pod_id)
                continue  # unknown pod - see the warning below if this happens for every entry
            if ppid in current_by_ppid:
                continue  # this ppid's current charge was already found
            charge = self._parse_api3_charge(entry)
            if charge is not None:
                current_by_ppid[ppid] = charge
                raw_by_charge_id[charge.id] = entry
        for ppid, finished in newest_finished_by_ppid.items():
            if ppid not in current_by_ppid and self._awaiting_charges_listing(ppid, finished, now):
                current_by_ppid[ppid] = finished
        for ppid, charge in current_by_ppid.items():
            self._log_api3_session(ppid, raw_by_charge_id.get(charge.id, {}))
        # At least one open session and a real pod-id mapping to check it against, but none
        # matched - warn once.
        if open_entry_seen and pod_id_to_ppid and not current_by_ppid:
            self._warn_once(
                "api3_charges_unmatched",
                "api3 /charges has an open session, but its pod id didn't match any known "
                f"charger (tried: {unmatched_pod_ids}, known unit_ids: "
                f"{set(pod_id_to_ppid)}) - current_charge will stay unavailable until this is "
                "investigated",
            )
        else:
            self._clear_warning("api3_charges_unmatched")
        self._current_charge_by_ppid = current_by_ppid
        self._api3_newest_finished_by_ppid = newest_finished_by_ppid
        return True

    @staticmethod
    def _parse_api3_charge(entry: dict[str, Any]) -> PodHomeCharge | None:
        """An open entry's duration/cost are 0 live, so left None; a finished entry carries its
        charging time in charging_duration.raw. Its cost isn't tariff-based, so stays None."""
        started_at = _parse_dt(entry.get("starts_at"))
        entry_id = entry.get("id")
        if started_at is None or entry_id is None:
            return None
        ended_at = _parse_dt(entry.get("ends_at"))
        charging_seconds = _safe_dict(entry.get("charging_duration")).get("raw")
        billing = entry.get("billing_event") or {}
        return PodHomeCharge(
            id=str(entry_id),
            started_at=started_at,
            ended_at=ended_at,
            duration=charging_seconds
            if ended_at is not None and isinstance(charging_seconds, int)
            else None,
            energy_total=entry.get("kwh_used"),
            cost_amount=None,
            cost_currency=billing.get("currency")
            or (entry.get("billing_account") or {}).get("currency"),
            plugged_in_at=None,
            unplugged_at=None,
        )

    def _log_if_changed(self, key: str, value: Any, message: str, *args: Any) -> None:
        """Debug-log `message` when `value` differs from the last value logged under `key`."""
        if not _LOGGER.isEnabledFor(logging.DEBUG) or self._logged_by_key.get(key) == value:
            return
        self._logged_by_key[key] = value
        _LOGGER.debug(message, *args)

    def _log_api3_session(self, ppid: str, entry: dict[str, Any]) -> None:
        """Debug-log the api3 entry behind a charger's current charge whenever its id, end,
        energy or charging duration changes."""
        if not _LOGGER.isEnabledFor(logging.DEBUG):
            return
        key = (
            entry.get("id"),
            entry.get("ends_at"),
            entry.get("kwh_used"),
            repr(entry.get("charging_duration")),
        )
        if self._logged_api3_session_by_ppid.get(ppid) == key:
            return
        self._logged_api3_session_by_ppid[ppid] = key
        _LOGGER.debug(
            "api3 session for %s: id=%s starts_at=%s ends_at=%s kwh_used=%s charging_duration=%r",
            ppid,
            entry.get("id"),
            entry.get("starts_at"),
            entry.get("ends_at"),
            entry.get("kwh_used"),
            entry.get("charging_duration"),
        )

    def _awaiting_charges_listing(
        self, ppid: str, finished: PodHomeCharge, now: datetime.datetime
    ) -> bool:
        """Whether api3 has closed this session but /charges hasn't listed it yet - it then stays
        the current charge, so Total energy keeps its energy until the finalized entry replaces
        it (matched by started_at, which both APIs report identically)."""
        if (
            finished.started_at is None
            or finished.ended_at is None
            or now - finished.ended_at >= API3_UNLISTED_SESSION_HOLD
            # Ended before tracking started: Total energy won't count it once listed either.
            or finished.ended_at <= self._total_started_at_by_ppid.get(ppid, now)
        ):
            return False
        latest = self._latest_charge_by_ppid.get(ppid)
        if latest is None or latest.started_at is None:
            return True
        return finished.started_at > latest.started_at and not same_session_start(
            finished.started_at, latest.started_at
        )

    async def _async_update_data(self) -> dict[str, PodHomeCharger]:
        # A failed poll keeps this; a successful one replaces it with the check-in-aligned delay.
        self.update_interval = self._base_poll_interval(dt_util.utcnow())
        try:
            return await self._async_fetch_data()
        except PodPointMobileConnectionError as exc:
            raise UpdateFailed(
                str(exc),
                translation_domain=DOMAIN,
                translation_key="api_failed",
                translation_placeholders={"error": str(exc)},
            ) from exc
        except PodPointMobileAuthError as exc:
            raise ConfigEntryAuthFailed(
                str(exc),
                translation_domain=DOMAIN,
                translation_key="auth_failed",
                translation_placeholders={"error": str(exc)},
            ) from exc

    async def _async_with_connection_retry(
        self, attempt: Callable[[], Coroutine[Any, Any, list[dict[str, Any]]]]
    ) -> list[dict[str, Any]]:
        """Retry `attempt` (a zero-arg async callable performing one API call) up to
        CONNECTION_RETRY_ATTEMPTS times, but only for connection-level failures - see
        CONNECTION_RETRY_ATTEMPTS' comment above. Concretely typed for its one call site
        (async_list_chargers)."""
        last_exc: PodPointMobileConnectionError | None = None
        for attempt_number in range(CONNECTION_RETRY_ATTEMPTS):
            try:
                return await attempt()
            except PodPointMobileConnectionError as exc:
                last_exc = exc
                if attempt_number < CONNECTION_RETRY_ATTEMPTS - 1:
                    await asyncio.sleep(CONNECTION_RETRY_DELAY_SECONDS)
        # Reached only once the loop above has exhausted CONNECTION_RETRY_ATTEMPTS (always >= 1)
        # iterations, each of which either returns or sets last_exc before continuing.
        assert last_exc is not None
        raise last_exc

    async def _async_fetch_connectivity(
        self, chargers_raw: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """Connectivity fetched for every charger up front, so this poll's charging state and
        unplug decide the api3 and `/charges` fetches below. Missing-ppid entries are silently
        skipped here; the per-charger loop still logs its own warning for them once."""
        ppids: list[str] = []
        for raw in chargers_raw:
            raw_ppid = raw.get("ppid")
            if isinstance(raw_ppid, str) and raw_ppid:
                ppids.append(raw_ppid)
        if not ppids:
            return {}
        connectivity_results = await asyncio.gather(
            *(
                self._safe_call(
                    f"connectivity:{ppid}",
                    f"Couldn't fetch connectivity status for {ppid} (non-fatal)",
                    self.api.async_connectivity_status(ppid),
                )
                for ppid in ppids
            )
        )
        # A non-dict response reads as no connectivity data this poll.
        return {
            ppid: result if isinstance(result, dict) else {}
            for ppid, result in zip(ppids, connectivity_results)
        }

    async def _async_preflight_connectivity_and_vehicles(
        self, chargers_raw: list[dict[str, Any]], now: datetime.datetime
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        """Also returns any_charging_this_poll, needed by _async_refresh_account_level_data
        too."""
        connectivity_by_ppid = await self._async_fetch_connectivity(chargers_raw)
        # Decides the live api3 charge's cadence.
        any_charging_this_poll = any(
            connectivity.get("chargingState") == CHARGING_STATE_CHARGING
            for connectivity in connectivity_by_ppid.values()
        )
        account_preferences_stale = self._value_stale(self._account_preferences_fetched_at, now)

        # account_preferences and vehicles are independent of each other - gathered together.
        preflight_calls: dict[str, Any] = {
            "vehicles": self._safe_call(
                "vehicles", "Couldn't fetch smart-charging vehicles (non-fatal)",
                self.api.async_smart_charging_chargers_and_vehicles(),
            )
        }
        if account_preferences_stale:
            preflight_calls["account_preferences"] = self._async_fetch_account_preferences(now)
        preflight_results = dict(
            zip(preflight_calls.keys(), await asyncio.gather(*preflight_calls.values()))
        )
        vehicles_raw = preflight_results.get("vehicles")
        if isinstance(vehicles_raw, list):
            self._vehicle_by_ppid = self._vehicle_per_ppid(vehicles_raw)

        return connectivity_by_ppid, any_charging_this_poll

    async def _async_refresh_account_level_data(
        self,
        now: datetime.datetime,
        any_charging_this_poll: bool,
        unplugged_ppids: set[str],
        month_window_start: datetime.date,
    ) -> None:
        """Refreshes whichever of charges/api3-account-mapping/rewards/the live api3 charge are
        due this poll - account-level, fetched once regardless of charger count. Mutates
        self state directly, matching _async_refresh_rewards() etc."""
        for ppid in unplugged_ppids:
            self._unplugged_at_by_ppid[ppid] = now
        self._unplugged_at_by_ppid = {
            ppid: unplugged_at
            for ppid, unplugged_at in self._unplugged_at_by_ppid.items()
            if now - unplugged_at < CHARGES_AFTER_UNPLUG_WINDOW
        }
        session_data_due = bool(self._unplugged_at_by_ppid) or self._value_stale(
            self._charges_fetched_at, now, CHARGES_SAFETY_REFRESH_INTERVAL
        )
        # api3 account mapping (user_id, ppid->pod_id) - own conservative cadence (it changes
        # essentially never).
        api3_account_stale = self._value_stale(
            self._api3_account_fetched_at, now, API3_ACCOUNT_REFRESH_INTERVAL
        )
        # Rewards balance - account-wide, no per-charger dimension, fetched once per account on
        # the same conservative cadence as firmware/tariffs/api3 account mapping.
        rewards_stale = self._value_stale(self._rewards_fetched_at, now)
        # api3_account/rewards are independent of each other - gathered together.
        account_calls: list[Coroutine[Any, Any, None]] = []
        if api3_account_stale:
            account_calls.append(self._async_refresh_api3_account(now))
        if rewards_stale:
            account_calls.append(self._async_refresh_rewards(now))
        if account_calls:
            await asyncio.gather(*account_calls)

        # api3 closes a session and /charges lists it at unplug. Outside charging both are
        # fetched in the same poll, api3 first, so Total energy's live part and the finished
        # session swap in one update.
        # Also fetched on the poll after charging stops, so the session's final energy is read.
        charging_last_poll = any(
            charger.charging_state == CHARGING_STATE_CHARGING
            for charger in (self.data or {}).values()
        )
        api3_user_id = self._api3_user_id
        if api3_user_id is not None and (
            any_charging_this_poll
            or charging_last_poll
            or session_data_due
            or not self._api3_charges_ok
        ):
            self._api3_charges_ok = await self._async_refresh_api3_charges(api3_user_id, now)
            self._api3_charges_fetched = self._api3_charges_fetched or self._api3_charges_ok
        charges_fetched = session_data_due and await self._async_refresh_charges(
            now, month_window_start
        )
        if charges_fetched:
            self._charges_fetched_at = now
        if charges_fetched and api3_user_id is not None and self._api3_charges_ok:
            self._current_charge_by_ppid = {
                ppid: charge
                for ppid, charge in self._current_charge_by_ppid.items()
                if charge.ended_at is None or self._awaiting_charges_listing(ppid, charge, now)
            }
            for ppid in [p for p in self._unplugged_at_by_ppid if self._session_listed(p)]:
                del self._unplugged_at_by_ppid[ppid]

    def _session_listed(self, ppid: str) -> bool:
        """Whether /charges lists this charger's newest closed api3 session, with none open."""
        open_charge = self._current_charge_by_ppid.get(ppid)
        finished = self._api3_newest_finished_by_ppid.get(ppid)
        latest = self._latest_charge_by_ppid.get(ppid)
        if (
            (open_charge is not None and open_charge.ended_at is None)
            or finished is None
            or finished.started_at is None
            or latest is None
            or latest.started_at is None
        ):
            return False
        return latest.started_at > finished.started_at or same_session_start(
            latest.started_at, finished.started_at
        )

    async def _async_refresh_charges(
        self, now: datetime.datetime, month_window_start: datetime.date
    ) -> bool:
        """Returns whether the fetch succeeded."""
        today_utc = dt_util.now(datetime.timezone.utc).date()
        charges_raw = await self._safe_call(
            "charges", "Couldn't fetch recent charges (non-fatal)",
            self.api.async_charges(
                min(today_utc - RECENT_CHARGES_LOOKBACK, month_window_start), today_utc
            ),
        )
        if not isinstance(charges_raw, dict) or not charges_raw:
            return False
        charge_entries = list(self._charge_entries_by_ppid(charges_raw))
        self._charge_entries = charge_entries
        self._latest_charge_by_ppid.update(self._latest_charge_per_ppid(charge_entries))
        self._accumulate_total_energy(charge_entries, now)
        return True

    async def _async_resolve_timezone(self, timezone_name: object) -> datetime.tzinfo:
        """The tzinfo for a charger's reported timezone name, or HA's default if missing or
        unknown."""
        if not isinstance(timezone_name, str) or not timezone_name:
            return dt_util.get_default_time_zone()
        if timezone_name not in self._timezones:
            try:
                tz = await dt_util.async_get_time_zone(timezone_name)
            except (OSError, ValueError):
                tz = None
            if tz is None:
                _LOGGER.debug("Unrecognized timezone %r, using HA's default", timezone_name)
            self._timezones[timezone_name] = tz
        return self._timezones[timezone_name] or dt_util.get_default_time_zone()

    @staticmethod
    def _month_window_start(timezones: list[datetime.tzinfo]) -> datetime.date:
        """The day before the earliest charger-local 1st of the month, so /charges covers every
        session that started in any charger's current month whatever the server's date zone."""
        month_starts = [dt_util.now(tz).date().replace(day=1) for tz in timezones]
        return min(month_starts) - datetime.timedelta(days=1)

    def _month_to_date_totals(
        self, ppid: str, tz: datetime.tzinfo, month_start_local: datetime.date
    ) -> tuple[float | None, int | None]:
        """Energy (kWh) and cost (minor units) of this charger's finalized sessions that started
        this local calendar month - the month the app attributes each session to."""
        if self._charge_entries is None:
            return None, None
        energy: float | None = 0.0
        cost: int | None = 0
        for entry_ppid, entry, _charger in self._charge_entries:
            started_at = _parse_dt(entry.get("startedAt"))
            if (
                entry_ppid != ppid
                or entry.get("endedAt") is None
                or started_at is None
                or started_at.astimezone(tz).date()
                < month_start_local
            ):
                continue
            entry_energy = entry.get("energyTotal")
            entry_cost = (entry.get("cost") or {}).get("amount")
            energy = None if energy is None or entry_energy is None else energy + entry_energy
            cost = None if cost is None or entry_cost is None else cost + entry_cost
        return (None if energy is None else round(energy, 3)), cost

    async def _async_fetch_data(self) -> dict[str, PodHomeCharger]:
        try:
            chargers_raw = await self._async_with_connection_retry(self.api.async_list_chargers)
        except _FETCH_ERRORS as exc:
            raise UpdateFailed(
                str(exc),
                translation_domain=DOMAIN,
                translation_key="api_failed",
                translation_placeholders={"error": str(exc)},
            ) from exc

        # Captured once and reused for every staleness check this poll, so every check stays
        # consistent with the others.
        now = dt_util.utcnow()

        connectivity_by_ppid, any_charging_this_poll = (
            await self._async_preflight_connectivity_and_vehicles(chargers_raw, now)
        )

        if not chargers_raw:
            if self.data:
                self._warn_once(
                    "empty_chargers",
                    "GET /chargers returned no chargers this poll; keeping previous data",
                )
                self._sticky_store.async_delay_save(
                    self._sticky_state_for_storage, STICKY_STATE_SAVE_DELAY
                )
                self._total_energy_store.async_delay_save(
                    self._total_energy_state_for_storage, STICKY_STATE_SAVE_DELAY
                )
                self._async_adjust_poll_interval(self.data)
                return self.data
            return {}
        self._clear_warning("empty_chargers")

        unplugged_ppids = {
            ppid
            for ppid, connectivity in connectivity_by_ppid.items()
            if self._cable_unplugged_since_last_poll(ppid, connectivity.get("chargingState"))
        }
        timezones = [await self._async_resolve_timezone(raw.get("timezone")) for raw in chargers_raw]
        await self._async_refresh_account_level_data(
            now, any_charging_this_poll, unplugged_ppids, self._month_window_start(timezones)
        )

        result: dict[str, PodHomeCharger] = {}
        for raw, tz in zip(chargers_raw, timezones, strict=True):
            charger = await self._async_build_charger(raw, tz, now, connectivity_by_ppid)
            if charger is not None:
                result[charger.ppid] = charger
        self._sync_device_sw_versions(result)
        self._async_remove_stale_chargers(result)

        # Coalesced - the sticky dicts can change up to once a minute.
        self._sticky_store.async_delay_save(self._sticky_state_for_storage, STICKY_STATE_SAVE_DELAY)
        self._total_energy_store.async_delay_save(
            self._total_energy_state_for_storage, STICKY_STATE_SAVE_DELAY
        )

        self._async_adjust_poll_interval(result)
        return result

    def _cable_unplugged_since_last_poll(self, ppid: str, charging_state: str | None) -> bool:
        """Whether this charger's cable wasn't known to be unplugged on the previous poll and is
        now."""
        previous = self.data.get(ppid) if self.data else None
        return (
            previous is not None
            and not is_momentarily_unplugged(previous.charging_state)
            and is_momentarily_unplugged(charging_state)
        )

    def _sync_device_sw_versions(self, chargers: dict[str, PodHomeCharger]) -> None:
        """Keep each charger's device registry sw_version in step with its firmware."""
        registry = dr.async_get(self.hass)
        device_by_ppid = {
            identifier: device
            for device in dr.async_entries_for_config_entry(registry, self.config_entry.entry_id)
            for domain, identifier in device.identifiers
            if domain == DOMAIN
        }
        for ppid, charger in chargers.items():
            sw_version = charger.firmware.manifest_id if charger.firmware else None
            device = device_by_ppid.get(ppid)
            if sw_version is not None and device is not None and device.sw_version != sw_version:
                registry.async_update_device(device.id, sw_version=sw_version)

    @property
    def active_device_identifiers(self) -> set[str]:
        """Identifiers of the devices that exist on the account right now: the account device,
        each charger and each linked vehicle."""
        identifiers = {self.config_entry.entry_id}
        for ppid, charger in (self.data or {}).items():
            identifiers.add(ppid)
            if charger.vehicle is not None:
                identifiers.add(charger.vehicle.id)
        return identifiers

    def _async_remove_stale_chargers(self, chargers: dict[str, PodHomeCharger]) -> None:
        """Remove the devices of chargers that have left the account. Charger devices carry their
        ppid as serial number; vehicle and account devices have none."""
        if not chargers:
            return
        registry = dr.async_get(self.hass)
        for device in dr.async_entries_for_config_entry(registry, self.config_entry.entry_id):
            if device.serial_number and device.serial_number not in chargers:
                registry.async_update_device(
                    device.id, remove_config_entry_id=self.config_entry.entry_id
                )

    async def _async_fetch_stale_per_charger_data(
        self, ppid: str, now: datetime.datetime
    ) -> None:
        """Fetches whichever of firmware/tariffs/manual-schedules/delegated-control-detail are
        due this poll for this ppid, gathered together. Each cached independently, so a
        partial-failure poll still keeps whichever succeeded."""
        stale_calls: dict[str, Any] = {}
        if self._stale(self._firmware_fetched_at, ppid, now):
            stale_calls["firmware"] = self._safe_call(
                f"firmware:{ppid}",
                f"Couldn't fetch firmware for {ppid} (non-fatal, will retry)",
                self.api.async_charger_firmware(ppid),
            )
        if self._stale(self._tariff_windows_fetched_at, ppid, now):
            stale_calls["tariffs"] = self._safe_call(
                f"tariffs:{ppid}",
                f"Couldn't fetch tariffs for {ppid} (non-fatal, will retry)",
                self.api.async_tariffs(ppid),
            )
        if self._stale(self._manual_schedules_fetched_at, ppid, now):
            stale_calls["manual_schedules"] = self._safe_call(
                f"manual_schedules:{ppid}",
                f"Couldn't fetch manual schedules for {ppid} (non-fatal, will retry)",
                self.api.async_manual_schedules(ppid),
            )
        if self._stale(self._status_effective_from_fetched_at, ppid, now):
            stale_calls["delegated_control"] = self._safe_call(
                f"delegated_control:{ppid}",
                f"Couldn't fetch delegated control detail for {ppid} (non-fatal, will retry)",
                self.api.async_delegated_control(ppid),
            )

        if not stale_calls:
            return
        results = dict(zip(stale_calls.keys(), await asyncio.gather(*stale_calls.values())))

        # Only stamp fetched_at once parsing actually produced something, so a
        # bad/unexpected response gets retried next poll.
        firmware_raw = results.get("firmware")
        if firmware_raw:
            firmware = self._parse_firmware(firmware_raw)
            if firmware:
                self._firmware_by_ppid[ppid] = firmware
                self._firmware_fetched_at[ppid] = now

        tariffs_raw = results.get("tariffs")
        if tariffs_raw:
            tariff_windows = self._parse_tariff_windows(tariffs_raw)
            if tariff_windows:
                self._tariff_windows_by_ppid[ppid] = tariff_windows
                self._tariff_windows_fetched_at[ppid] = now
            self._smart_charging_supported_by_ppid[ppid] = (
                self._parse_smart_charging_supported(tariffs_raw)
            )

        manual_schedules_raw = results.get("manual_schedules")
        if manual_schedules_raw:
            manual_schedule_windows = self._parse_manual_schedules(manual_schedules_raw)
            if manual_schedule_windows:
                self._manual_schedules_by_ppid[ppid] = manual_schedule_windows
                self._manual_schedules_fetched_at[ppid] = now

        delegated_control_raw = results.get("delegated_control")
        if isinstance(delegated_control_raw, dict) and delegated_control_raw:
            status_effective_from = _parse_dt(delegated_control_raw.get("statusEffectiveFrom"))
            if status_effective_from:
                self._status_effective_from_by_ppid[ppid] = status_effective_from
            self._status_effective_from_fetched_at[ppid] = now

    def _record_charging_state_transition(
        self, ppid: str, charging_state: str | None, last_seen_at: datetime.datetime | None
    ) -> bool:
        """Records (lastSeenAt, chargingState) whenever chargingState differs from the last
        recorded entry - anchored on the charger's own lastSeenAt, not our poll time
        (chargingState has no timestamp of its own). Feeds _confirmed_override_events() and
        _last_charging_check_in() below. Returns whether a transition was recorded."""
        if charging_state is None or last_seen_at is None:
            return False
        transitions = self._charging_state_transitions_by_ppid.setdefault(ppid, [])
        if transitions and transitions[-1][1] == charging_state:
            return False
        transitions.append((last_seen_at, charging_state))
        cutoff = last_seen_at - CHARGING_STATE_TRANSITION_RETENTION
        while transitions and transitions[0][0] < cutoff:
            transitions.pop(0)
        return True

    @staticmethod
    def _has_confirmed_energy(current_charge: PodHomeCharge) -> bool:
        """Whether api3 reports any energy delivered in this session."""
        return current_charge.energy_total is not None and current_charge.energy_total > 0

    def _confirmed_override_events(
        self,
        ppid: str,
        override_events: list[tuple[datetime.datetime, datetime.datetime, str]],
        session_start: datetime.datetime,
    ) -> list[tuple[datetime.datetime, datetime.datetime, str]]:
        """A fresh override's own creation can't be trusted in advance - nothing could have
        synced before it existed - so its credited start waits for a confirmed Charging
        transition at/after requestedAt, dropped entirely if not yet confirmed. An override that
        already existed before this session began (requestedAt < session_start - e.g. Always On
        surviving a cable unplug/replug) is trusted from session_start directly, same reasoning
        as a long-standing schedule. Each event's own end is left untouched - already correctly
        bounded by the existing interval-clipping, and by _last_charging_check_in() below for an
        early stop or cancellation lag."""
        transitions = self._charging_state_transitions_by_ppid.get(ppid, [])
        confirmed: list[tuple[datetime.datetime, datetime.datetime, str]] = []
        for start, end, summary in override_events:
            if start < session_start:
                confirmed.append((session_start, end, summary))
                continue
            # Already confirmed Charging as of `start` (e.g. a boost extending an already
            # in-progress charge) - trusted from `start` directly. chargingState only records a
            # transition on genuine change, so it would never record a fresh confirmation here.
            state_at_start = next(
                (state for ts, state in reversed(transitions) if ts <= start), None
            )
            if state_at_start == CHARGING_STATE_CHARGING:
                confirmed.append((start, end, summary))
                continue
            confirmed_start = next(
                (
                    ts
                    for ts, state in transitions
                    if state == CHARGING_STATE_CHARGING and ts >= start
                ),
                None,
            )
            if confirmed_start is not None:
                confirmed.append((confirmed_start, end, summary))
        return confirmed

    def _last_charging_check_in(
        self, ppid: str, session_start: datetime.datetime
    ) -> datetime.datetime | None:
        """The end of the countable charging time: the latest check-in that saw Charging in
        this session, or None when none has."""
        seen_at = self._last_charging_seen_at_by_ppid.get(ppid)
        transitions = self._charging_state_transitions_by_ppid.get(ppid, [])
        started = [ts for ts, state in transitions if state == CHARGING_STATE_CHARGING]
        candidates = [ts for ts in (seen_at, started[-1] if started else None) if ts is not None]
        if not candidates or max(candidates) < session_start:
            return None
        return max(candidates)

    def _in_check_in_gap(self, ppid: str, now: datetime.datetime) -> bool:
        """Whether the charger was last seen Charging and has missed more than one check-in
        since."""
        seen_at = self._last_known_seen_at_by_ppid.get(ppid)
        return (
            seen_at is not None
            and self._last_known_state_by_ppid.get(ppid) == CHARGING_STATE_CHARGING
            and now - seen_at > MISSED_CHECK_IN_TOLERANCE
        )

    def _resolve_schedule_events(
        self,
        ppid: str,
        now: datetime.datetime,
        tz: datetime.tzinfo,
        delegated_control_status: str | None,
        smart_schedule_windows: list[PodHomeSmartScheduleWindow] | None,
        session_start: datetime.datetime,
    ) -> tuple[list[tuple[datetime.datetime, datetime.datetime, str]] | None, bool]:
        """Builds this poll's schedule_events for whichever Charging Scheme is active, plus
        session_has_schedule (whether a schedule has ever been available to refine against for
        this session, not just this poll)."""
        if delegated_control_status == DELEGATED_CONTROL_ACTIVE:
            # Smart Charging always attempts this fetch fresh every poll (no persistent
            # cache). None (not []) when this poll's fetch came back empty - distinct from a
            # real, possibly-empty events list, so current_charging_seconds() can tell "nothing
            # to work with" from "schedule fetched, nothing overlapped" (a real 0).
            schedule_events = (
                smart_schedule_events(smart_schedule_windows, session_start, now)
                if smart_schedule_windows else None
            )
            # Smart mode has no persistent cache to check, so this is unconditional; both
            # feed the same discriminator below regardless.
            session_has_schedule = True
        else:
            manual_schedule_windows = self._manual_schedules_by_ppid.get(ppid)
            schedule_events = (
                expand_manual_schedule_events(
                    manual_schedule_windows,
                    datetime_to_schedule_date(session_start, tz),
                    # +1 day: expand_manual_schedule_events treats range_end as
                    # exclusive, but "now" itself must be covered.
                    datetime_to_schedule_date(now, tz) + datetime.timedelta(days=1),
                    tz,
                )
                if manual_schedule_windows else None
            )
            # Cached (self._manual_schedules_by_ppid), so this reflects whether a
            # schedule has EVER been fetched for this ppid, not just this poll.
            session_has_schedule = manual_schedule_windows is not None
        return schedule_events, session_has_schedule

    def _derive_charging_seconds(
        self,
        ppid: str,
        now: datetime.datetime,
        current_charge: PodHomeCharge,
        session_start: datetime.datetime,
        schedule_events: list[tuple[datetime.datetime, datetime.datetime, str]] | None,
        session_has_schedule: bool,
    ) -> int | None:
        """The energy gate, override confirmation, and freeze/fallback logic behind
        _current_charge_duration()'s returned duration."""
        if not self._has_confirmed_energy(current_charge):
            # Genuinely unknown - e.g. a vehicle that's already full may never draw any power
            # this session despite a schedule window/override being open.
            # Bypasses the freeze/fallback logic below entirely - that's for a schedule/override
            # signal that's momentarily unavailable THIS poll, a different situation from "no
            # energy has been confirmed yet" (energy_total is monotonic, so once confirmed it
            # stays confirmed - this branch only ever applies before the very first confirmation).
            self._log_duration_path(ppid, current_charge, "unknown: no energy confirmed yet")
            return None
        unknown_session = self._duration_unknown_by_ppid.get(ppid)
        if unknown_session == current_charge.id:
            self._log_duration_path(ppid, current_charge, "unknown: marked after a check-in gap")
            return None
        if unknown_session is not None:
            del self._duration_unknown_by_ppid[ppid]
        if self._in_check_in_gap(ppid, now):
            self._log_duration_path(
                ppid, current_charge, "unknown: charger missed check-ins while charging"
            )
            return None
        override_state = self._charge_override_by_ppid.get(ppid)
        override_events = self._confirmed_override_events(
            ppid,
            override_state.override_events if override_state else [],
            session_start,
        )
        charging_until = self._last_charging_check_in(ppid, session_start)
        if charging_until is not None:
            counted_until = min(charging_until, now)
            charging_seconds = current_charging_seconds(
                schedule_events, session_start, counted_until, override_events=override_events,
            )
            if charging_seconds is not None:
                self._log_duration_path(ppid, current_charge, "schedule/override")
                unproven = sum(
                    max(
                        (
                            current_charging_seconds(
                                schedule_events, gap.start, min(gap.end, counted_until),
                                override_events=override_events,
                            )
                            or 0
                        )
                        - gap.credited,
                        0.0,
                    )
                    for gap in self._charging_gaps_by_ppid.get(ppid, [])
                    if gap.session_id == current_charge.id and gap.start < counted_until
                )
                return max(charging_seconds - int(unproven), 0)
        snapshot = self._duration_snapshot_by_ppid.get(ppid)
        if snapshot is not None and not self._energy_delivered_since_snapshot(
            ppid, current_charge
        ):
            self._log_duration_path(ppid, current_charge, "saved snapshot")
            return snapshot.duration
        if charging_until is None:
            self._log_duration_path(ppid, current_charge, "unknown: no Charging check-in seen")
            return None
        # current_charging_seconds() only returns None when schedule_events is None AND
        # override_events is empty, so override_events is empty here too -
        # session_has_schedule alone decides freeze vs. fallback below.
        if not session_has_schedule:
            # Duration stays unknown when nothing has ever been available to refine against.
            self._log_duration_path(
                ppid, current_charge, "unknown: no schedule ever fetched for this session"
            )
            return None
        previous_charger = self.data.get(ppid) if self.data else None
        previous_charge = previous_charger.current_charge if previous_charger else None
        if previous_charge is not None and previous_charge.id == current_charge.id:
            self._log_duration_path(
                ppid, current_charge,
                "previous poll's value" if previous_charge.duration is not None
                else "unknown: previous poll's value was unknown",
            )
            return previous_charge.duration
        # First poll of this session with no refinement yet - unknown.
        self._log_duration_path(
            ppid, current_charge,
            "unknown: no schedule or override this poll, energy since the snapshot, "
            "no previous poll of this session",
        )
        return None

    def _log_duration_path(self, ppid: str, current_charge: PodHomeCharge, path: str) -> None:
        """Debug-log which path decided the live charge duration, whenever it changes."""
        self._log_if_changed(
            f"duration_path:{ppid}",
            (current_charge.id, path),
            "Charge duration for %s session %s: %s (energy=%s)",
            ppid, current_charge.id, path, current_charge.energy_total,
        )

    def _current_charge_duration(
        self,
        ppid: str,
        now: datetime.datetime,
        tz: datetime.tzinfo,
        delegated_control_status: str | None,
        smart_schedule_windows: list[PodHomeSmartScheduleWindow] | None,
    ) -> PodHomeCharge | None:
        """Derives the live in-progress charge's actual cumulative charging time from this
        scheme's own schedule (+ any active override) if available - see
        current_charging_seconds() in helpers.py. Returns self._current_charge_by_ppid's
        current value for this ppid unchanged (including None) if there's no live session, its
        started_at isn't known yet, or it's a finished session awaiting /charges. Also writes the
        result back into that same dict, not just the returned value."""
        current_charge = self._current_charge_by_ppid.get(ppid)
        if (
            current_charge is None
            or current_charge.started_at is None
            or current_charge.ended_at is not None
        ):
            return current_charge
        session_start = current_charge.started_at
        schedule_events, session_has_schedule = self._resolve_schedule_events(
            ppid, now, tz, delegated_control_status, smart_schedule_windows, session_start,
        )
        charging_seconds = self._derive_charging_seconds(
            ppid, now, current_charge, session_start, schedule_events, session_has_schedule
        )
        current_charge = dataclasses.replace(current_charge, duration=charging_seconds)
        if charging_seconds is not None:
            self._duration_snapshot_by_ppid[ppid] = _DurationSnapshot(
                current_charge.id, charging_seconds, current_charge.energy_total
            )
        # Also written back into _current_charge_by_ppid.
        self._current_charge_by_ppid[ppid] = current_charge
        return current_charge

    def _log_recent_overrides(
        self, ppid: str, charge_overrides_raw: list[Any], now: datetime.datetime
    ) -> None:
        """Debug-log this charger's charge-overrides entries requested in the last 24 hours,
        whenever they change."""
        if not _LOGGER.isEnabledFor(logging.DEBUG):
            return
        recent = [
            entry
            for entry in (_safe_dict(raw) for raw in charge_overrides_raw)
            if (requested_at := _parse_dt(entry.get("requestedAt"))) is not None
            and now - requested_at <= OVERRIDE_LOG_WINDOW
        ]
        if recent != self._logged_overrides_by_ppid.get(ppid):
            self._logged_overrides_by_ppid[ppid] = recent
            _LOGGER.debug("Charge overrides for %s (last %s): %s", ppid, OVERRIDE_LOG_WINDOW, recent)

    async def _async_fetch_live_per_charger_data(
        self,
        ppid: str,
        now: datetime.datetime,
        delegated_control_status: str | None,
        charging_state: str | None,
    ) -> list[PodHomeSmartScheduleWindow] | None:
        """Fetches preferences/charge-overrides/remote-lock/smart-schedule for this ppid -
        every poll, not staleness-cached, since each reflects something the user (or an
        active session) may have just changed. Caches each into its own self._x_by_ppid
        dict, updates the sticky Status timestamps, and warns on unrecognized enum values.
        Returns the parsed smart-schedule windows."""
        # Charge Priority (chargingStrategy/maxPrice) is fetched every poll alongside
        # connectivity - a setting the user may change live. Relevant in both charging
        # modes: Charge Priority stays viewable/changeable regardless of Smart/Basic mode.
        preferences_call = self._safe_call(
            f"preferences:{ppid}",
            f"Couldn't fetch smart charging preferences for {ppid} (non-fatal, will retry)",
            self.api.async_smart_charging_preferences(ppid),
        )
        # A boost ("Charge Now") is short-lived and something the user just did in the app -
        # fetched every poll alongside Charge Priority above, in both branches below like
        # preferences_call.
        charge_overrides_call = self._safe_call(
            f"charge_overrides:{ppid}",
            f"Couldn't fetch charge overrides for {ppid} (non-fatal, will retry)",
            self.api.async_get_charge_overrides(ppid),
        )
        remote_lock_call = (
            self._safe_call(
                f"remote_lock:{ppid}",
                f"Couldn't fetch Remote Lock status for {ppid} (non-fatal, will retry)",
                self.api.async_get_remote_lock_status(ppid),
            )
            if self._remote_lock_off_mode_by_ppid.get(ppid) is not None
            or self._stale(self._remote_lock_fetched_at, ppid, now)
            else _no_response()
        )
        if delegated_control_status == DELEGATED_CONTROL_ACTIVE:
            # smart-schedules/active describes the current Smart Charging session's plan -
            # meaningless in Basic Charging mode (404 NO_ACTIVE_CHARGING_SESSION), so only
            # worth calling in Smart Charging mode. Re-fetched every poll - it reflects the
            # live session's own plan.
            smart_schedule_raw, preferences_raw, charge_overrides_raw, remote_lock_raw = await asyncio.gather(
                self._fetch_smart_schedule(ppid),
                preferences_call,
                charge_overrides_call,
                remote_lock_call,
            )
        else:
            preferences_raw, charge_overrides_raw, remote_lock_raw = await asyncio.gather(
                preferences_call,
                charge_overrides_call,
                remote_lock_call,
            )
            smart_schedule_raw = {}
        smart_schedule_windows = self._parse_smart_schedule(smart_schedule_raw)
        if delegated_control_status == DELEGATED_CONTROL_ACTIVE:
            windows = [
                (w.type, w.from_timestamp or w.timestamp, w.to_timestamp)
                for w in smart_schedule_windows or []
            ]
            self._log_if_changed(
                f"smart_schedule:{ppid}", windows, "Smart schedule for %s: %s", ppid, windows
            )
        if isinstance(preferences_raw, dict) and preferences_raw:
            self._max_price_by_ppid[ppid] = preferences_raw.get("maxPrice")
        # Only overwrite on a genuine list response (a failed fetch falls back to {} via
        # _safe_call, not a list) - leaves the last known boost end time in place.
        if isinstance(charge_overrides_raw, list):
            self._log_recent_overrides(ppid, charge_overrides_raw, now)
            current_charge = self._current_charge_by_ppid.get(ppid)
            self._charge_override_by_ppid[ppid] = _parse_charge_overrides(
                charge_overrides_raw, now, current_charge.started_at if current_charge else None
            )
        # remote_lock_raw is {"offMode": bool | None} - a genuine `null` (this charger model
        # doesn't support Remote Lock) is still a successful fetch.
        if isinstance(remote_lock_raw, dict) and remote_lock_raw:
            self._remote_lock_off_mode_by_ppid[ppid] = remote_lock_raw.get("offMode")
            self._remote_lock_fetched_at[ppid] = now

        if charging_state and charging_state not in CHARGING_STATE_OPTIONS:
            self._warn_once(
                f"unknown_charging_state:{charging_state}",
                f"Unrecognized chargingState {charging_state!r} for {ppid} - this is a "
                "real API value we haven't seen before, worth reporting",
            )
        if delegated_control_status and delegated_control_status not in DELEGATED_CONTROL_OPTIONS:
            self._warn_once(
                f"unknown_delegated_control_status:{delegated_control_status}",
                f"Unrecognized delegatedControl.status {delegated_control_status!r} for "
                f"{ppid} - this is a real API value we haven't seen before, worth reporting",
            )

        # Refresh whichever of the three Status sticky signals is true THIS poll - see
        # PodHomeCharger's docstring on charging_started_at/cable_unplugged_at/
        # charge_finished_at.
        if charging_state == CHARGING_STATE_CHARGING:
            self._charging_started_at_by_ppid[ppid] = now
        if is_momentarily_unplugged(charging_state):
            self._cable_unplugged_at_by_ppid[ppid] = now
        if charging_state == CHARGING_STATE_SUSPENDED_EV:
            self._charge_finished_at_by_ppid[ppid] = now

        return smart_schedule_windows

    async def _async_build_charger(
        self,
        raw: dict[str, Any],
        tz: datetime.tzinfo,
        now: datetime.datetime,
        connectivity_by_ppid: dict[str, dict[str, Any]],
    ) -> PodHomeCharger | None:
        """Builds one charger's PodHomeCharger, fetching whichever of its per-ppid data is due
        this poll. Returns None (already logged) for a /chargers entry with no ppid."""
        ppid = raw.get("ppid")
        if not isinstance(ppid, str) or not ppid:
            _LOGGER.warning("Skipping a /chargers entry with no ppid: %r", raw)
            return None

        model_info = raw.get("modelInfo") or {}
        today_local = dt_util.now(tz).date()
        month_start_local = today_local.replace(day=1)

        # Known before any request this poll - drives whether smart-schedules/active is
        # worth calling at all (see _async_fetch_live_per_charger_data).
        delegated_control_status = (raw.get("delegatedControl") or {}).get("status")
        # Already fetched in the connectivity preflight above (this poll, not staleness
        # cached) - not re-fetched here.
        status = connectivity_by_ppid.get(ppid, {})
        charging_state = status.get("chargingState")

        smart_schedule_windows = await self._async_fetch_live_per_charger_data(
            ppid, now, delegated_control_status, charging_state
        )

        await self._async_fetch_stale_per_charger_data(ppid, now)

        month_energy, month_cost = self._month_to_date_totals(ppid, tz, month_start_local)

        # First time this ppid's been seen with no persisted running total yet - start
        # tracking from now (see PodHomeTotalEnergySensor's docstring, sensor.py). Set once.
        if ppid not in self._total_started_at_by_ppid:
            self._total_started_at_by_ppid[ppid] = now

        last_seen_at = _parse_dt(status.get("lastSeenAt"))
        latest_charge = self._latest_charge_by_ppid.get(ppid)

        self._record_check_in(ppid, charging_state, last_seen_at)
        self._record_energy(ppid, charging_state, last_seen_at)
        if last_seen_at is not None:
            if last_seen_at != self._last_seen_at_by_ppid.get(ppid):
                _LOGGER.debug("Check-in for %s at %s: %s", ppid, last_seen_at, charging_state)
            self._last_seen_at_by_ppid[ppid] = last_seen_at
        self._track_plug_in(ppid, charging_state, last_seen_at)
        current_charge = self._current_charge_duration(
            ppid, now, tz, delegated_control_status, smart_schedule_windows
        )
        self._log_duration_lost(ppid, current_charge)
        self._log_charge_shown(ppid, current_charge, latest_charge)
        override_state = self._charge_override_by_ppid.get(ppid)

        return PodHomeCharger(
            ppid=ppid,
            unit_id=raw.get("unitId"),
            timezone=tz,
            model_style=model_info.get("style"),
            model_colour=model_info.get("colour"),
            architecture=model_info.get("architecture"),
            connection_state=status.get("connectionState"),
            charging_state=charging_state,
            delegated_control_status=delegated_control_status,
            delegated_control_status_effective_from=self._status_effective_from_by_ppid.get(
                ppid
            ),
            charging_started_at=self._charging_started_at_by_ppid.get(ppid),
            cable_unplugged_at=self._cable_unplugged_at_by_ppid.get(ppid),
            charge_finished_at=self._charge_finished_at_by_ppid.get(ppid),
            connection_quality=status.get("connectionQuality"),
            last_seen_at=last_seen_at,
            latest_charge=latest_charge,
            current_charge=current_charge,
            month_energy_kwh=month_energy,
            month_cost_amount=month_cost,
            total_energy_kwh=self._total_energy_kwh_by_ppid.get(ppid),
            total_started_at=self._total_started_at_by_ppid.get(ppid),
            firmware=self._firmware_by_ppid.get(ppid),
            tariff_windows=self._tariff_windows_by_ppid.get(ppid),
            manual_schedule_windows=self._manual_schedules_by_ppid.get(ppid),
            smart_schedule_windows=smart_schedule_windows,
            vehicle=self._vehicle_by_ppid.get(ppid),
            max_price=self._max_price_by_ppid.get(ppid),
            boost_end_at=override_state.boost_end_at if override_state else None,
            boost_start_at=override_state.boost_start_at if override_state else None,
            smart_charging_supported=self._smart_charging_supported_by_ppid.get(ppid),
            remote_lock_off_mode=self._remote_lock_off_mode_by_ppid.get(ppid),
            always_on_active=override_state.always_on_active if override_state else None,
            override_requested_at=override_state.requested_at if override_state else None,
        )

    def _log_charge_shown(
        self, ppid: str, current: PodHomeCharge | None, latest: PodHomeCharge | None
    ) -> None:
        """Debug-log which session the Charge sensors show, whenever it or its duration
        changes."""
        shown = select_last_charge(current, latest)
        if shown is None:
            return
        source = "live" if shown is current else "finished"
        self._log_if_changed(
            f"charge_shown:{ppid}",
            (source, shown.id, shown.duration is None),
            "Charge sensors for %s show the %s session %s: duration=%s energy=%s",
            ppid, source, shown.id, shown.duration, shown.energy_total,
        )

    def _log_duration_lost(self, ppid: str, current: PodHomeCharge | None) -> None:
        """Debug-log a session whose charge duration was known last poll and isn't now."""
        previous_charger = self.data.get(ppid) if self.data else None
        previous = previous_charger.current_charge if previous_charger else None
        if (
            current is None
            or current.duration is not None
            or previous is None
            or previous.id != current.id
            or previous.duration is None
        ):
            return
        snapshot = self._duration_snapshot_by_ppid.get(ppid)
        _LOGGER.debug(
            "Charge duration for %s session %s became unknown (was %ss): ended_at=%s "
            "energy=%s snapshot=%s marked_unknown=%s",
            ppid,
            current.id,
            previous.duration,
            current.ended_at,
            current.energy_total,
            snapshot,
            self._duration_unknown_by_ppid.get(ppid) == current.id,
        )

    def _record_check_in(
        self, ppid: str, charging_state: str | None, last_seen_at: datetime.datetime | None
    ) -> None:
        """Record a check-in with a known chargingState, checking any gap since the previous
        one on a poll whose api3 charges fetch succeeded."""
        if charging_state in (None, CHARGING_STATE_UNKNOWN) or last_seen_at is None:
            return
        previous_seen_at = self._last_known_seen_at_by_ppid.get(ppid)
        previous_state = self._last_known_state_by_ppid.get(ppid)
        gap = self._pending_gap_by_ppid.pop(ppid, None)
        if (
            gap is None
            and previous_seen_at is not None
            and previous_state is not None
            and last_seen_at - previous_seen_at > MISSED_CHECK_IN_TOLERANCE
        ):
            gap = (previous_seen_at, previous_state)
        if gap is not None:
            if self._api3_charges_ok and self._api3_charges_fetched:
                self._check_check_in_gap(ppid, gap, charging_state, last_seen_at)
            else:
                self._pending_gap_by_ppid[ppid] = gap
        self._last_known_seen_at_by_ppid[ppid] = last_seen_at
        self._last_known_state_by_ppid[ppid] = charging_state
        if charging_state == CHARGING_STATE_CHARGING:
            self._last_charging_seen_at_by_ppid[ppid] = last_seen_at

    def _check_check_in_gap(
        self,
        ppid: str,
        before: tuple[datetime.datetime, str],
        charging_state: str,
        last_seen_at: datetime.datetime,
    ) -> None:
        """Handle a gap of missed check-ins that may hide charging time. Charging on both sides,
        it's recorded to count only the charging its energy proves. Otherwise the open session's
        duration is marked unknown if it was charging before the gap, or it isn't now and energy
        was delivered since the last saved duration."""
        current = self._current_charge_by_ppid.get(ppid)
        if current is None or current.ended_at is not None or not current.energy_total:
            return
        before_seen_at, before_state = before
        if before_state != CHARGING_STATE_CHARGING and (
            charging_state == CHARGING_STATE_CHARGING
            or not self._energy_delivered_since_snapshot(ppid, current)
        ):
            return
        if before_state == charging_state == CHARGING_STATE_CHARGING:
            gap = self._charging_gap(ppid, current, before_seen_at, last_seen_at)
            self._charging_gaps_by_ppid.setdefault(ppid, []).append(gap)
            _LOGGER.debug(
                "Check-in gap for %s: session %s charging from %s to %s, rate %s kWh/s, "
                "step %.1f kWh",
                ppid, current.id, gap.start, gap.end, gap.rate, gap.step,
            )
            return
        self._duration_unknown_by_ppid[ppid] = current.id
        _LOGGER.debug(
            "Check-in gap for %s: session %s duration marked unknown - %s at %s, %s at %s, "
            "energy %s against snapshot %s",
            ppid,
            current.id,
            before_state,
            before_seen_at,
            charging_state,
            last_seen_at,
            current.energy_total,
            self._duration_snapshot_by_ppid.get(ppid),
        )

    def _energy_delivered_since_snapshot(self, ppid: str, current: PodHomeCharge) -> bool:
        """Whether this session has delivered energy since its saved duration snapshot, or
        there's no snapshot of it to compare with. A rise no bigger than the session's latest
        energy step is a late update for charging already counted."""
        snapshot = self._duration_snapshot_by_ppid.get(ppid)
        if (
            snapshot is None
            or snapshot.session_id != current.id
            or snapshot.energy_total is None
            or current.energy_total is None
        ):
            return True
        trace = self._energy_trace_by_ppid.get(ppid)
        allowance = (
            _energy_step(trace.readings)
            if trace is not None and trace.session_id == current.id
            else 0.0
        )
        return current.energy_total > snapshot.energy_total + allowance + ENERGY_EPSILON

    def _record_energy(
        self, ppid: str, charging_state: str | None, last_seen_at: datetime.datetime | None
    ) -> None:
        """At a new Charging check-in, record the open session's energy and update the charging
        its gaps have proven. Skipped while a gap awaits checking, so the trace ends before it,
        and when this poll's api3 charges fetch failed."""
        current = self._current_charge_by_ppid.get(ppid)
        if (
            charging_state != CHARGING_STATE_CHARGING
            or last_seen_at is None
            or not self._api3_charges_ok
            or ppid in self._pending_gap_by_ppid
            or current is None
            or current.ended_at is not None
            or current.energy_total is None
        ):
            return
        trace = self._energy_trace_by_ppid.get(ppid)
        if trace is None or trace.session_id != current.id:
            trace = _EnergyTrace(current.id, [])
            self._charging_gaps_by_ppid.pop(ppid, None)
        if trace.readings and last_seen_at <= trace.readings[-1][0]:
            return
        readings = [
            reading
            for reading in trace.readings
            if reading[0] >= last_seen_at - ENERGY_TRACE_WINDOW
        ] + [(last_seen_at, current.energy_total)]
        self._energy_trace_by_ppid[ppid] = _EnergyTrace(current.id, readings)
        for gap in self._charging_gaps_by_ppid.get(ppid, []):
            if last_seen_at <= gap.end + MISSED_CHECK_IN_TOLERANCE:
                self._credit_gap(ppid, gap, last_seen_at, current.energy_total)

    def _charging_gap(
        self,
        ppid: str,
        current: PodHomeCharge,
        start: datetime.datetime,
        end: datetime.datetime,
    ) -> _ChargingGap:
        """A gap starting at the session's last energy reading if that's earlier. Without a
        measurable rate, it credits nothing."""
        trace = self._energy_trace_by_ppid.get(ppid)
        if trace is None or trace.session_id != current.id or not trace.readings:
            return _ChargingGap(current.id, start, end, 0.0, None, 0.0, 0.0)
        reading_at, energy = trace.readings[-1]
        return _ChargingGap(
            current.id,
            min(start, reading_at),
            end,
            energy,
            _energy_rate(trace.readings),
            _energy_step(trace.readings),
            0.0,
        )

    def _credit_gap(
        self,
        ppid: str,
        gap: _ChargingGap,
        seen_at: datetime.datetime,
        energy: float,
    ) -> None:
        """Raise the gap's credited time to what the energy since its start proves: the energy,
        less one step that may predate the gap and the charging since its end at the recent
        rate, delivered at that rate."""
        if gap.rate is None:
            return
        after_gap = (seen_at - gap.end).total_seconds()
        proven = (energy - gap.start_energy - gap.step) / gap.rate - after_gap
        gap_seconds = (gap.end - gap.start).total_seconds()
        gap.credited = max(gap.credited, min(max(proven, 0.0), gap_seconds))
        self._log_if_changed(
            f"gap_credit:{ppid}",
            (gap.start, gap.credited),
            "Check-in gap for %s from %s to %s: %ds of %ds proven charging",
            ppid, gap.start, gap.end, gap.credited, gap_seconds,
        )

    def _track_plug_in(
        self, ppid: str, charging_state: str | None, last_seen_at: datetime.datetime | None
    ) -> None:
        """Record chargingState and keep _plugged_in_at from a plug-in until charging starts or
        the cable is unplugged."""
        transitions = self._charging_state_transitions_by_ppid.get(ppid)
        previous_state = transitions[-1][1] if transitions else None
        if (
            self._record_charging_state_transition(ppid, charging_state, last_seen_at)
            and CHARGING_STATE_CABLE_CONNECTED.get(previous_state or "") is False
            and CHARGING_STATE_CABLE_CONNECTED.get(charging_state or "") is True
        ):
            self._plugged_in_at[ppid] = dt_util.utcnow()
        if charging_state is not None and (
            charging_state == CHARGING_STATE_CHARGING
            or CHARGING_STATE_CABLE_CONNECTED.get(charging_state) is not True
        ):
            self._plugged_in_at.pop(ppid, None)

    def _base_poll_interval(self, now: datetime.datetime) -> datetime.timedelta:
        """FAST_POLL_INTERVAL within AWAITING_CHARGE_WINDOW of a plug-in, or of a plugged-in
        charger's boost start, that hasn't started charging yet; otherwise SLOW_POLL_INTERVAL."""
        awaiting_charge = any(
            now - plugged_in_at <= AWAITING_CHARGE_WINDOW
            for plugged_in_at in self._plugged_in_at.values()
        ) or any(self._boost_awaiting_charge(ppid, now) for ppid in self._charge_override_by_ppid)
        return FAST_POLL_INTERVAL if awaiting_charge else SLOW_POLL_INTERVAL

    def _boost_awaiting_charge(self, ppid: str, now: datetime.datetime) -> bool:
        """Whether this charger's boost started within AWAITING_CHARGE_WINDOW plus
        CHECK_IN_GAP_TOLERANCE (the charger starts it at its first check-in after the start), with
        the cable plugged in and not yet charging."""
        override = self._charge_override_by_ppid.get(ppid)
        start = override.boost_start_at if override else None
        transitions = self._charging_state_transitions_by_ppid.get(ppid)
        state = transitions[-1][1] if transitions else None
        return (
            start is not None
            and start <= now <= start + AWAITING_CHARGE_WINDOW + CHECK_IN_GAP_TOLERANCE
            and state != CHARGING_STATE_CHARGING
            and CHARGING_STATE_CABLE_CONNECTED.get(state or "") is True
        )

    @staticmethod
    def _upcoming_boost_start_delays(
        chargers: dict[str, PodHomeCharger], now: datetime.datetime
    ) -> list[datetime.timedelta]:
        """Time until each charger's boost start that's still ahead."""
        return [
            charger.boost_start_at - now
            for charger in chargers.values()
            if charger.boost_start_at is not None and charger.boost_start_at > now
        ]

    def _async_adjust_poll_interval(self, chargers: dict[str, PodHomeCharger]) -> None:
        """Set the delay to the next poll: _base_poll_interval() counted from the latest charger
        check-in (plus CHECK_IN_BUFFER) when that's still ahead, else from now - or sooner, to
        poll at an upcoming boost start."""
        now = dt_util.utcnow()
        interval = self._base_poll_interval(now)
        upcoming = [
            charger.last_seen_at + interval + CHECK_IN_BUFFER - now
            for charger in chargers.values()
            if charger.last_seen_at is not None
        ]
        upcoming = [delay for delay in upcoming if delay > datetime.timedelta(0)]
        upcoming += self._upcoming_boost_start_delays(chargers, now)
        new_interval = (
            # HA can fire a poll up to a second early, leaving a sub-second delay.
            max(min(min(upcoming), interval + CHECK_IN_BUFFER), CHECK_IN_BUFFER)
            if upcoming
            else interval
        )
        _LOGGER.debug(
            "Next poll in %s (%s)",
            new_interval,
            "awaiting charge" if interval == FAST_POLL_INTERVAL else "idle",
        )
        self.update_interval = new_interval

    @staticmethod
    def _charge_entries_by_ppid(
        charges_raw: dict[str, Any],
    ) -> Iterator[tuple[str, dict[str, Any], dict[str, Any]]]:
        """Yield (ppid, entry, charger) for every /charges entry that resolves to a known
        charger. Call sites materialize this once (`list(...)`) and pass the result to both
        _latest_charge_per_ppid() and _accumulate_total_energy()."""
        entries = ((charges_raw or {}).get("data") or {}).get("charges") or []
        for entry in entries:
            charger = entry.get("charger") or {}
            ppid = charger.get("id")
            if not ppid:
                continue
            yield ppid, entry, charger

    @staticmethod
    def _latest_charge_per_ppid(
        charge_entries: list[tuple[str, dict[str, Any], dict[str, Any]]],
    ) -> dict[str, PodHomeCharge]:
        latest: dict[str, PodHomeCharge] = {}
        latest_started: dict[str, datetime.datetime] = {}

        for ppid, entry, charger in charge_entries:
            started_at = _parse_dt(entry.get("startedAt"))
            entry_id = entry.get("id")
            if started_at is None or entry_id is None:
                continue

            if ppid in latest_started and started_at <= latest_started[ppid]:
                continue

            cost = entry.get("cost") or {}
            latest_started[ppid] = started_at
            latest[ppid] = PodHomeCharge(
                id=str(entry_id),
                started_at=started_at,
                ended_at=_parse_dt(entry.get("endedAt")),
                duration=entry.get("duration"),
                energy_total=entry.get("energyTotal"),
                cost_amount=cost.get("amount"),
                cost_currency=cost.get("currency"),
                plugged_in_at=_parse_dt(charger.get("pluggedInAt")),
                unplugged_at=_parse_dt(charger.get("unpluggedAt")),
            )

        return latest

    def _accumulate_total_energy(
        self,
        charge_entries: list[tuple[str, dict[str, Any], dict[str, Any]]],
        now: datetime.datetime,
    ) -> None:
        """Incrementally add newly-finalized charges to the persisted running total, per ppid -
        reuses the already-parsed charge_entries _latest_charge_per_ppid() also consumes. Only
        entries with endedAt set (finalized) count, so a session's energy is added exactly once,
        the moment it finalizes.

        Compares against a snapshot of each ppid's watermark taken before this batch, so an
        older-but-still-new entry processed after a newer one in the same batch isn't wrongly
        skipped - the stored watermark only ever moves forward.

        seen_ids additionally guards two entries in the SAME batch sharing an endedAt, which
        the watermark snapshot alone wouldn't catch."""
        watermarks_before = dict(self._total_watermark_by_ppid)
        seen_ids: set[Any] = set()

        for ppid, entry, _charger in charge_entries:
            ended_at = _parse_dt(entry.get("endedAt"))
            if ended_at is None:
                continue  # still open - counted live via current_charge instead, not here

            # Counting starts at tracking start: sessions that ended before it aren't added.
            watermark = (
                watermarks_before.get(ppid) or self._total_started_at_by_ppid.get(ppid) or now
            )
            if ended_at <= watermark:
                continue  # already counted, or ended before tracking started

            charge_id = entry.get("id")
            if charge_id is not None:
                if charge_id in seen_ids:
                    continue  # duplicate entry within this same batch - already counted above
                seen_ids.add(charge_id)

            energy = entry.get("energyTotal")
            if energy is not None:
                self._total_energy_kwh_by_ppid[ppid] = (
                    self._total_energy_kwh_by_ppid.get(ppid, 0.0) + energy
                )

            current_watermark = self._total_watermark_by_ppid.get(ppid)
            if current_watermark is None or ended_at > current_watermark:
                self._total_watermark_by_ppid[ppid] = ended_at

    @staticmethod
    def _parse_firmware(firmware_raw: object) -> PodHomeFirmware | None:
        """GET /chargers/{ppid}/firmware returns a bare list, not data-wrapped."""
        entries = firmware_raw if isinstance(firmware_raw, list) else []
        if not entries:
            return None
        entry = _safe_dict(entries[0])
        if not entry:
            return None
        version_info = _safe_dict(entry.get("versionInfo"))
        update_status = _safe_dict(entry.get("updateStatus"))
        return PodHomeFirmware(
            manifest_id=version_info.get("manifestId"),
            update_available=update_status.get("isUpdateAvailable"),
            serial_number=entry.get("serialNumber"),
        )

    @staticmethod
    def _parse_smart_charging_supported(tariffs_raw: object) -> bool | None:
        """Same source as _parse_tariff_windows (data[0]), parsed separately since the two are
        conceptually distinct (a list of windows vs. a single capability flag)."""
        entries = _safe_dict(tariffs_raw).get("data") or []
        if not entries or not isinstance(entries, list):
            return None
        return _safe_dict(entries[0]).get("smartChargingSupported")

    @staticmethod
    def _parse_tariff_windows(tariffs_raw: object) -> list[PodHomeTariffWindow] | None:
        entries = _safe_dict(tariffs_raw).get("data") or []
        if not entries or not isinstance(entries, list):
            return None
        entry = _safe_dict(entries[0])
        windows_raw = entry.get("tariffInfo") or []
        if not isinstance(windows_raw, list):
            return None
        windows = []
        for raw_window in windows_raw:
            w = _safe_dict(raw_window)
            start, end = w.get("start"), w.get("end")
            if not w or start is None or end is None:
                continue  # a window needs both bounds to mean anything
            windows.append(
                PodHomeTariffWindow(
                    days=w.get("days") or [], start=start, end=end, price=w.get("price")
                )
            )
        return windows or None

    @staticmethod
    def _parse_manual_schedules(
        manual_schedules_raw: object,
    ) -> list[PodHomeManualScheduleWindow] | None:
        entries = _safe_dict(manual_schedules_raw).get("data") or []
        if not isinstance(entries, list):
            return None
        windows = [
            PodHomeManualScheduleWindow(
                uid=w.get("uid"),
                start_day=w.get("startDay"),
                start_time=w.get("startTime"),
                end_day=w.get("endDay"),
                end_time=w.get("endTime"),
                is_active=_safe_dict(w.get("status")).get("isActive"),
            )
            for w in (_safe_dict(raw_window) for raw_window in entries)
            if w
        ]
        return windows or None

    @staticmethod
    def _parse_smart_schedule(smart_schedule_raw: object) -> list[PodHomeSmartScheduleWindow] | None:
        entries = _safe_dict(smart_schedule_raw).get("schedule") or []
        if not isinstance(entries, list):
            return None
        windows = [
            PodHomeSmartScheduleWindow(
                type=w.get("type"),
                timestamp=_parse_dt(w.get("timestamp")),
                from_timestamp=_parse_dt(w.get("fromTimestamp")),
                to_timestamp=_parse_dt(w.get("toTimestamp")),
                tariff_rate=w.get("tariffRate"),
            )
            for w in (_safe_dict(raw_window) for raw_window in entries)
            if w
        ]
        return windows or None

    @staticmethod
    def _vehicle_per_ppid(vehicles_raw: object) -> dict[str, PodHomeVehicle]:
        """vehicles_raw is normally a list (one entry per charger with linked vehicles);
        _safe_call's generic dict fallback on error becomes {} here, handled by the isinstance
        check. Every element is coerced via _safe_dict too, since a malformed list element must
        not crash the whole poll.
        """
        result: dict[str, PodHomeVehicle] = {}
        if not isinstance(vehicles_raw, list):
            return result

        for raw_entry in vehicles_raw:
            entry = _safe_dict(raw_entry)
            ppid = entry.get("ppid")
            vehicle_links = entry.get("vehicles")
            if not ppid or not isinstance(vehicle_links, list) or not vehicle_links:
                continue
            vehicle_links = [_safe_dict(v) for v in vehicle_links]
            vehicle_links = [v for v in vehicle_links if v]
            if not vehicle_links:
                continue

            chosen = next((v for v in vehicle_links if v.get("isPrimary")), vehicle_links[0])
            vehicle_raw = _safe_dict(chosen.get("vehicle"))
            vehicle_id = vehicle_raw.get("id")
            if not vehicle_id:
                continue

            info = _safe_dict(vehicle_raw.get("vehicleInformation"))
            charge_state = _safe_dict(vehicle_raw.get("chargeState"))
            odometer = _safe_dict(vehicle_raw.get("odometer"))
            current_intent = _safe_dict(chosen.get("currentIntent"))
            charge_detail = _safe_dict(current_intent.get("chargeDetail"))
            intent_details_raw = _safe_dict(chosen.get("intents")).get("details")
            if isinstance(intent_details_raw, list) and intent_details_raw:
                intent_details = _safe_dict(intent_details_raw[0])
            else:
                intent_details = {}

            result[ppid] = PodHomeVehicle(
                id=vehicle_id,
                display_name=info.get("displayName"),
                brand=info.get("brand"),
                model=info.get("model"),
                battery_capacity_kwh=charge_state.get("batteryCapacity"),
                battery_level_percent=charge_state.get("batteryLevelPercent"),
                range_km=charge_state.get("range"),
                is_charging=charge_state.get("isCharging"),
                odometer_km=odometer.get("distanceKm"),
                ready_by=_parse_dt(current_intent.get("readyByTime")),
                is_plugged_in=charge_state.get("isPluggedIn"),
                is_plugged_in_to_this_charger=chosen.get("isPluggedInToThisCharger"),
                charge_limit_percent=charge_state.get("chargeLimitPercent"),
                charge_limit_source=charge_state.get("chargeLimitSource"),
                expected_charge_percent=charge_detail.get("expectedChargeByTargetPercent"),
                can_meet_target=current_intent.get("canMeetTarget"),
                cannot_meet_target_reason=current_intent.get("cannotMeetTargetReason"),
                power_delivery_state=charge_state.get("powerDeliveryState"),
                is_fully_charged=charge_state.get("isFullyCharged"),
                charge_rate=charge_state.get("chargeRate"),
                max_current=charge_state.get("maxCurrent"),
                charge_time_remaining=charge_state.get("chargeTimeRemaining"),
                intent_charge_by_time=intent_details.get("chargeByTime"),
                intent_charge_kwh=intent_details.get("chargeKWh"),
                synced_at=_parse_dt(charge_state.get("lastUpdated")),
            )

        return result
