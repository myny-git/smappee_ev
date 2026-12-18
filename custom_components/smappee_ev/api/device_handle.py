from __future__ import annotations

import asyncio
from collections.abc import Callable
import copy
import logging
import math
from typing import Any, cast

import aiohttp
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError

from ..const import DOMAIN
from ..helpers import anonymize_uuid
from .errors import SmappeeProtocolError

_LOGGER = logging.getLogger(__name__)

type SmartDeviceRequests = dict[str, asyncio.Task[list[dict[str, Any]] | None]]


# Smart-charging schedule write support (#287).
#
# Shapes verified against the Smappee app 1.86.0 decompile:
# - LoadManagementModel {active, optimizationStrategy,
#   minimumProductionPercentage, schedules[], schedulesForOptimizationStrategy[]}
# - LoadManagementScheduleModel {id, active, dayTypes[], hours, minutes,
#   operatingWindow {from {hours, minutes}, to {hours, minutes}}, upcoming,
#   optimisationTarget, minimumTargetSoC, minimumDrivingRange,
#   minimumAdditionalKwh, maximumAdditionalRange}
# - DayEnumModel: MONDAY..SUNDAY; SMPScheduleOptimisationTargetEnumModel:
#   NONE / RANGE / SOC / KWH.
# The app PUTs the complete model back, so writes here are read-modify-write
# on the raw payload: unknown keys and untouched schedules round-trip exactly.
SCHEDULE_DAY_TYPES = (
    "MONDAY",
    "TUESDAY",
    "WEDNESDAY",
    "THURSDAY",
    "FRIDAY",
    "SATURDAY",
    "SUNDAY",
)
SCHEDULE_DAY_GROUPS = {
    "WEEKDAY": SCHEDULE_DAY_TYPES[:5],
    "WEEKEND": SCHEDULE_DAY_TYPES[5:],
}
SCHEDULE_TARGET_TYPES = ("NONE", "RANGE", "SOC", "KWH")
_SCHEDULE_TARGET_FIELDS = {
    "SOC": "minimumTargetSoC",
    "RANGE": "minimumDrivingRange",
    "KWH": "minimumAdditionalKwh",
}


class SmappeeScheduleError(ValueError):
    """A schedule write cannot be applied safely; carries a translation key."""

    def __init__(self, translation_key: str, **placeholders: object) -> None:
        super().__init__(translation_key)
        self.translation_key = translation_key
        self.placeholders = placeholders


def normalize_schedule_days(days: object) -> list[str]:
    """Expand WEEKDAY/WEEKEND groups and validate day names, order preserved."""
    if isinstance(days, str) or not isinstance(days, (list, tuple)) or not days:
        raise SmappeeScheduleError("schedule_days_required")
    normalized: list[str] = []
    for day in days:
        name = str(day).strip().upper()
        expanded = SCHEDULE_DAY_GROUPS.get(name, (name,))
        for item in expanded:
            if item not in SCHEDULE_DAY_TYPES:
                raise SmappeeScheduleError("schedule_day_invalid", day=day)
            if item not in normalized:
                normalized.append(item)
    return normalized


def _validate_schedule_target(
    target_type: object, target_value: object
) -> tuple[str, int | float | None]:
    target = str(target_type or "NONE").strip().upper()
    if target not in SCHEDULE_TARGET_TYPES:
        raise SmappeeScheduleError("schedule_target_invalid", target_type=target_type)
    if target == "NONE":
        if target_value is not None:
            raise SmappeeScheduleError("schedule_target_value_not_allowed")
        return target, None
    if target_value is None or isinstance(target_value, bool):
        raise SmappeeScheduleError("schedule_target_value_required", target_type=target)
    try:
        value = float(target_value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        raise SmappeeScheduleError(
            "schedule_target_value_invalid", target_type=target, target_value=target_value
        ) from None
    if not math.isfinite(value) or value <= 0:
        raise SmappeeScheduleError(
            "schedule_target_value_invalid", target_type=target, target_value=target_value
        )
    if target == "SOC":
        if not value.is_integer() or value > 100:
            raise SmappeeScheduleError(
                "schedule_target_value_invalid", target_type=target, target_value=target_value
            )
        return target, int(value)
    return target, value


def _schedule_entries(payload: object) -> tuple[dict[str, Any], list[Any]]:
    if not isinstance(payload, dict):
        raise SmappeeScheduleError("load_management_unavailable")
    schedules = payload.get("schedules")
    if not isinstance(schedules, list):
        # Refuse to write blind: without the current list we cannot prove
        # other schedules would survive the PUT.
        raise SmappeeScheduleError("load_management_unavailable")
    return payload, schedules


def _select_schedule_index(schedules: list[Any], schedule_id: str | None) -> int | None:
    """Index of the targeted schedule, or None when a new one should be added."""
    dict_entries = [(i, item) for i, item in enumerate(schedules) if isinstance(item, dict)]
    if schedule_id:
        for index, item in dict_entries:
            if str(item.get("id")) == str(schedule_id):
                return index
        raise SmappeeScheduleError("schedule_not_found", schedule_id=schedule_id)
    if len(dict_entries) > 1:
        raise SmappeeScheduleError("ambiguous_schedule")
    if dict_entries:
        return dict_entries[0][0]
    return None


def apply_smart_charging_schedule(
    payload: object,
    *,
    departure_hours: int,
    departure_minutes: int,
    days: object,
    target_type: object = "NONE",
    target_value: object = None,
    schedule_id: str | None = None,
    active: bool = True,
) -> dict[str, Any]:
    """Return a copy of *payload* with one schedule set; input is untouched."""
    if (
        isinstance(departure_hours, bool)
        or not isinstance(departure_hours, int)
        or not 0 <= departure_hours <= 23
        or isinstance(departure_minutes, bool)
        or not isinstance(departure_minutes, int)
        or not 0 <= departure_minutes <= 59
    ):
        raise SmappeeScheduleError(
            "schedule_departure_invalid",
            departure_time=f"{departure_hours}:{departure_minutes}",
        )
    day_types = normalize_schedule_days(days)
    target, value = _validate_schedule_target(target_type, target_value)
    payload_dict, _schedules = _schedule_entries(payload)

    result: dict[str, Any] = copy.deepcopy(payload_dict)
    schedules: list[Any] = result["schedules"]
    index = _select_schedule_index(schedules, schedule_id)
    entry: dict[str, Any]
    if index is None:
        entry = {"id": None}
        schedules.append(entry)
    else:
        entry = schedules[index]
    entry.update(
        {
            "active": bool(active),
            "dayTypes": day_types,
            "hours": departure_hours,
            "minutes": departure_minutes,
            "optimisationTarget": target,
        }
    )
    # Clear the other target fields so a stale target cannot linger; fields
    # the caller did not target (operatingWindow, upcoming,
    # maximumAdditionalRange, unknown keys) keep their current values.
    for name, field in _SCHEDULE_TARGET_FIELDS.items():
        entry[field] = value if name == target else None
    # Setting a schedule only makes sense with load management on.
    result["active"] = True
    return result


def disable_smart_charging_schedule(
    payload: object, *, schedule_id: str | None = None
) -> dict[str, Any]:
    """Return a copy of *payload* with the targeted schedule disabled."""
    payload_dict, schedules = _schedule_entries(payload)
    if not any(isinstance(item, dict) for item in schedules):
        raise SmappeeScheduleError("schedule_not_found", schedule_id=schedule_id or "")
    result: dict[str, Any] = copy.deepcopy(payload_dict)
    result_schedules: list[Any] = result["schedules"]
    index = _select_schedule_index(result_schedules, schedule_id)
    if index is None:  # pragma: no cover - guarded by the check above
        raise SmappeeScheduleError("schedule_not_found", schedule_id=schedule_id or "")
    entry: dict[str, Any] = result_schedules[index]
    entry["active"] = False
    return result


class SmappeeDeviceHandle:
    """Per-device command handle. No polling/state; the coordinator owns state."""

    def __init__(
        self,
        serial: str,
        smart_device_uuid: str,
        smart_device_id: str,
        service_location_id: int,
        *,
        connector_number: int | None = None,
        is_station: bool = False,
        charging_station_serial: str | None = None,
        site_location_id: int | None = None,
        charging_station_model: str | None = None,
    ):
        self.serial = serial
        self.charging_station_serial = charging_station_serial
        self.charging_station_model = charging_station_model
        self.smart_device_uuid = smart_device_uuid
        self.smart_device_id = smart_device_id
        self.service_location_id = service_location_id
        self.site_location_id = (
            site_location_id if site_location_id is not None else service_location_id
        )
        self.connector_number = connector_number

        self.is_station = is_station
        self.dashboard_client: Any | None = None
        self.dashboard_device_id: str | None = None
        # Stateless: no per-connector mutable charging attributes kept here.
        # All dynamic values live in Coordinator/ConnectorState.
        self._callbacks: set[Callable[..., Any]] = set()  # kept for future hook use

        _LOGGER.debug(
            "SmappeeDeviceHandle initialized "
            "(serial=%s, charging_station_serial=%s, connector=%s, station=%s)",
            anonymize_uuid(self.serial),
            anonymize_uuid(self.charging_station_serial),
            self.connector_number,
            self.is_station,
        )

    @property
    def serial_id(self) -> str:
        return self.serial

    def _dashboard_configured(self) -> bool:
        dashboard = self.dashboard_client
        if dashboard is None:
            return False
        if not hasattr(dashboard, "refresh_token"):
            return True
        return bool(getattr(dashboard, "_token", None) or getattr(dashboard, "refresh_token", None))

    async def _try_dashboard_action(
        self, method_name: str, *args: Any, **kwargs: Any
    ) -> bool | None:
        """Try a Dashboard v10 action when metadata is available."""
        self._check_write_allowed()
        dashboard = self.dashboard_client
        device_id = self.dashboard_device_id
        if not self._dashboard_configured():
            return None
        if not device_id:
            raise RuntimeError("Dashboard device id not available")
        method = getattr(dashboard, method_name, None)
        if method is None:
            raise RuntimeError(f"Dashboard action {method_name} is not available")
        try:
            success = bool(await method(self.service_location_id, device_id, *args, **kwargs))
        except asyncio.CancelledError:
            raise
        except ConfigEntryAuthFailed:
            raise
        except (aiohttp.ClientError, RuntimeError, TimeoutError, TypeError, ValueError) as err:
            raise RuntimeError(
                f"Dashboard action {method_name} failed for device {device_id}"
            ) from err
        if not success:
            raise RuntimeError(f"Dashboard action {method_name} returned no success")
        return True

    async def _require_dashboard_action(self, method_name: str, *args: Any, **kwargs: Any) -> bool:
        """Run a Dashboard action and fail clearly when Dashboard metadata is missing."""
        if await self._try_dashboard_action(method_name, *args, **kwargs):
            return True
        raise RuntimeError("Dashboard API is not configured for this device")

    async def _dashboard_charger_availability(self, available: bool) -> bool | None:
        self._check_write_allowed()
        if not self._dashboard_configured():
            return None
        dashboard = self.dashboard_client
        station_serial = self.charging_station_serial or self.serial
        method = getattr(dashboard, "async_set_charger_availability", None)
        if method is None:
            raise RuntimeError("Dashboard charger availability action is not available")
        try:
            success = bool(await method(station_serial, available))
        except asyncio.CancelledError:
            raise
        except ConfigEntryAuthFailed:
            raise
        except (aiohttp.ClientError, RuntimeError, TimeoutError, TypeError, ValueError) as err:
            raise RuntimeError(
                f"Dashboard charger availability failed for station {station_serial}"
            ) from err
        if not success:
            raise RuntimeError("Dashboard charger availability returned no success")
        return True

    async def _dashboard_cable_lock(self, locked: bool) -> bool | None:
        self._check_write_allowed()
        if not self._dashboard_configured():
            return None
        dashboard = self.dashboard_client
        station_serial = self.charging_station_serial or self.serial
        method = getattr(dashboard, "async_set_cable_lock", None)
        if method is None:
            raise RuntimeError("Dashboard cable lock action is not available")
        try:
            success = bool(await method(station_serial, locked))
        except asyncio.CancelledError:
            raise
        except ConfigEntryAuthFailed:
            raise
        except (aiohttp.ClientError, RuntimeError, TimeoutError, TypeError, ValueError) as err:
            raise RuntimeError(f"Dashboard cable lock failed for station {station_serial}") from err
        if not success:
            raise RuntimeError("Dashboard cable lock returned no success")
        return True

    async def _dashboard_charging_station_restart(self) -> bool | None:
        self._check_write_allowed()
        if not self._dashboard_configured():
            return None
        dashboard = self.dashboard_client
        station_serial = self.charging_station_serial or self.serial
        method = getattr(dashboard, "async_restart_charging_station", None)
        if method is None:
            raise RuntimeError("Dashboard charging station restart action is not available")
        try:
            success = bool(await method(station_serial))
        except asyncio.CancelledError:
            raise
        except ConfigEntryAuthFailed:
            raise
        except (aiohttp.ClientError, RuntimeError, TimeoutError, TypeError, ValueError) as err:
            raise RuntimeError(
                f"Dashboard charging station restart failed for station {station_serial}"
            ) from err
        if not success:
            raise RuntimeError("Dashboard charging station restart returned no success")
        return True

    async def async_get_smartdevices(
        self, *, requests: SmartDeviceRequests | None = None
    ) -> list[dict[str, Any]] | None:
        """Fetch all smartdevices, sharing one request per location within a refresh."""
        if requests is not None:
            key = str(self.service_location_id)
            if key not in requests:
                requests[key] = asyncio.create_task(self.async_get_smartdevices())
            return await requests[key]

        if not self._dashboard_configured():
            return None
        dashboard = self.dashboard_client
        if dashboard is None:
            return None
        try:
            data = await dashboard.async_get_smart_devices(self.service_location_id)
        except asyncio.CancelledError:
            raise
        except ConfigEntryAuthFailed:
            raise
        except (aiohttp.ClientError, RuntimeError, TimeoutError, TypeError, ValueError) as err:
            _LOGGER.warning("Dashboard smart devices fetch failed: %s", err)
            return None
        return data if isinstance(data, list) else None

    async def async_get_smartdevice(
        self, smart_device_id: str, *, requests: SmartDeviceRequests | None = None
    ) -> dict[str, Any] | None:
        """Fetch a single smartdevice by its numeric/string ID."""
        devices = await self.async_get_smartdevices(requests=requests)
        wanted = str(smart_device_id)
        for device in devices or []:
            candidates = {
                str(value)
                for value in (
                    device.get("id"),
                    device.get("uuid"),
                    device.get("smartDeviceId"),
                    device.get("smartDeviceUuid"),
                )
                if value is not None
            }
            if wanted in candidates:
                return device
        return None

    # ------------------------------------------------------------------
    # COMMANDS (write actions)
    # ------------------------------------------------------------------
    async def set_charging_mode(
        self,
        mode: str,
    ) -> bool:
        """Set charging mode via Dashboard v10.

        This matches the Smappee app mode buttons exactly:
        - Standard button -> setchargingmode = {"mode":"STANDARD"}; also matches resume when paused
        - Smart button    -> setchargingmode = {"mode":"SMART"}
        - Solar button    -> setchargingmode = {"mode":"SOLAR"}

        No current/percentage limit is used here; use set_percentage_limit for speed control.
        """
        mode_up = (mode or "").upper()
        if mode_up not in ("STANDARD", "SMART", "SOLAR"):
            _LOGGER.warning(
                "Unsupported charging mode: %s. Use STANDARD, SMART or SOLAR.",
                mode,
            )
            return False

        await self._require_dashboard_action("async_set_charging_mode", mode_up)
        _LOGGER.debug("Charging mode set successfully (%s via Dashboard v10)", mode_up)
        return True

    async def start_charging(self, percentage: int | None = None) -> None:
        """Start charging via Dashboard v10.

        This matches the Smappee app Start button:
        startcharging = {"percentageLimit": <limit>}.

        ``percentageLimit`` is the same device field the current slider writes,
        so callers pass the connector's active setpoint to keep it. Without a
        known setpoint we fall back to 100%.
        """
        pct = 100 if percentage is None else max(0, min(100, int(percentage)))
        await self._require_dashboard_action("async_start_charging", pct)
        _LOGGER.debug("Started charging successfully at %d%% via Dashboard v10", pct)

    async def pause_charging(self) -> None:
        """Pause charging via Dashboard v10.

        This matches the Smappee app Pause button:  pausecharging = {}
        """
        await self._require_dashboard_action("async_pause_charging")
        _LOGGER.debug("Paused charging successfully via Dashboard v10")

    async def stop_charging(self) -> None:
        await self._require_dashboard_action("async_stop_charging")
        _LOGGER.debug("Stopped charging successfully via Dashboard v10")

    async def set_brightness(self, brightness: int) -> None:
        await self._require_dashboard_action("async_set_led_brightness", int(brightness))
        _LOGGER.info("LED brightness set successfully to %d%% via Dashboard v10", brightness)

    async def set_min_surpluspct(self, min_surpluspct: int) -> None:
        await self._require_dashboard_action("async_set_min_surpluspct", int(min_surpluspct))
        _LOGGER.info("min.surpluspct set successfully to %d%% via Dashboard v10", min_surpluspct)

    async def set_connector_max_current(self, max_current_a: int) -> None:
        await self._require_dashboard_action("async_set_connector_max_current", int(max_current_a))
        _LOGGER.info(
            "connector max current set successfully to %d A via Dashboard v10", max_current_a
        )

    async def set_percentage_limit(
        self, percentage: int, *, min_current: int = 6, max_current: int = 32
    ) -> tuple[float, int]:
        """Set percentage limit; returns (current_amps_float, percentage)."""
        pct_int = max(0, min(100, int(round(percentage))))
        await self._require_dashboard_action("async_set_percentage_limit", pct_int)
        _LOGGER.debug("Set percentage limit successfully to %d%% via Dashboard v10", pct_int)

        if max_current <= min_current:
            cur_float = float(min_current)
        else:
            rng = max_current - min_current
            cur_float = round(min_current + (float(pct_int) / 100.0) * rng, 1)
            cur_float = max(float(min_current), min(float(max_current), cur_float))
        return cur_float, pct_int

    async def set_current(
        self, current: float, *, min_current: int = 6, max_current: int = 32
    ) -> tuple[float, int]:
        """Set charging current in Ampere (1 decimal precision).

        Converts the requested current to the nearest integer percentage of the
        configured min-max range and delegates to set_percentage_limit.
        Returns (current_amps_float, percentage) so the caller can update
        ConnectorState immediately without waiting for the next poll.
        """
        if max_current <= min_current:
            pct = 100
        else:
            val = max(float(min_current), min(round(float(current), 1), float(max_current)))
            rng = max_current - min_current
            pct = int(round((val - min_current) / float(rng) * 100))
            pct = max(0, min(100, pct))
        _LOGGER.debug(
            "set_current: %.1f A -> %d%% (range %s-%s A)",
            current,
            pct,
            min_current,
            max_current,
        )
        return await self.set_percentage_limit(
            pct, min_current=min_current, max_current=max_current
        )

    async def set_available(self) -> None:
        if await self._dashboard_charger_availability(True):
            _LOGGER.debug("Set charger available successfully via Dashboard v11")
            return
        raise RuntimeError("Dashboard API is not configured for charger availability")

    async def set_unavailable(self) -> None:
        if await self._dashboard_charger_availability(False):
            _LOGGER.debug("Set charger unavailable successfully via Dashboard v11")
            return
        raise RuntimeError("Dashboard API is not configured for charger availability")

    async def set_cable_locked(self) -> None:
        if await self._dashboard_cable_lock(True):
            _LOGGER.debug("Locked charging cable successfully via Dashboard v11")
            return
        raise RuntimeError("Dashboard API is not configured for cable lock")

    async def set_cable_unlocked(self) -> None:
        if await self._dashboard_cable_lock(False):
            _LOGGER.debug("Unlocked charging cable successfully via Dashboard v11")
            return
        raise RuntimeError("Dashboard API is not configured for cable lock")

    async def restart_charging_station(self) -> None:
        if await self._dashboard_charging_station_restart():
            _LOGGER.debug("Restarted charging station successfully via Dashboard v11")
            return
        raise RuntimeError("Dashboard API is not configured for charging station restart")

    async def get_offline_charging_config(self) -> tuple[bool, int]:
        """Read the station's offline charging settings from the Dashboard.

        The offline charging write always sends both fields, so a caller that
        changes one of them needs the current value of the other. It only
        serves such a write, so it is refused wherever that write would be.
        """
        self._check_write_allowed()
        dashboard = self.dashboard_client
        if not self._dashboard_configured() or dashboard is None:
            raise RuntimeError("Dashboard API is not configured for offline charging")
        station_serial = self.charging_station_serial or self.serial
        details = await dashboard.async_get_charging_station_details(station_serial)
        offline = details.get("offlineCharging") if isinstance(details, dict) else None
        enabled = offline.get("enabled") if isinstance(offline, dict) else None
        failsafe = offline.get("failSafe") if isinstance(offline, dict) else None
        if (
            not isinstance(enabled, bool)
            or isinstance(failsafe, bool)
            or not isinstance(failsafe, int | float)
        ):
            raise SmappeeProtocolError("Dashboard did not report the offline charging settings")
        return enabled, int(failsafe)

    async def set_offline_charging_config(self, enabled: bool, failsafe_amps: int) -> None:
        self._check_write_allowed()
        dashboard = self.dashboard_client
        if not self._dashboard_configured() or dashboard is None:
            raise RuntimeError("Dashboard API is not configured for offline charging")
        station_serial = self.charging_station_serial or self.serial
        method = getattr(dashboard, "async_set_offline_charging", None)
        if method is None:
            raise RuntimeError("Dashboard offline charging action is not available")
        try:
            success = bool(await method(station_serial, bool(enabled), int(failsafe_amps)))
        except asyncio.CancelledError:
            raise
        except ConfigEntryAuthFailed:
            raise
        except (aiohttp.ClientError, RuntimeError, TimeoutError, TypeError, ValueError) as err:
            raise RuntimeError(
                f"Dashboard offline charging failed for station {station_serial}"
            ) from err
        if not success:
            raise RuntimeError("Dashboard offline charging returned no success")
        _LOGGER.debug(
            "Set offline charging successfully via Dashboard v11 (enabled=%s, failSafe=%s A)",
            enabled,
            failsafe_amps,
        )

    async def async_get_recent_sessions(self) -> list[dict[str, Any]]:
        """Fetch recent charging sessions for this charging station."""
        station_serial = self.charging_station_serial or self.serial
        if not self._dashboard_configured():
            return []
        dashboard = self.dashboard_client
        if dashboard is None:
            return []
        try:
            return cast(
                list[dict[str, Any]],
                await dashboard.async_get_recent_sessions(station_serial),
            )
        except asyncio.CancelledError:
            raise
        except ConfigEntryAuthFailed:
            raise
        except (aiohttp.ClientError, RuntimeError, TimeoutError, TypeError, ValueError) as err:
            raise RuntimeError(f"Dashboard recent sessions fetch failed: {err}") from err

    async def _async_update_load_management(
        self, transform: Callable[[Any], dict[str, Any]]
    ) -> None:
        """Read-modify-write the load-management model for this connector."""
        self._check_write_allowed()
        dashboard = self.dashboard_client
        device_id = self.dashboard_device_id
        if not self._dashboard_configured() or dashboard is None:
            raise RuntimeError("Dashboard API is not configured for smart charging schedules")
        if not device_id:
            raise RuntimeError("Dashboard device id not available")
        get_method = getattr(dashboard, "async_get_load_management", None)
        set_method = getattr(dashboard, "async_set_load_management", None)
        if get_method is None or set_method is None:
            raise RuntimeError("Dashboard load management action is not available")
        try:
            current = await get_method(self.service_location_id, device_id)
            payload = transform(current)
            await set_method(self.service_location_id, device_id, payload)
        except asyncio.CancelledError:
            raise
        except ConfigEntryAuthFailed:
            raise
        except SmappeeScheduleError:
            raise
        except (aiohttp.ClientError, RuntimeError, TimeoutError, TypeError, ValueError) as err:
            raise RuntimeError(f"Dashboard load management update failed: {err}") from err

    async def set_smart_charging_schedule(
        self,
        *,
        departure_hours: int,
        departure_minutes: int,
        days: list[str],
        target_type: str = "NONE",
        target_value: float | None = None,
        schedule_id: str | None = None,
        active: bool = True,
    ) -> None:
        """Set one smart-charging schedule via Dashboard load management (#287)."""
        await self._async_update_load_management(
            lambda current: apply_smart_charging_schedule(
                current,
                departure_hours=departure_hours,
                departure_minutes=departure_minutes,
                days=days,
                target_type=target_type,
                target_value=target_value,
                schedule_id=schedule_id,
                active=active,
            )
        )
        _LOGGER.debug("Smart charging schedule set via Dashboard load management")

    async def clear_smart_charging_schedule(self, *, schedule_id: str | None = None) -> None:
        """Disable one smart-charging schedule, keeping it for later reuse."""
        await self._async_update_load_management(
            lambda current: disable_smart_charging_schedule(current, schedule_id=schedule_id)
        )
        _LOGGER.debug("Smart charging schedule disabled via Dashboard load management")

    def _check_write_allowed(self) -> None:
        if getattr(self.dashboard_client, "monitoring_only", False) is True:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="mqtt_only")
