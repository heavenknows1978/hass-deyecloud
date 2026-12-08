import logging
from datetime import timedelta, datetime, date
from dateutil.relativedelta import relativedelta
import hashlib
import asyncio

import aiohttp

from homeassistant.util import dt as dt_util
from homeassistant.components.sensor import SensorEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.config_entries import ConfigEntry
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    CoordinatorEntity,
    UpdateFailed,
)

from .const import (
    DOMAIN,
    CONF_USERNAME,
    CONF_PASSWORD,
    CONF_APP_ID,
    CONF_APP_SECRET,
    CONF_BASE_URL,
    CONF_START_MONTH,
    CONF_COMPANY_ID,
    CONF_CARD_LANGUAGE,
    CARD_LANGUAGES,
    CONF_SCAN_INTERVAL,
    CONF_STATION_DATA,
    CONF_STATION_SCAN_INTERVAL,
    DEFAULT_STATION_DATA,
    DEFAULT_STATION_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    MAX_SCAN_INTERVAL,
)
from .data import (
    _DAILY_ZERO_RECORD_KEYS,
    batched_device_serials,
    derive_today_from_month as _derive_today_from_month,
    empty_daily_record as _empty_daily_record,
    month_end_days_complete as _month_end_days_complete,
    optimizer_average_power as _optimizer_average_power,
    optimizer_production as _optimizer_production,
    should_reject_stale_today as _should_reject_stale_today,
    unique_keys as _unique_keys,
)

_LOGGER = logging.getLogger(__name__)

HISTORY_REFRESH_INTERVAL = timedelta(hours=6)
# The full monthly history is cached for hours, but the current month keeps
# changing. Refresh just that bucket more often so current-month sensors do
# not lag for up to six hours (issue #27).
CURRENT_MONTH_REFRESH_INTERVAL = timedelta(minutes=15)
# Entities are created once at setup, so the station device list only needs
# an occasional refresh instead of one extra API call per poll (issue #29).
DEVICE_LIST_REFRESH_INTERVAL = timedelta(hours=1)
STATION_LIST_REFRESH_INTERVAL = timedelta(hours=1)
# Concurrent station updates; each fires several requests and DeyeCloud limits
# the request rate (HTTP 429), so do not burst all stations at once (#40).
STATION_UPDATE_CONCURRENCY = 2
HISTORY_START_MONTH = "2024-01"
# Optimizers only expose a daily Production bucket (one /device/history call
# per optimizer), so poll them far less often than the live station data.
OPTIMIZER_REFRESH_INTERVAL = timedelta(minutes=15)
_OPTIMIZER_DEVICE_TYPES = {"OPTIMIZER"}

# /station/device returns every hardware type in the plant. Collectors
# (data loggers) expose no measure points; everything else is passed to
# /device/latest, which silently skips unsupported devices. This brings in
# micro inverters, batteries, meters and optimizers (issues #26, #28).
_EXCLUDED_DEVICE_TYPES = {"COLLECTOR"}

_DEVICE_TYPE_LABELS = {
    "INVERTER": "Inverter",
    "MICRO_INVERTER": "Micro Inverter",
    "BATTERY": "Battery",
    "METER": "Meter",
    "OPTIMIZER": "Optimizer",
    "RELAY_BOX": "Relay Box",
    "PV_MODULE": "PV Module",
}

_RELATIVE_DAY_OFFSETS = {
    "today": 0,
    "yesterday": 1,
    "day_before": 2,
}

_DAILY_LABELS = {
    "day_before": "Day Before Yesterday",
    "yesterday": "Yesterday",
    "today": "Today",
}

_STATION_LATEST_SENSORS = (
    ("generationPower", "Solar Generation Power", "W", "power"),
    ("consumptionPower", "Load Power", "W", "power"),
    ("gridPower", "Grid Export Power", "W", "power"),
    ("purchasePower", "Grid Import Power", "W", "power"),
    ("wirePower", "Grid Net Power", "W", "power"),
    ("chargePower", "Battery Charge Power", "W", "power"),
    ("dischargePower", "Battery Discharge Power", "W", "power"),
    ("batteryPower", "Battery Power", "W", "power"),
    ("batterySOC", "Battery State of Charge", "%", "battery"),
)


# DeyeCloud can lag right after local midnight and may still return the
# previous daily bucket for a short time. During this window, never expose a
# previous-day aggregate as the new day's "Today" value, because Home
# Assistant may record it into the new day's Energy Dashboard statistics.
_MIDNIGHT_STALE_GUARD = timedelta(hours=2)


def _parse_api_date(value) -> date | None:
    """Parse a DeyeCloud date-like value into a date if possible."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value

    # Some API regions return epoch timestamps (seconds or milliseconds).
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            ts = float(value)
            if ts > 1e12:  # milliseconds
                ts /= 1000.0
            if ts > 1e8:  # plausible epoch seconds (>1973)
                return datetime.fromtimestamp(ts, tz=dt_util.DEFAULT_TIME_ZONE).date()
        except (ValueError, OverflowError, OSError):
            return None
        return None

    text = str(value).strip()
    if not text:
        return None

    # Epoch given as a numeric string.
    if text.isdigit() and len(text) >= 10:
        return _parse_api_date(int(text))

    # Common API formats: YYYY-MM-DD, YYYY-MM-DD HH:MM:SS,
    # YYYY-MM-DDTHH:MM:SS..., YYYY/MM/DD.
    text = text.replace("/", "-")
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        pass

    try:
        return datetime.strptime(text[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def _record_date(item: dict) -> date | None:
    """Extract the calendar date a DeyeCloud data record belongs to.

    DeyeCloud is not consistent across regions/accounts: some responses carry
    a string date field, others only carry integer year/month/day fields the
    same way monthly records carry year/month. Support both, otherwise strict
    date matching silently never matches and daily sensors go Unknown
    (issue #15).
    """
    item_date = _parse_api_date(
        item.get("date")
        or item.get("time")
        or item.get("timestamp")
        or item.get("collectionTime")
    )
    if item_date is not None:
        return item_date

    year = item.get("year")
    month = item.get("month")
    day = item.get("day")
    try:
        if year and month and day:
            return date(int(year), int(month), int(day))
    except (TypeError, ValueError):
        return None
    return None


def _is_midnight_guard_window(now: datetime) -> bool:
    """Return True during the local post-midnight stale-data guard window."""
    start = datetime.combine(now.date(), datetime.min.time(), tzinfo=now.tzinfo)
    return now - start < _MIDNIGHT_STALE_GUARD


def _select_daily_record(
    daily_items: list[dict],
    day: str,
    *,
    allow_undated_fallback: bool,
) -> dict | None:
    """Select only the record that actually belongs to the requested day."""
    target = datetime.strptime(day, "%Y-%m-%d").date()
    has_date_field = False

    for item in daily_items:
        item_date = _record_date(item)
        if item_date is None:
            continue
        has_date_field = True
        if item_date == target:
            return item

    # Some DeyeCloud responses may contain exactly one requested-day record
    # without a date field. This fallback is intentionally disabled for Today
    # during the post-midnight guard window to avoid mapping yesterday into
    # the new day.
    if allow_undated_fallback and not has_date_field and len(daily_items) == 1:
        return daily_items[0]

    return None


def _resolve_daily_date_key(date_key: str) -> str:
    """Convert relative day key to YYYY-MM-DD using HA timezone."""
    if date_key in _RELATIVE_DAY_OFFSETS:
        d = dt_util.now().date() - timedelta(days=_RELATIVE_DAY_OFFSETS[date_key])
        return d.isoformat()
    return date_key


def _sha256(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest().lower()


def _build_login_payload(login: str) -> dict[str, str]:
    """Build DeyeCloud login payload using either email or username.

    DeyeCloud token API supports login by mobile, email, or username. This
    integration has a single username/login config field, so choose the payload
    key based on the entered value.
    """
    login = login.strip()
    if "@" in login:
        return {"email": login}
    return {"username": login}


def _as_list(value):
    """Return value if it is a list, otherwise return an empty list."""
    return value if isinstance(value, list) else []


def _as_float_or_original(value):
    """Return numeric values as float, otherwise return original value."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return value


def _normalize_unit(unit: str | None) -> str | None:
    """Normalize common API units for Home Assistant."""
    if unit in {"C", "℃", "°C"}:
        return "°C"
    return unit


def _validate_history_start_month(value: str | None) -> str:
    """Validate YYYY-MM start month."""
    if not value:
        return "2024-01"
    try:
        datetime.strptime(value, "%Y-%m")
    except ValueError:
        _LOGGER.warning("Invalid start month %s, falling back to 2024-01", value)
        return "2024-01"
    return value


async def _post_json(session: aiohttp.ClientSession, url: str, *, headers=None, payload=None, timeout=10):
    """POST JSON with one retry for temporary network/server errors."""
    last_exc = None
    for attempt in range(2):
        try:
            async with session.post(url, headers=headers, json=payload or {}, timeout=timeout) as resp:
                resp.raise_for_status()
                return await resp.json()
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            last_exc = exc
            if attempt == 1:
                break
            await asyncio.sleep(1)
    raise last_exc


async def _async_get_token(
    session: aiohttp.ClientSession,
    username,
    password,
    app_id,
    app_secret,
    base_url,
    company_id=None,
):
    url = f"{base_url}/account/token?appId={app_id}"
    _LOGGER.debug("Requesting token from API: %s", url)
    payload = {
        "appSecret": app_secret,
        **_build_login_payload(username),
        "password": _sha256(password),
    }

    if company_id:
        payload["companyId"] = str(company_id).strip()

    j = await _post_json(session, url, payload=payload, timeout=10)
    if not j.get("success"):
        _LOGGER.error("Token request failed: %s", j.get("msg"))
        raise Exception(f"Token request failed: {j.get('msg')}")

    _LOGGER.debug("Token request successful")
    return j["accessToken"]


async def _async_station_list(session, token, base_url):
    url = f"{base_url}/station/list"
    _LOGGER.debug("Fetching station list from API: %s", url)
    headers = {"Authorization": f"Bearer {token}"}
    page = 1
    size = 200
    stations = []

    while True:
        j = await _post_json(
            session,
            url,
            headers=headers,
            payload={"page": page, "size": size},
            timeout=10,
        )
        if not j.get("success", True):
            _LOGGER.error("Station list request failed: %s", j.get("msg"))
            raise Exception(f"Station list request failed: {j.get('msg')}")

        # DeyeCloud can return stationList: null for installer/business
        # accounts when companyId is missing or no stations are accessible.
        page_items = _as_list(j.get("stationList"))
        stations.extend(page_items)
        total = j.get("total")
        if (total is not None and len(stations) >= int(total)) or len(page_items) < size:
            break
        page += 1

    _LOGGER.info("Received %d stations from API", len(stations))
    return stations


async def _async_station_latest(session, token, station_id, base_url):
    """Fetch the documented real-time station power flow values."""
    url = f"{base_url}/station/latest"
    headers = {"Authorization": f"Bearer {token}"}
    j = await _post_json(
        session,
        url,
        headers=headers,
        payload={"stationId": int(station_id)},
        timeout=10,
    )
    if not j.get("success"):
        raise Exception(f"Station latest request failed: {j.get('msg')}")
    return j


async def _async_history(session, token, station_id, base_url):
    """Fetch monthly history from HISTORY_START_MONTH to current month."""
    url = f"{base_url}/station/history"
    headers = {"Authorization": f"Bearer {token}"}
    items: list[dict] = []

    start_dt = datetime.strptime(HISTORY_START_MONTH, "%Y-%m")
    start: date = start_dt.date().replace(day=1)
    end: date = dt_util.now().date().replace(day=1)

    _LOGGER.debug(
        "Fetching monthly history for station_id %s from %s to %s",
        station_id,
        start.strftime("%Y-%m"),
        end.strftime("%Y-%m"),
    )

    while start <= end:
        range_start: date = start
        range_end: date = min(range_start + relativedelta(months=11), end)

        payload = {
            "stationId": station_id,
            "granularity": 3,
            "startAt": range_start.strftime("%Y-%m"),
            "endAt": range_end.strftime("%Y-%m"),
        }

        j = await _post_json(session, url, headers=headers, payload=payload, timeout=10)
        if not j.get("success"):
            _LOGGER.error("Monthly history request failed for station_id %s: %s", station_id, j.get("msg"))
            raise Exception(f"History request failed: {j.get('msg')}")
        items.extend(_as_list(j.get("stationDataItems")))

        start = range_end + relativedelta(months=1)

    _LOGGER.debug("Received %d monthly records for station_id %s", len(items), station_id)
    return items


async def _async_month_record(session, token, station_id, base_url, month: date) -> dict | None:
    """Fetch the monthly bucket for a single month."""
    url = f"{base_url}/station/history"
    headers = {"Authorization": f"Bearer {token}"}
    payload = {
        "stationId": station_id,
        "granularity": 3,
        "startAt": month.strftime("%Y-%m"),
        "endAt": month.strftime("%Y-%m"),
    }
    j = await _post_json(session, url, headers=headers, payload=payload, timeout=10)
    if not j.get("success"):
        raise Exception(f"Month history request failed: {j.get('msg')}")
    for item in _as_list(j.get("stationDataItems")):
        if item.get("year") == month.year and item.get("month") == month.month:
            return item
    return None


def _merge_month_record(history: list[dict], record: dict) -> list[dict]:
    """Return history with the record for the same year/month replaced."""
    merged = [
        item
        for item in history
        if not (
            item.get("year") == record.get("year")
            and item.get("month") == record.get("month")
        )
    ]
    merged.append(record)
    return merged


async def _async_daily_history(session, token, station_id, base_url, start_date, end_date):
    url = f"{base_url}/station/history"
    headers = {"Authorization": f"Bearer {token}"}
    payload = {
        "stationId": station_id,
        "granularity": 2,
        "startAt": start_date,
        "endAt": end_date,
    }
    _LOGGER.debug("Fetching daily data for station_id %s from %s to %s", station_id, start_date, end_date)

    j = await _post_json(session, url, headers=headers, payload=payload, timeout=10)
    if not j.get("success"):
        _LOGGER.error("Daily history request failed for station_id %s: %s", station_id, j.get("msg"))
        raise Exception(f"Daily history request failed: {j.get('msg')}")

    items = _as_list(j.get("stationDataItems"))
    _LOGGER.debug("Received %d daily records for station_id %s", len(items), station_id)
    _LOGGER.debug("Daily records for station_id %s: %s", station_id, items)
    return items


async def _async_get_device_list(session, token, base_url, stations):
    url = f"{base_url}/station/device"
    _LOGGER.debug("Fetching device list from API: %s", url)
    headers = {"Authorization": f"Bearer {token}"}
    station_ids = [
        st.get("id") or st.get("stationId")
        for st in _as_list(stations)
        if st.get("id") or st.get("stationId")
    ]
    if not station_ids:
        _LOGGER.warning("No stationIds available for request")
        return []

    page = 1
    size = 100
    devices = []

    while True:
        payload = {
            "page": page,
            "size": size,
            "stationIds": station_ids,
        }
        _LOGGER.debug("Sending device payload: %s", payload)

        j = await _post_json(session, url, headers=headers, payload=payload, timeout=10)
        if not j.get("success"):
            _LOGGER.error("Device list request failed: %s", j.get("msg"))
            raise Exception(f"Device list request failed: {j.get('msg')}")

        page_items = _as_list(j.get("deviceListItems"))
        devices.extend(page_items)

        # Stop when API returns fewer than requested. If the API exposes total, honor it too.
        total = j.get("total") or j.get("totalCount")
        if total is not None and len(devices) >= int(total):
            break
        if len(page_items) < size:
            break

        page += 1

    return [
        item
        for item in devices
        if item.get("deviceSn")
        and item.get("deviceType") not in _EXCLUDED_DEVICE_TYPES
    ]


async def _async_get_device_status(session, token, base_url, device_list):
    if not device_list:
        return []

    url = f"{base_url}/device/latest"
    _LOGGER.debug("Fetching device status from API: %s with devices: %s", url, device_list)
    headers = {"Authorization": f"Bearer {token}"}
    devices = []
    # The official OpenAPI contract limits /device/latest to ten serials per
    # request. Sending a larger station in one request silently loses devices
    # on some regions/accounts.
    for batch in batched_device_serials(device_list):
        j = await _post_json(
            session,
            url,
            headers=headers,
            payload={"deviceList": batch},
            timeout=10,
        )
        if not j.get("success"):
            _LOGGER.error("Device status request failed: %s", j.get("msg"))
            raise Exception(f"Device status request failed: {j.get('msg')}")
        devices.extend(_as_list(j.get("deviceDataList")))

    _LOGGER.debug("Received latest data for %d devices", len(devices))
    return devices


async def _async_get_device_measure_points(
    session,
    token,
    base_url,
    device_sn,
):
    """Fetch the authoritative set of supported device measurement keys."""
    url = f"{base_url}/device/measurePoints"
    headers = {"Authorization": f"Bearer {token}"}
    j = await _post_json(
        session,
        url,
        headers=headers,
        payload={"deviceSn": device_sn},
        timeout=10,
    )
    if not j.get("success"):
        raise Exception(f"Device measure-points request failed: {j.get('msg')}")
    return _unique_keys(_as_list(j.get("measurePoints")))


def _scan_interval(entry: ConfigEntry) -> timedelta:
    """Return the configured polling interval, clamped to the allowed range."""
    try:
        minutes = int(entry.data.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL))
    except (TypeError, ValueError):
        minutes = DEFAULT_SCAN_INTERVAL
    return timedelta(minutes=min(MAX_SCAN_INTERVAL, max(MIN_SCAN_INTERVAL, minutes)))


class DeyeCloudCoordinator(DataUpdateCoordinator):
    """Coordinator for Deye Cloud data updates."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry):
        global HISTORY_START_MONTH
        HISTORY_START_MONTH = _validate_history_start_month(entry.data.get(CONF_START_MONTH, "2024-01"))
        _LOGGER.debug("HISTORY_START_MONTH set to: %s", HISTORY_START_MONTH)

        super().__init__(
            hass,
            _LOGGER,
            # Home Assistant 2026.8 no longer falls back to the ContextVar
            # config entry and fails platform setup without it (issue #19).
            config_entry=entry,
            name="Deye Cloud",
            update_interval=_scan_interval(entry),
        )
        self.entry = entry
        self.session = async_get_clientsession(hass)
        self.token = None
        self.token_expiry = None
        self._history_cache: dict[str, list[dict]] = {}
        self._history_last_update: dict[str, datetime] = {}
        self._current_month_last_update: dict[str, datetime] = {}
        self._device_list_cache: dict[str, list[dict]] = {}
        self._device_list_last_update: dict[str, datetime] = {}
        self._measure_points_cache: dict[str, list[str]] = {}
        self._optimizer_last_update: dict[str, datetime] = {}
        self._station_last_update: dict[str, datetime] = {}
        self._stations_cache: list[dict] = []
        self._stations_last_update: datetime | None = None
        self._station_semaphore = asyncio.Semaphore(STATION_UPDATE_CONCURRENCY)

    @property
    def base_url(self) -> str:
        """Return the configured DeyeCloud API base URL."""
        return self.entry.data[CONF_BASE_URL]

    async def async_ensure_token(self) -> str:
        """Return a valid access token, refreshing it when it expires."""
        now_utc = dt_util.utcnow()
        if not self.token or not self.token_expiry or self.token_expiry <= now_utc:
            self.token = await _async_get_token(
                self.session,
                self.entry.data[CONF_USERNAME],
                self.entry.data[CONF_PASSWORD],
                self.entry.data[CONF_APP_ID],
                self.entry.data[CONF_APP_SECRET],
                self.base_url,
                self.entry.data.get(CONF_COMPANY_ID),
            )
            # Keep conservative expiry. If API provides expiresIn, replace this with API value.
            self.token_expiry = dt_util.utcnow() + timedelta(minutes=25)
            _LOGGER.debug("Token refreshed, valid until %s", self.token_expiry)
        return self.token

    def invalidate_token(self) -> None:
        """Force a token refresh on the next request."""
        self.token = None

    async def _async_update_data(self) -> dict:
        """Fetch data from API."""
        base_url = self.base_url

        try:
            await self.async_ensure_token()
        except Exception as exc:
            raise UpdateFailed(f"Token refresh failed: {exc}") from exc

        try:
            stations = await self._async_stations(base_url)
            if not stations:
                raise UpdateFailed("No stations found")
        except Exception as exc:
            raise UpdateFailed(f"Error fetching stations: {exc}") from exc

        station_tasks = []
        for station in stations:
            raw_station_id = station.get("id") or station.get("stationId")
            if raw_station_id:
                station_id = str(raw_station_id)
                station_tasks.append(self._async_update_station_limited(self.session, station_id, base_url, station))

        station_data = {}
        results = await asyncio.gather(*station_tasks, return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                _LOGGER.error("Error updating station data: %s", result)
            elif result:
                station_id, data = result
                station_data[station_id] = data

        return station_data

    async def _async_stations(self, base_url) -> list[dict]:
        """Return the station list, refreshing it only occasionally (#40)."""
        now = dt_util.now()
        if (
            self._stations_cache
            and self._stations_last_update is not None
            and now - self._stations_last_update <= STATION_LIST_REFRESH_INTERVAL
        ):
            return self._stations_cache
        try:
            stations = await _async_station_list(self.session, self.token, base_url)
        except Exception:
            if self._stations_cache:
                _LOGGER.debug("Station list refresh failed, using cached list", exc_info=True)
                return self._stations_cache
            raise
        if stations:
            self._stations_cache = stations
            self._stations_last_update = now
        return stations

    async def _async_update_station_limited(self, session, station_id, base_url, station_info):
        """Run a station update under the concurrency limit."""
        async with self._station_semaphore:
            return await self._async_update_station_data(session, station_id, base_url, station_info)

    async def _get_monthly_history_cached(self, session, station_id, base_url):
        """Return monthly history, refreshing cache only periodically."""
        now = dt_util.now()
        last_full = self._history_last_update.get(station_id)

        if (
            station_id not in self._history_cache
            or last_full is None
            or now - last_full > HISTORY_REFRESH_INTERVAL
        ):
            self._history_cache[station_id] = await _async_history(session, self.token, station_id, base_url)
            self._history_last_update[station_id] = now
            self._current_month_last_update[station_id] = now
            return self._history_cache[station_id]

        last_current = self._current_month_last_update.get(station_id)
        if last_current is None or now - last_current > CURRENT_MONTH_REFRESH_INTERVAL:
            await self._async_refresh_current_month(session, station_id, base_url)

        return self._history_cache.get(station_id, [])

    async def _async_refresh_current_month(self, session, station_id, base_url) -> dict | None:
        """Refresh only the current-month bucket in the history cache."""
        now = dt_util.now()
        record = await _async_month_record(
            session,
            self.token,
            station_id,
            base_url,
            now.date().replace(day=1),
        )
        self._current_month_last_update[station_id] = now
        if record is not None:
            self._history_cache[station_id] = _merge_month_record(
                self._history_cache.get(station_id, []),
                record,
            )
        return record

    async def _async_month_end_today(
        self, session, station_id, base_url, today_date, cached_today, station_info=None
    ):
        """Build Today's record on the last day of the month (issue #25)."""
        month_record = await self._async_refresh_current_month(session, station_id, base_url)
        month_start = today_date.replace(day=1)
        previous_days = []
        if today_date > month_start:
            # With endAt = today DeyeCloud returns the 1st up to yesterday:
            # closed days are inclusive, the in-progress day never appears.
            items = await _async_daily_history(
                session,
                self.token,
                station_id,
                base_url,
                month_start.isoformat(),
                today_date.isoformat(),
            )
            previous_days = [
                item
                for item in items
                if (item_date := _record_date(item)) is None or item_date < today_date
            ]
        station_info = station_info or {}
        # A station created this month has no records before it existed (#30).
        first_day = _parse_api_date(
            station_info.get("createdDate") or station_info.get("startOperatingTime")
        )
        if not _month_end_days_complete(
            [_record_date(item) for item in previous_days],
            month_start,
            today_date,
            first_day,
        ):
            # A missing closed day would be counted into Today.
            _LOGGER.debug(
                "Cannot derive month-end Today for station %s: got %d of %d closed days",
                station_id,
                len(previous_days),
                (today_date - month_start).days,
            )
            return None
        return _derive_today_from_month(
            today_date.isoformat(),
            month_record,
            previous_days,
            cached_today,
        )

    async def _async_station_devices(self, session, station_id, base_url, station_info):
        """Return the station device list, refreshing it only occasionally."""
        now = dt_util.now()
        last_update = self._device_list_last_update.get(station_id)
        if (
            station_id not in self._device_list_cache
            or last_update is None
            or now - last_update > DEVICE_LIST_REFRESH_INTERVAL
        ):
            self._device_list_cache[station_id] = await _async_get_device_list(
                session, self.token, base_url, [station_info]
            )
            self._device_list_last_update[station_id] = now
        return self._device_list_cache[station_id]

    async def _async_update_station_data(self, session, station_id, base_url, station_info):
        """Fetch data for a single station."""
        previous_station_data = (self.data or {}).get(station_id, {})
        previous_daily = previous_station_data.get("daily", {})

        data = {
            "info": station_info,
            "latest": {},
            "history": [],
            # Preserve previous daily values when DeyeCloud temporarily returns
            # no daily record. This prevents Today sensors from jumping to
            # Unknown during API delays or edge cases around midnight/month end.
            "daily": dict(previous_daily),
            "devices": {},
            "optimizers": dict(previous_station_data.get("optimizers", {})),
        }

        if self._station_data_due(station_id):
            await self._async_update_station_aggregates(
                session, station_id, base_url, data, previous_station_data
            )
            self._station_last_update[station_id] = dt_util.now()
        else:
            # Between slow station refreshes keep serving the last values.
            data["latest"] = previous_station_data.get("latest", {})
            data["history"] = self._history_cache.get(
                station_id, previous_station_data.get("history", [])
            )

        # Device updates should still run even if history fails.
        try:
            device_items = await self._async_station_devices(
                session, station_id, base_url, station_info
            )
            device_types = {
                str(item["deviceSn"]): item.get("deviceType") for item in device_items
            }
            if device_types:
                device_status = await _async_get_device_status(
                    session, self.token, base_url, list(device_types)
                )
                for device in device_status:
                    sn = device.get("deviceSn")
                    if sn:
                        sn = str(sn)
                        if not device.get("deviceType"):
                            device["deviceType"] = device_types.get(sn)
                        if sn not in self._measure_points_cache:
                            try:
                                self._measure_points_cache[sn] = (
                                    await _async_get_device_measure_points(
                                        session,
                                        self.token,
                                        base_url,
                                        sn,
                                    )
                                )
                            except Exception as exc:
                                # Latest values remain usable on older firmware
                                # that does not support measure-point discovery.
                                _LOGGER.debug(
                                    "Could not discover measure points for device %s: %s",
                                    sn,
                                    exc,
                                )
                                self._measure_points_cache[sn] = []

                        data_items = [
                            item
                            for item in _as_list(device.get("dataList"))
                            if isinstance(item, dict)
                        ]
                        present_keys = {item.get("key") for item in data_items}
                        # Entity setup happens once. Register supported points
                        # even when /device/latest temporarily omits them, as
                        # reported for PV5/PV6 in issue #11.
                        data_items.extend(
                            {"key": key, "value": None, "unit": None}
                            for key in self._measure_points_cache[sn]
                            if key not in present_keys
                        )
                        device["dataList"] = data_items
                        data["devices"][sn] = device
        except Exception as exc:
            _LOGGER.error("Error updating devices for station %s: %s", station_id, exc)

        try:
            await self._async_update_optimizers(session, station_id, base_url, station_info, data)
        except Exception as exc:
            _LOGGER.error("Error updating optimizers for station %s: %s", station_id, exc)

        return (station_id, data)

    def _station_data_due(self, station_id) -> bool:
        """Return True when station aggregates should be fetched this poll."""
        if not self.entry.data.get(CONF_STATION_DATA, DEFAULT_STATION_DATA):
            return False
        last = self._station_last_update.get(station_id)
        if last is None:
            return True
        try:
            minutes = int(self.entry.data.get(CONF_STATION_SCAN_INTERVAL, DEFAULT_STATION_SCAN_INTERVAL))
        except (TypeError, ValueError):
            minutes = DEFAULT_STATION_SCAN_INTERVAL
        # Small tolerance: a poll lands a few seconds early/late of the interval.
        return dt_util.now() - last >= timedelta(minutes=minutes) - timedelta(seconds=10)

    async def _async_update_station_aggregates(
        self, session, station_id, base_url, data, previous_station_data
    ) -> None:
        """Fetch /station/latest plus monthly and daily history into data."""
        previous_daily = previous_station_data.get("daily", {})
        # /station/latest exposes the aggregate real-time flow values requested
        # in issue #16. They cannot be derived reliably by summing arbitrary
        # inverter phase keys, especially for parallel installations.
        try:
            data["latest"] = await _async_station_latest(
                session,
                self.token,
                station_id,
                base_url,
            )
        except Exception as exc:
            _LOGGER.error(
                "Error updating real-time values for station %s: %s",
                station_id,
                exc,
            )
            data["latest"] = previous_station_data.get("latest", {})

        # Monthly history should not break daily/device updates if it fails.
        try:
            data["history"] = await self._get_monthly_history_cached(session, station_id, base_url)
        except Exception as exc:
            _LOGGER.error("Error updating monthly history for station %s: %s", station_id, exc)
            data["history"] = self._history_cache.get(station_id, [])

        # If DeyeCloud has not published the new current-month bucket yet,
        # expose an explicit 0 record instead of Unknown/stale cache data.
        now_local = dt_util.now()
        if not any(
            record.get("year") == now_local.year and record.get("month") == now_local.month
            for record in data["history"]
        ):
            current_month_record = {"year": now_local.year, "month": now_local.month}
            for key in _DAILY_ZERO_RECORD_KEYS:
                current_month_record[key] = 0.0
            data["history"] = [*data["history"], current_month_record]

        # Fetch daily data.
        #
        # DeyeCloud behaves inconsistently here:
        # - Today often needs endAt = next day to expose the in-progress bucket.
        # - Some accounts/API regions do not return older daily buckets reliably
        #   when each day is requested as an isolated one-day range. In v2.0.1
        #   this made all "Day Before Yesterday" sensors Unknown on first
        #   refresh because there was no previous coordinator cache to preserve.
        #
        # Therefore fetch a small rolling window first, then use per-day requests
        # only as a fallback. Strict date matching is still kept so stale
        # yesterday data is never mapped into Today.
        try:
            today_date = dt_util.now().date()
            days = [
                today_date - timedelta(days=2),
                today_date - timedelta(days=1),
                today_date,
            ]
            # Any range whose endAt falls in a month that has not started yet
            # comes back empty, so on the last day of the month the usual
            # endAt = tomorrow requests return nothing at all (issue #25).
            is_month_end = (today_date + timedelta(days=1)).month != today_date.month

            range_daily_items = []
            try:
                range_daily_items = await _async_daily_history(
                    session,
                    self.token,
                    station_id,
                    base_url,
                    days[0].isoformat(),
                    (today_date if is_month_end else today_date + timedelta(days=1)).isoformat(),
                )
            except Exception as exc:
                _LOGGER.debug(
                    "Daily history rolling-window request failed for station %s: %s",
                    station_id,
                    exc,
                )

            # If the rolling window returned exactly one undated record per
            # requested day, map them positionally (the API documents day-by-day
            # interval records from startAt to endAt-excluded, in order). This
            # keeps Yesterday / Day Before working on accounts whose responses
            # carry no per-record date information at all (issue #15).
            range_positional: dict[str, dict] = {}
            if len(range_daily_items) == len(days) and all(
                _record_date(item) is None for item in range_daily_items
            ):
                range_positional = {
                    d.isoformat(): item
                    for d, item in zip(days, range_daily_items)
                }

            for d in days:
                day = d.isoformat()
                next_day = d + timedelta(days=1)
                next_day_str = next_day.isoformat()

                now = dt_util.now()
                in_midnight_guard = d == today_date and _is_midnight_guard_window(now)

                matched_item = _select_daily_record(
                    range_daily_items,
                    day,
                    allow_undated_fallback=False,
                )

                # Positional fallback from the rolling window. Never trust it
                # for Today during the post-midnight guard window, where the
                # cloud is known to serve stale previous-day buckets.
                if matched_item is None and not in_midnight_guard:
                    matched_item = range_positional.get(day)

                if matched_item is None and d == today_date and is_month_end:
                    # No daily request can return the in-progress last day of
                    # a month; derive it from the monthly bucket instead.
                    try:
                        matched_item = await self._async_month_end_today(
                            session,
                            station_id,
                            base_url,
                            today_date,
                            data["daily"].get(day),
                            data["info"],
                        )
                    except Exception as exc:
                        _LOGGER.debug(
                            "Month-end Today derivation failed for station %s: %s",
                            station_id,
                            exc,
                        )
                    if matched_item is None:
                        if day not in data["daily"]:
                            data["daily"][day] = _empty_daily_record(day)
                        continue
                    # The derivation refreshed the current-month bucket; keep
                    # the monthly sensors consistent with the new Today.
                    data["history"] = self._history_cache.get(station_id, data["history"])

                daily_items = []
                if matched_item is None:
                    # Fallback request: this is the format that returns Today
                    # data on normal days and also covers accounts where the
                    # rolling-window endpoint is sparse.
                    try:
                        daily_items = await _async_daily_history(
                            session, self.token, station_id, base_url, day, next_day_str
                        )
                    except Exception as exc:
                        _LOGGER.debug(
                            "Daily history primary request failed for station %s day %s: %s",
                            station_id,
                            day,
                            exc,
                        )

                    # Same-day fallback for month-end or API edge cases.
                    if not daily_items:
                        try:
                            daily_items = await _async_daily_history(
                                session, self.token, station_id, base_url, day, day
                            )
                        except Exception as exc:
                            _LOGGER.debug(
                                "Daily history fallback request failed for station %s day %s: %s",
                                station_id,
                                day,
                                exc,
                            )

                    if not daily_items:
                        if d == today_date and day not in data["daily"]:
                            # At midnight DeyeCloud may not have a valid record
                            # for the new day yet. Today should start from 0,
                            # not from yesterday's final value and not as
                            # Unknown. If a same-date cached record already
                            # exists, keep it: resetting Today to 0 during a
                            # transient midday API outage would make
                            # total_increasing statistics double-count the
                            # recovery jump.
                            data["daily"][day] = _empty_daily_record(day)
                        # Otherwise keep same-date cached value if available.
                        continue

                    matched_item = _select_daily_record(
                        daily_items,
                        day,
                        allow_undated_fallback=not in_midnight_guard,
                    )

                if (
                    matched_item is not None
                    and d == today_date
                    and not matched_item.get("_deyecloud_derived")
                ):
                    yesterday_key = (today_date - timedelta(days=1)).isoformat()
                    yesterday_record = data["daily"].get(yesterday_key)
                    cached_today = data["daily"].get(day)
                    if _should_reject_stale_today(
                        matched_item,
                        yesterday_record,
                        cached_today,
                        in_midnight_guard=in_midnight_guard,
                    ):
                        _LOGGER.debug(
                            "Ignoring stale DeyeCloud daily record for station %s day %s",
                            station_id,
                            day,
                        )
                        matched_item = _empty_daily_record(day)

                if matched_item is not None:
                    data["daily"][day] = matched_item
                elif d == today_date and day not in data["daily"]:
                    # API returned only older/foreign/undated records. Do not map
                    # them into Today, otherwise HA can record yesterday's total
                    # into the new Energy Dashboard day. Keep an existing
                    # same-date cached record instead of resetting to 0.
                    data["daily"][day] = _empty_daily_record(day)
                # Else keep same-date cached value if available.

            # Drop cached days no longer exposed by any sensor so the
            # per-station cache does not grow forever.
            keep_days = {d.isoformat() for d in days}
            data["daily"] = {
                key: value for key, value in data["daily"].items() if key in keep_days
            }
        except Exception as exc:
            _LOGGER.error("Error updating daily history for station %s: %s", station_id, exc)


    async def _async_update_optimizers(self, session, station_id, base_url, station_info, data):
        """Refresh per-panel optimizer production (issue #28).

        /device/latest returns nothing for optimizers, but /device/history
        with daily granularity reports each optimizer's Production.
        """
        items = [
            item
            for item in self._device_list_cache.get(station_id, [])
            if item.get("deviceType") in _OPTIMIZER_DEVICE_TYPES
        ]
        if not items:
            return

        now = dt_util.now()
        last = self._optimizer_last_update.get(station_id)
        if data["optimizers"] and last and now - last < OPTIMIZER_REFRESH_INTERVAL:
            return

        # Daily buckets follow the plant's local day, not Home Assistant's.
        # (async lookup: loading tz data directly is blocking I/O in the loop.)
        tz = None
        if station_info.get("regionTimezone"):
            tz = await dt_util.async_get_time_zone(station_info["regionTimezone"])
        tz = tz or dt_util.DEFAULT_TIME_ZONE
        today = dt_util.now(tz).date()
        start = today.replace(day=1)

        for item in items:
            sn = str(item["deviceSn"])
            j = await _post_json(
                session,
                f"{base_url}/device/history",
                headers={"Authorization": f"Bearer {self.token}"},
                payload={
                    "deviceSn": sn,
                    "granularity": 2,
                    "startAt": start.isoformat(),
                    "endAt": today.isoformat(),
                },
                timeout=10,
            )
            if not j.get("success"):
                _LOGGER.debug("Optimizer history for %s failed: %s", sn, j.get("msg"))
                continue
            previous = data["optimizers"].get(sn)
            record = _optimizer_production(j.get("dataList"), today.isoformat(), previous)
            # No live power in the OpenAPI: average it from Production growth.
            online = None if item.get("connectStatus") is None else item.get("connectStatus") == 1
            record.update(
                _optimizer_average_power(previous, record["date"], record["today"], now.timestamp(), online)
            )
            record.update(
                device_id=item.get("deviceId"),
                connect_status=item.get("connectStatus"),
                collection_time=item.get("collectionTime"),
            )
            data["optimizers"][sn] = record
        self._optimizer_last_update[station_id] = now


def _device_type_label(device_type: str | None) -> str:
    """Return a readable device label; untyped devices stay "Inverter"."""
    if not device_type:
        return "Inverter"
    return _DEVICE_TYPE_LABELS.get(
        device_type,
        device_type.replace("_", " ").title(),
    )


class DeyeCloudSensor(CoordinatorEntity, SensorEntity):
    """Representation of a Deye Cloud Sensor."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: DeyeCloudCoordinator,
        sensor_type: str,
        name: str,
        unique_id: str,
        unit: str | None = None,
        device_class: str | None = None,
        state_class: str | None = None,
        extra_attributes: dict | None = None,
        station_id: str | None = None,
        date_key: str | None = None,
        metric_key: str | None = None,
        device_sn: str | None = None,
        device_key: str | None = None,
        device_type: str | None = None,
    ) -> None:
        """Initialize the sensor."""
        super().__init__(coordinator)
        self._sensor_type = sensor_type
        self._attr_name = name
        self._attr_unique_id = unique_id
        self._attr_native_unit_of_measurement = _normalize_unit(unit)
        if device_class:
            self._attr_device_class = device_class
        if state_class:
            self._attr_state_class = state_class
        self._extra_attributes = extra_attributes or {}
        self._station_id = str(station_id) if station_id is not None else None
        self._date_key = date_key
        self._metric_key = metric_key
        self._device_sn = str(device_sn) if device_sn is not None else None
        self._device_key = device_key
        self._device_type = device_type

    @property
    def last_reset(self):
        """Return the start of the period a snapshot sensor represents.

        Yesterday / Day Before / Last Month / historical month sensors keep
        state_class "total" for backward compatibility with existing long-term
        statistics. Without last_reset, Home Assistant records the midnight (or
        month rollover) value change as a plain delta, which is negative
        whenever the new period total is lower than the old one — this is what
        produced negative Energy Dashboard values at midnight (issue #14).
        With last_reset set to the period start, each rollover begins a new
        metering cycle instead of producing a negative delta.
        """
        # last_reset is only valid for state_class "total". Today sensors are
        # total_increasing and must not define it.
        if getattr(self, "_attr_state_class", None) != "total":
            return None

        tz = dt_util.DEFAULT_TIME_ZONE

        if self._sensor_type == "daily" and self._date_key in _RELATIVE_DAY_OFFSETS:
            target_day = dt_util.now().date() - timedelta(
                days=_RELATIVE_DAY_OFFSETS[self._date_key]
            )
            return datetime.combine(target_day, datetime.min.time(), tzinfo=tz)

        if self._sensor_type == "monthly_metric" and self._date_key == "last":
            target = dt_util.now() - relativedelta(months=1)
            return datetime(target.year, target.month, 1, tzinfo=tz)

        if self._sensor_type == "monthly_raw" and self._date_key:
            try:
                year, month = map(int, self._date_key.split("_"))
                return datetime(year, month, 1, tzinfo=tz)
            except (ValueError, TypeError):
                return None

        return None

    @property
    def native_value(self):
        """Return the sensor value."""
        if not self.coordinator.data or not self._station_id:
            return None

        station_data = self.coordinator.data.get(self._station_id)
        if not station_data:
            return None

        try:
            if self._sensor_type == "monthly_raw":
                year, month = map(int, self._date_key.split("_"))
                for record in station_data.get("history", []):
                    if record.get("year") == year and record.get("month") == month:
                        return _as_float_or_original(record.get("generationValue"))

            elif self._sensor_type == "monthly_metric":
                if self._date_key == "current":
                    target = dt_util.now()
                else:
                    target = dt_util.now() - relativedelta(months=1)

                for record in station_data.get("history", []):
                    if record.get("year") == target.year and record.get("month") == target.month:
                        return _as_float_or_original(record.get(self._metric_key))

            elif self._sensor_type == "daily":
                date_str = _resolve_daily_date_key(self._date_key)
                daily_data = station_data.get("daily", {}).get(date_str)
                if daily_data is None:
                    # Right after local midnight the entity already resolves to
                    # the new date, but the coordinator may not have published
                    # a record for it yet. Today must start the new day at 0
                    # instead of going Unknown or holding yesterday's value.
                    if self._date_key == "today":
                        return 0.0
                    return None
                return _as_float_or_original(daily_data.get(self._metric_key))

            elif self._sensor_type == "station_latest":
                return _as_float_or_original(
                    station_data.get("latest", {}).get(self._metric_key)
                )

            elif self._sensor_type == "optimizer":
                record = station_data.get("optimizers", {}).get(self._device_sn)
                if not record:
                    return None
                return record.get(self._metric_key)

            elif self._sensor_type == "device":
                device_data = station_data.get("devices", {}).get(self._device_sn, {})
                for data_item in device_data.get("dataList") or []:
                    if data_item.get("key") == self._device_key:
                        return _as_float_or_original(data_item.get("value"))

        except (KeyError, ValueError, TypeError) as exc:
            _LOGGER.error("Error extracting value for %s: %s", self.unique_id, exc)

        return None

    @property
    def device_info(self):
        """Return device information."""
        if self._device_sn:
            label = _device_type_label(self._device_type)
            info = {
                "identifiers": {(DOMAIN, self._device_sn)},
                "name": f"Deye {label} {self._device_sn}",
                "manufacturer": "Deye",
                "model": label,
            }
            if self._sensor_type == "optimizer" and self._station_id:
                info["via_device"] = (DOMAIN, f"station_{self._station_id}")
            return info

        if self._station_id:
            return {
                "identifiers": {(DOMAIN, f"station_{self._station_id}")},
                "name": f"Deye Station {self._station_id}",
                "manufacturer": "Deye",
                "model": "Station",
            }

        return None

    @property
    def extra_state_attributes(self):
        """Return additional state attributes."""
        attrs = self._extra_attributes.copy()

        attrs["sensor_type"] = self._sensor_type
        card_language = self.coordinator.entry.data.get(CONF_CARD_LANGUAGE)
        if card_language in CARD_LANGUAGES and card_language != "auto":
            attrs["deyecloud_card_language"] = card_language

        if self._metric_key:
            attrs["metric_key"] = self._metric_key

        if self._station_id:
            attrs["station_id"] = self._station_id
            station_data = (self.coordinator.data or {}).get(self._station_id, {})
            station_info = station_data.get("info", {}) or {}

            station_name = (
                station_info.get("name")
                or station_info.get("stationName")
                or station_info.get("plantName")
            )
            if station_name:
                attrs["station_name"] = station_name

            station_status = (
                station_info.get("status")
                or station_info.get("stationStatus")
                or station_info.get("state")
            )
            if station_status is not None:
                attrs["station_status"] = station_status

            installed_capacity = (
                station_info.get("installedCapacity")
                or station_info.get("capacity")
            )
            if installed_capacity is not None:
                attrs["installed_capacity"] = installed_capacity

        if self._sensor_type == "station_latest" and self._station_id:
            station_data = (self.coordinator.data or {}).get(self._station_id, {})
            last_update = station_data.get("latest", {}).get("lastUpdateTime")
            if last_update is not None:
                attrs["last_update_time"] = last_update

        if self._date_key:
            if self._sensor_type == "monthly_raw":
                attrs["year"] = int(self._date_key.split("_")[0])
                attrs["month"] = int(self._date_key.split("_")[1])
            elif self._sensor_type == "monthly_metric":
                if self._date_key == "current":
                    target = dt_util.now()
                else:
                    target = dt_util.now() - relativedelta(months=1)
                attrs["year"] = target.year
                attrs["month"] = target.month
                attrs["metric_key"] = self._metric_key
            elif self._sensor_type == "daily":
                attrs["relative_day"] = self._date_key
                attrs["date"] = _resolve_daily_date_key(self._date_key)

        if self._device_sn:
            attrs["device_sn"] = self._device_sn
            if self._sensor_type == "device" and self._device_key:
                attrs["device_key"] = self._device_key

        if self._sensor_type == "device" and self._station_id:
            # The attributes passed at setup are a snapshot; refresh the ones
            # that change with every poll (issue #38).
            device_data = (
                (self.coordinator.data or {})
                .get(self._station_id, {})
                .get("devices", {})
                .get(self._device_sn)
            ) or {}
            for attr, key in (
                ("collection_time", "collectionTime"),
                ("device_state", "deviceState"),
            ):
                if device_data.get(key) is not None:
                    attrs[attr] = device_data[key]

        if self._sensor_type == "optimizer" and self._station_id:
            record = (
                (self.coordinator.data or {})
                .get(self._station_id, {})
                .get("optimizers", {})
                .get(self._device_sn)
            ) or {}
            for key in ("date", "device_id", "connect_status", "collection_time"):
                if record.get(key) is not None:
                    attrs[key] = record[key]
            if self._metric_key == "power" and record.get("power_since") is not None:
                # Start of the window the next average will cover.
                attrs["averaging_since"] = dt_util.as_local(
                    dt_util.utc_from_timestamp(record["power_since"])
                ).isoformat()

        return attrs


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
):
    """Set up Deye Cloud sensors from a config entry."""
    _LOGGER.info("Setting up DeyeCloud integration")

    coordinator = hass.data[DOMAIN][entry.entry_id]["coordinator"]

    entities = []
    unique_ids: set[str] = set()

    _MONTHLY_METRICS = [
        ("generationValue", "Solar Generation"),
        ("consumptionValue", "Monthly Consumption"),
        ("gridValue", "Monthly Grid Export"),
        ("purchaseValue", "Monthly Grid Import"),
        ("chargeValue", "Monthly Battery Charge"),
        ("dischargeValue", "Monthly Battery Discharge"),
    ]

    _DAILY_METRICS = [
        ("generationValue", "Solar Generation"),
        ("consumptionValue", "Daily Consumption"),
        ("gridValue", "Daily Grid Export"),
        ("purchaseValue", "Daily Grid Import"),
        ("chargeValue", "Daily Battery Charge"),
        ("dischargeValue", "Daily Battery Discharge"),
    ]

    for station_id, station_data in coordinator.data.items():
        station_id = str(station_id)

        # Station aggregates are skipped when station polling is off (#40).
        if coordinator.entry.data.get(CONF_STATION_DATA, DEFAULT_STATION_DATA):
            # Aggregate real-time values from the documented /station/latest
            # endpoint. These remain correct for stations with parallel inverters.
            for metric_key, metric_name, unit, device_class in _STATION_LATEST_SENSORS:
                entities.append(DeyeCloudSensor(
                    coordinator=coordinator,
                    sensor_type="station_latest",
                    name=f"{metric_name} {station_id}",
                    unique_id=f"{station_id}_latest_{metric_key}",
                    unit=unit,
                    device_class=device_class,
                    state_class="measurement",
                    station_id=station_id,
                    metric_key=metric_key,
                    extra_attributes={"metric": metric_name},
                ))

            # Historical monthly generation sensors. Note: this still only creates entities
            # for months available at setup time, preserving the original behavior.
            for record in station_data.get("history", []):
                y = record.get("year")
                m = record.get("month")
                if not y or not m:
                    continue

                month_name = datetime(year=y, month=m, day=1).strftime("%b %Y")
                name = f"Deye {station_id} {month_name}"
                uid = f"{station_id}_raw_{y}_{m:02d}"

                entities.append(DeyeCloudSensor(
                    coordinator=coordinator,
                    sensor_type="monthly_raw",
                    name=name,
                    unique_id=uid,
                    unit="kWh",
                    device_class="energy",
                    # Historical monthly period total. Kept as total because this
                    # entity represents a fixed period value, not a live meter.
                    state_class="total",
                    station_id=station_id,
                    date_key=f"{y}_{m}",
                    extra_attributes=record,
                ))

            # Current and last month metrics.
            for metric_key, metric_name in _MONTHLY_METRICS:
                name = f"{metric_name} {station_id}"
                uid = f"{station_id}_{metric_key}_current_month"
                entities.append(DeyeCloudSensor(
                    coordinator=coordinator,
                    sensor_type="monthly_metric",
                    name=name,
                    unique_id=uid,
                    unit="kWh",
                    device_class="energy",
                    # Current-month DeyeCloud values reset at month boundary and
                    # then increase again. total_increasing lets HA statistics
                    # treat that decrease as a new meter cycle instead of a
                    # negative energy delta.
                    state_class="total_increasing",
                    station_id=station_id,
                    date_key="current",
                    metric_key=metric_key,
                    extra_attributes={"metric": metric_name},
                ))

                name = f"{metric_name} Last Month {station_id}"
                uid = f"{station_id}_{metric_key}_last_month"
                entities.append(DeyeCloudSensor(
                    coordinator=coordinator,
                    sensor_type="monthly_metric",
                    name=name,
                    unique_id=uid,
                    unit="kWh",
                    device_class="energy",
                    # Keep state_class for backward compatibility. Home Assistant
                    # may already have long-term statistics for this legacy entity;
                    # removing state_class triggers repair warnings. Do not use this
                    # snapshot sensor as an Energy Dashboard source.
                    state_class="total",
                    station_id=station_id,
                    date_key="last",
                    metric_key=metric_key,
                    extra_attributes={"metric": metric_name},
                ))

            # Daily metrics use relative keys so they roll over automatically at day change.
            for rel_key, label in _DAILY_LABELS.items():
                for metric_key, metric_name in _DAILY_METRICS:
                    name = f"{metric_name} {label} {station_id}"
                    uid = f"{station_id}_{metric_key}_{rel_key}"

                    entities.append(DeyeCloudSensor(
                        coordinator=coordinator,
                        sensor_type="daily",
                        name=name,
                        unique_id=uid,
                        unit="kWh",
                        device_class="energy",
                        # Today is the live resettable meter and must be
                        # total_increasing. Keep a state_class on legacy historical
                        # snapshot entities as well, because Home Assistant may
                        # already have long-term statistics for these entity IDs;
                        # removing it creates repair warnings. Do not use Yesterday
                        # or Day Before sensors as Energy Dashboard sources.
                        state_class="total_increasing" if rel_key == "today" else "total",
                        station_id=station_id,
                        date_key=rel_key,
                        metric_key=metric_key,
                        extra_attributes={"relative_day": rel_key},
                    ))

        # Device status sensors.
        for device_sn, device_data in station_data.get("devices", {}).items():
            device_sn = str(device_sn)
            for data_item in device_data.get("dataList") or []:
                key = data_item.get("key")
                if not key:
                    continue

                name = f"{key} {device_sn}"
                uid = f"device_{device_sn}_{key}"
                if uid in unique_ids:
                    continue
                unique_ids.add(uid)

                unit = _normalize_unit(data_item.get("unit", ""))
                unit_device_class = None
                unit_state_class = None

                if unit == "kWh":
                    unit_device_class = "energy"
                    # Safer default unless a key is known to be a lifetime counter.
                    unit_state_class = "total"
                elif unit == "W":
                    unit_device_class = "power"
                    unit_state_class = "measurement"
                elif unit == "V":
                    unit_device_class = "voltage"
                    unit_state_class = "measurement"
                elif unit == "A":
                    unit_device_class = "current"
                    unit_state_class = "measurement"
                elif unit == "%":
                    unit_device_class = "battery"
                    unit_state_class = "measurement"
                elif unit == "°C":
                    unit_device_class = "temperature"
                    unit_state_class = "measurement"
                elif unit == "Hz":
                    unit_device_class = "frequency"
                    unit_state_class = "measurement"

                entities.append(DeyeCloudSensor(
                    coordinator=coordinator,
                    sensor_type="device",
                    name=name,
                    unique_id=uid,
                    unit=unit,
                    device_class=unit_device_class,
                    state_class=unit_state_class,
                    station_id=station_id,
                    device_sn=device_sn,
                    device_key=key,
                    device_type=device_data.get("deviceType"),
                    extra_attributes={
                        "device_type": device_data.get("deviceType"),
                        "device_state": device_data.get("deviceState"),
                        "collection_time": device_data.get("collectionTime"),
                    },
                ))

        # Per-panel optimizer production (issue #28).
        for device_sn in station_data.get("optimizers", {}):
            for metric_key, metric_name in (("today", "Production Today"), ("month", "Production This Month")):
                entities.append(DeyeCloudSensor(
                    coordinator=coordinator,
                    sensor_type="optimizer",
                    name=metric_name,
                    unique_id=f"optimizer_{device_sn}_production_{metric_key}",
                    unit="kWh",
                    device_class="energy",
                    # Resets at local midnight / month start, then increases.
                    state_class="total_increasing",
                    station_id=station_id,
                    metric_key=metric_key,
                    device_sn=str(device_sn),
                    device_type="OPTIMIZER",
                ))
            # Average power since Production last grew (the OpenAPI has no live
            # per-panel power): 0.01 kWh steps, so roughly +/-40 W over 15 min.
            entities.append(DeyeCloudSensor(
                coordinator=coordinator,
                sensor_type="optimizer",
                name="Average Power",
                unique_id=f"optimizer_{device_sn}_average_power",
                unit="W",
                device_class="power",
                state_class="measurement",
                station_id=station_id,
                metric_key="power",
                device_sn=str(device_sn),
                device_type="OPTIMIZER",
            ))

    async_add_entities(entities)
    _LOGGER.info("DeyeCloud integration setup completed with %d sensors", len(entities))
    return True
