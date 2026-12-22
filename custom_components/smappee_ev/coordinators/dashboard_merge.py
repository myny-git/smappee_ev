"""Dashboard refresh and merge helpers for Smappee station coordinators."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime
from inspect import iscoroutinefunction
import logging
from math import isfinite
from time import monotonic, time as _now
from typing import Any, cast

from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_call_later

from ..api.errors import SmappeeMaintenanceError
from ..const import (
    DASHBOARD_REFRESH_AFTER_WRITE_DELAY,
    DASHBOARD_REFRESH_INTERVAL,
    LED_BRIGHTNESS_PROPERTY,
)
from ..helpers import anonymize_uuid, dashboard_property_value, resolve_connector_current_range
from ..models.state import (
    ChargingSchedule,
    ConnectorState,
    DashboardObject,
    IntegrationData,
    MqttPayload,
    StationState,
)
from ..state_updates import StateChanges, state_staging_copy
from .base import CoordinatorMixin

_LOGGER = logging.getLogger(__name__)
_SCHEDULE_SETTLE_SECONDS = 3
_SCHEDULE_MIN_INTERVAL = 15


class DashboardMixin(CoordinatorMixin):
    """Dashboard refresh, scheduling, and payload merge helpers."""

    _last_dashboard_refresh: float
    _last_dashboard_warning: float
    _dashboard_refresh_unsub: CALLBACK_TYPE | None
    _dashboard_refresh_task: asyncio.Task[None] | None
    _schedule_refresh_task: asyncio.Task[None] | None
    _schedule_refresh_unsub: CALLBACK_TYPE | None
    _pending_schedules: set[str]
    _schedule_refresh_after: float

    async def _maybe_refresh_dashboard_data(
        self, data: IntegrationData, force: bool = False
    ) -> bool:
        """Refresh slow Dashboard REST config/cache data when due."""
        if self._is_stopping:
            return False
        if self.dashboard_client is None:
            return False
        if self._dashboard_refresh_lock.locked():
            return False

        now = _now()
        if (
            not force
            and self._last_dashboard_refresh
            and now - self._last_dashboard_refresh < DASHBOARD_REFRESH_INTERVAL.total_seconds()
        ):
            return False

        # No await separates these checks from taking the free lock, so they
        # still hold inside it; a concurrent caller sees the lock as taken.
        async with self._dashboard_refresh_lock:
            service_location_id = self.station_client.service_location_id
            site_service_location_id = (
                getattr(self.station_client, "site_location_id", None) or service_location_id
            )
            station_serial = (
                self.station_client.charging_station_serial or self.station_client.serial
            )
            calls = {
                "charging station details": self.dashboard_client.async_get_charging_station_details(
                    station_serial
                ),
                "capacity protection": self.dashboard_client.async_get_capacity_protection(
                    site_service_location_id
                ),
                "overload protection": self.dashboard_client.async_get_overload_protection(
                    site_service_location_id
                ),
                "high-level configuration": self.dashboard_client.async_get_highlevel_configuration(
                    service_location_id
                ),
            }
            results = await asyncio.gather(*calls.values(), return_exceptions=True)

            changed = False
            errors: list[str] = []
            responses = dict(zip(calls.keys(), results, strict=True))
            usable_response = any(
                isinstance(responses[label], expected_type)
                for label, expected_type in (
                    ("charging station details", dict),
                    ("capacity protection", dict),
                    ("overload protection", dict),
                    ("high-level configuration", dict),
                )
            )
            if usable_response:
                self._last_dashboard_refresh = now
            for label, result in responses.items():
                if isinstance(result, SmappeeMaintenanceError):
                    # The client logs maintenance transitions; retain cached data.
                    continue
                if isinstance(result, BaseException):
                    if isinstance(result, ConfigEntryAuthFailed):
                        raise result
                    if isinstance(result, asyncio.CancelledError):
                        raise result
                    errors.append(f"{label}: {result}")

            details = responses.get("charging station details")
            if isinstance(details, dict):
                changed |= self._merge_dashboard_station_details(data, details)

            capacity = responses.get("capacity protection")
            if isinstance(capacity, dict):
                changed |= self._merge_dashboard_capacity(data.station, capacity)

            overload = responses.get("overload protection")
            if isinstance(overload, dict):
                changed |= self._merge_dashboard_overload(data.station, overload)

            highlevel = responses.get("high-level configuration")
            if isinstance(highlevel, dict):
                self._highlevel_configs[int(service_location_id)] = highlevel
                mapping = self._build_measurement_index_maps_by_topic_from_highlevel_configs(
                    self._highlevel_configs
                )
                self._power_index_maps_by_topic = mapping or {}

            if errors:
                self._log_dashboard_refresh_errors(errors)

            self._sync_dashboard_client_metadata(data)
            changed |= await self._refresh_dashboard_load_management(data)
            return changed

    def _queue_schedule_refresh(self, uuid: str) -> None:
        """Batch MQTT hints per station without moving the regular Dashboard deadline."""
        if (
            self._is_stopping
            or self.dashboard_client is None
            or not self.data.connectors[uuid].dashboard_device_id
        ):
            return
        self._pending_schedules.add(uuid)
        self._arm_schedule_refresh()

    def _arm_schedule_refresh(self) -> None:
        if self._schedule_refresh_task is not None or not self._pending_schedules:
            return
        if self._schedule_refresh_unsub is not None:
            self._schedule_refresh_unsub()
        delay = max(_SCHEDULE_SETTLE_SECONDS, self._schedule_refresh_after - monotonic())
        self._schedule_refresh_unsub = async_call_later(
            self.hass, delay, self._start_schedule_refresh
        )

    @callback
    def _start_schedule_refresh(self, _now: datetime) -> None:
        self._schedule_refresh_unsub = None
        if self._is_stopping:
            return
        task = self.hass.async_create_task(self._async_refresh_schedules())
        self._schedule_refresh_task = task
        task.add_done_callback(self._log_background_task_exception)

    async def _async_refresh_schedules(self) -> None:
        """Read only changed connectors and keep newer MQTT mode and session data."""
        try:
            async with self._dashboard_refresh_lock:
                if self._is_stopping or self.data is None:
                    return
                requested = self._pending_schedules.copy()
                self._pending_schedules.clear()
                self._schedule_refresh_after = monotonic() + _SCHEDULE_MIN_INTERVAL
                if await self._refresh_dashboard_load_management(self.data, only=requested):
                    self.async_update_listeners()
        except ConfigEntryAuthFailed:
            if not self._is_stopping:
                self._start_background_reauth()
        finally:
            self._schedule_refresh_task = None
            if not self._is_stopping and self.data is not None:
                self._arm_schedule_refresh()

    async def _refresh_dashboard_load_management(
        self, data: IntegrationData, *, only: set[str] | None = None
    ) -> bool:
        """Refresh per-connector Dashboard load-management state."""
        method = getattr(self.dashboard_client, "async_get_load_management", None)
        if method is None or not iscoroutinefunction(method):
            return False
        calls = {
            uuid: method(self.station_client.service_location_id, conn.dashboard_device_id)
            for uuid, conn in data.connectors.items()
            if conn.dashboard_device_id and (only is None or uuid in only)
        }
        if not calls:
            return False

        results = await asyncio.gather(*calls.values(), return_exceptions=True)
        changed = False
        errors: list[str] = []
        for uuid, result in zip(calls.keys(), results, strict=True):
            if isinstance(result, SmappeeMaintenanceError):
                continue
            if isinstance(result, BaseException):
                if isinstance(result, ConfigEntryAuthFailed):
                    raise result
                if isinstance(result, asyncio.CancelledError):
                    raise result
                errors.append(f"load management {anonymize_uuid(uuid)}: {result}")
                continue
            if isinstance(result, dict) and only is not None:
                # The REST poll can replace self.data during a request. Apply only
                # schedule fields to the live connector, never stale charging modes.
                current = self.data.connectors.get(uuid) if self.data is not None else None
                if (
                    current is not None
                    and not self._is_stopping
                    and current.dashboard_device_id == data.connectors[uuid].dashboard_device_id
                ):
                    changed |= self._merge_charging_schedules(current, result)
            elif isinstance(result, dict):
                changed |= self._merge_dashboard_load_management(data.connectors[uuid], result)

        if errors:
            self._log_dashboard_refresh_errors(errors)
        return changed

    def _merge_dashboard_load_management(self, conn: ConnectorState, payload: MqttPayload) -> bool:
        changed = False
        strategy = self._as_str(payload.get("optimizationStrategy"))
        if strategy:
            changed |= self._set_if_changed(conn, "optimization_strategy", strategy)
            changed |= self._sync_base_mode(conn)
        changed |= self._merge_charging_schedules(conn, payload)
        return changed

    def _merge_charging_schedules(self, conn: ConnectorState, payload: MqttPayload) -> bool:
        """Prefer strategy groups, which have independent switches and upcoming flags."""
        changed = False
        active = self._as_bool(payload.get("active"))
        if active is not None:
            changed |= self._set_if_changed(conn, "load_management_active", active)
        groups = payload.get("schedulesForOptimizationStrategy")
        # Older responses have only the top-level Smart list.
        smart = payload.get("schedules")
        if isinstance(groups, list):
            for group in groups:
                strategies = (
                    group.get("optimizationStrategies") if isinstance(group, dict) else None
                )
                if not isinstance(strategies, list):
                    continue
                enabled = self._as_bool(group.get("active"))
                rows = group.get("schedules")
                if "NONE" in strategies:
                    if enabled is not None:
                        changed |= self._set_if_changed(conn, "standard_schedules_enabled", enabled)
                    if isinstance(rows, list):
                        changed |= self._set_if_changed(
                            conn, "standard_charging_schedules", self._parse_schedules(rows)
                        )
                elif "SCHEDULES_ONLY" in strategies or "SCHEDULES_FIRST_THEN_EXCESS" in strategies:
                    if enabled is not None:
                        changed |= self._set_if_changed(conn, "smart_schedules_enabled", enabled)
                    if isinstance(rows, list):
                        smart = rows
        if isinstance(smart, list):
            changed |= self._set_if_changed(
                conn, "charging_schedules", self._parse_schedules(smart)
            )
        return changed

    @classmethod
    def _parse_schedules(cls, rows: list[Any]) -> list[ChargingSchedule]:
        return [
            schedule
            for item in rows
            if isinstance(item, dict)
            and (schedule := cls._parse_charging_schedule(item)) is not None
        ]

    @classmethod
    def _parse_charging_schedule(cls, item: dict[str, Any]) -> ChargingSchedule | None:
        """Parse one load-management schedule; unknown shapes are skipped."""
        window = item.get("operatingWindow")
        window = window if isinstance(window, dict) else {}
        day_types = item.get("dayTypes")
        return ChargingSchedule(
            schedule_id=cls._as_str(item.get("id")),
            active=cls._as_bool(item.get("active")),
            upcoming=cls._as_bool(item.get("upcoming")),
            day_types=[str(day) for day in day_types if isinstance(day, str)]
            if isinstance(day_types, list)
            else [],
            departure_hours=cls._schedule_int(item.get("hours"), 23),
            departure_minutes=cls._schedule_int(item.get("minutes"), 59),
            operating_window_from=cls._window_time(window.get("from")),
            operating_window_to=cls._window_time(window.get("to")),
            optimisation_target=cls._as_str(item.get("optimisationTarget")),
            minimum_driving_range_km=cls._as_float(item.get("minimumDrivingRange")),
            maximum_additional_range_km=cls._as_float(item.get("maximumAdditionalRange")),
            minimum_additional_kwh=cls._as_float(item.get("minimumAdditionalKwh")),
            minimum_target_soc=cls._schedule_int(item.get("minimumTargetSoC"), 100),
        )

    @staticmethod
    def _schedule_int(value: Any, maximum: int) -> int | None:
        """Reject booleans and fractional values before converting schedule fields."""
        if isinstance(value, bool) or not isinstance(value, int | float | str):
            return None
        if isinstance(value, float) and not value.is_integer():
            return None
        with suppress(ValueError):
            number = int(value)
            if 0 <= number <= maximum:
                return number
        return None

    @classmethod
    def _window_time(cls, value: Any) -> str | None:
        if not isinstance(value, dict):
            return None
        hours = cls._schedule_int(value.get("hours"), 23)
        minutes = cls._schedule_int(value.get("minutes"), 59)
        if hours is None or minutes is None:
            return None
        return f"{hours:02d}:{minutes:02d}"

    @staticmethod
    def _as_float(value: Any) -> float | None:
        if isinstance(value, bool) or value is None:
            return None
        try:
            number = float(value)
            return number if isfinite(number) else None
        except TypeError, ValueError, OverflowError:
            return None

    def _sync_dashboard_client_metadata(self, data: IntegrationData) -> None:
        """Copy Dashboard identifiers from state onto command clients."""
        self.station_client.dashboard_client = self.dashboard_client
        self.station_client.dashboard_device_id = data.station.dashboard_led_device_id
        for connector_uuid, conn in data.connectors.items():
            client = self.connector_clients.get(connector_uuid)
            if client is None:
                continue
            client.dashboard_client = self.dashboard_client
            client.dashboard_device_id = conn.dashboard_device_id

    def _log_dashboard_refresh_errors(self, errors: list[str]) -> None:
        now = _now()
        if now - self._last_dashboard_warning < DASHBOARD_REFRESH_INTERVAL.total_seconds():
            _LOGGER.debug("Dashboard refresh still failing: %s", "; ".join(errors))
            return
        self._last_dashboard_warning = now
        _LOGGER.warning(
            "Dashboard refresh failed; keeping existing MQTT/API data: %s", "; ".join(errors)
        )

    def async_schedule_dashboard_refresh(
        self, delay: float = DASHBOARD_REFRESH_AFTER_WRITE_DELAY
    ) -> None:
        """Schedule a forced dashboard refresh after a write."""
        if self._is_stopping:
            return
        self._cancel_dashboard_refresh_timer()

        if delay <= 0:
            self._start_dashboard_refresh_task()
            return

        async def _refresh(_now: datetime) -> None:
            self._dashboard_refresh_unsub = None
            if self._is_stopping:
                return
            self._start_dashboard_refresh_task()

        self._dashboard_refresh_unsub = async_call_later(self.hass, delay, _refresh)

    def _start_dashboard_refresh_task(self) -> None:
        """Start a dashboard refresh; callers have checked that shutdown has not begun."""
        task = self._dashboard_refresh_task
        if task is not None and not task.done():
            task.cancel()
        task = self.hass.async_create_task(self._async_dashboard_refresh_now())
        self._dashboard_refresh_task = task
        task.add_done_callback(self._log_background_task_exception)

    async def _async_dashboard_refresh_now(self) -> None:
        try:
            if self._is_stopping:
                return
            if self.data is None:
                return
            baseline = state_staging_copy(self.data)
            confirmation_version = self._state_confirmations.version
            staged = state_staging_copy(baseline)
            await self._maybe_refresh_dashboard_data(staged, force=True)
            current = self.data
            if current is not None:
                concurrent = StateChanges.between(baseline, current)
                confirmed = self._state_confirmations.since(confirmation_version, current)
                changed = StateChanges.between(baseline, staged).apply(current)
                changed |= concurrent.apply(current)
                changed |= confirmed.apply(current)
                if changed:
                    self.async_update_listeners()
                self._sync_dashboard_client_metadata(current)
            if current and not self._is_stopping:
                # Configuration writes also affect the smartdevice properties.
                # Go through the coordinator so its normal refresh serialization applies.
                self._force_smartdevice_refresh = True
                await self.async_request_refresh()
        except asyncio.CancelledError:
            raise
        except ConfigEntryAuthFailed:
            if not self._is_stopping:
                self._start_background_reauth()
        finally:
            if self._dashboard_refresh_task is asyncio.current_task():
                self._dashboard_refresh_task = None

    def _cancel_dashboard_refresh_timer(self) -> None:
        """Cancel a scheduled dashboard refresh timer."""
        if self._dashboard_refresh_unsub is None:
            return

        unsub = self._dashboard_refresh_unsub
        self._dashboard_refresh_unsub = None
        with suppress(RuntimeError):
            unsub()

    def _merge_dashboard_station_details(
        self, data: IntegrationData, details: DashboardObject
    ) -> bool:
        station = data.station
        changed = False

        changed |= self._set_if_changed(
            station, "dashboard_available", self._as_bool(details.get("available"))
        )
        changed |= self._set_if_changed(
            station, "station_features", [str(item) for item in details.get("features") or []]
        )
        changed |= self._set_if_changed(
            station, "maximum_capacity_a", self._as_int(details.get("maximumCapacity"))
        )
        if "cableLocked" in details:
            changed |= self._set_if_changed(
                station, "cable_locked", self._as_bool(details["cableLocked"])
            )
        changed |= self._set_if_changed(station, "dashboard_charging_station_details", details)

        offline = details.get("offlineCharging")
        if isinstance(offline, dict):
            changed |= self._set_if_changed(
                station, "offline_charging_enabled", self._as_bool(offline.get("enabled"))
            )
            changed |= self._set_if_changed(
                station,
                "offline_failsafe_current_a",
                self._as_int(offline.get("failSafe")),
            )

        for module in details.get("modules") or []:
            if not isinstance(module, dict):
                continue
            changed |= self._merge_dashboard_module(data, module)

        return cast(bool, changed)

    def _merge_dashboard_module(self, data: IntegrationData, module: DashboardObject) -> bool:
        smart_device = module.get("smartDevice")
        if not isinstance(smart_device, dict):
            return False
        device_type = smart_device.get("type")
        category = device_type.get("category") if isinstance(device_type, dict) else device_type
        if str(category or "").upper() == "LED":
            return self._merge_dashboard_led(data.station, smart_device)
        if str(category or "").upper() != "CARCHARGER":
            return False

        conn = self._dashboard_connector_for_module(data, module, smart_device)
        if conn is None:
            return False

        changed = False
        changed |= self._set_if_changed(
            conn, "dashboard_device_id", self._as_str(smart_device.get("id"))
        )
        changed |= self._set_if_changed(
            conn,
            "dashboard_device_uuid",
            self._as_str(smart_device.get("uuid"))
            or self._device_uuid_from_dashboard_channel(smart_device),
        )
        changed |= self._set_if_changed(
            conn, "dashboard_device_name", self._as_str(smart_device.get("name"))
        )

        props = smart_device.get("configurationProperties") or []
        reported_min = self._dashboard_prop_int(
            props, "etc.smart.device.type.car.charger.config.min.current"
        )
        reported_max = self._dashboard_prop_int(
            props, "etc.smart.device.type.car.charger.config.max.current"
        )
        min_current, max_current = resolve_connector_current_range(
            previous_min=conn.min_current,
            previous_max=conn.max_current,
            reported_min=reported_min,
            reported_max=reported_max,
        )
        if min_current > conn.max_current:
            changed |= self._set_if_changed(conn, "max_current", max_current)
            changed |= self._set_if_changed(conn, "min_current", min_current)
        else:
            changed |= self._set_if_changed(conn, "min_current", min_current)
            changed |= self._set_if_changed(conn, "max_current", max_current)
        changed |= self._set_dashboard_int_prop(
            conn, props, "min_surpluspct", "etc.smart.device.type.car.charger.config.min.excesspct"
        )
        changed |= self._set_dashboard_int_prop(
            conn,
            props,
            "support_grid",
            "etc.smart.device.type.car.charger.config.max.gridassistanceamps",
        )

        car_charger = smart_device.get("carCharger")
        if isinstance(car_charger, dict):
            changed |= self._merge_dashboard_car_charger_fallback(conn, car_charger)

        return cast(bool, changed)

    def _merge_dashboard_led(self, station: StationState, smart_device: DashboardObject) -> bool:
        changed = self._set_if_changed(
            station, "dashboard_led_device_id", self._as_str(smart_device.get("id"))
        )
        props = smart_device.get("configurationProperties") or []
        value = self._dashboard_prop_int(props, LED_BRIGHTNESS_PROPERTY)
        changed |= self._set_if_changed(station, "led_brightness", value)
        return cast(bool, changed)

    def _dashboard_connector_for_module(
        self,
        data: IntegrationData,
        module: DashboardObject,
        smart_device: DashboardObject,
    ) -> ConnectorState | None:
        candidates = {
            self._as_str(smart_device.get("uuid")),
            self._device_uuid_from_dashboard_channel(smart_device),
        }
        for candidate in candidates:
            if candidate and candidate in data.connectors:
                return data.connectors[candidate]

        position = self._as_int(module.get("position"))
        if position is None:
            return None
        for conn in data.connectors.values():
            if conn.connector_number == position:
                return conn
        return None

    def _merge_dashboard_car_charger_fallback(
        self, conn: ConnectorState, car_charger: DashboardObject
    ) -> bool:
        changed = False
        changed |= self._set_if_empty(
            conn, "connection_status", car_charger.get("connectionStatus")
        )
        changed |= self._set_if_empty(conn, "iec_status", car_charger.get("iecStatus"))
        changed |= self._set_if_empty(conn, "raw_charging_mode", car_charger.get("chargingMode"))
        changed |= self._set_if_empty(
            conn, "optimization_strategy", car_charger.get("optimizationStrategy")
        )

        status = car_charger.get("status")
        if isinstance(status, dict):
            changed |= self._set_if_empty(conn, "status_current", status.get("current"))
            changed |= self._set_if_empty(conn, "session_cause", status.get("current"))
            if conn.stopped_by_cloud is None and status.get("stoppedByCloud") is not None:
                changed |= self._set_if_changed(
                    conn, "stopped_by_cloud", bool(status.get("stoppedByCloud"))
                )

        if conn.selected_mode is None or conn.ui_mode_base is None:
            base = self._derive_base_mode(conn.raw_charging_mode, conn.optimization_strategy)
            changed |= self._set_if_empty(conn, "ui_mode_base", base)
            changed |= self._set_if_empty(conn, "selected_mode", base)

        changed |= self._update_evcc(conn)
        return cast(bool, changed)

    @staticmethod
    def _as_bool(value: Any) -> bool | None:
        if isinstance(value, bool):
            return value
        return None

    @staticmethod
    def _as_str(value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    def _set_if_empty(self, obj: object, attr: str, value: Any) -> bool:
        if value is None:
            return False
        cur = getattr(obj, attr, None)
        if cur not in (None, "", "Initialize"):
            return False
        return cast(bool, self._set_if_changed(obj, attr, str(value)))

    def _set_dashboard_int_prop(
        self, obj: object, props: list[Any], attr: str, spec_name: str
    ) -> bool:
        return cast(
            bool,
            self._set_if_changed(obj, attr, self._dashboard_prop_int(props, spec_name)),
        )

    def _dashboard_prop_int(self, props: list[Any], spec_name: str) -> int | None:
        raw = self._dashboard_prop_value(props, spec_name)
        return self._as_int(raw)

    @staticmethod
    def _dashboard_prop_value(props: list[Any], spec_name: str) -> Any:
        for prop in props:
            if not isinstance(prop, dict):
                continue
            spec = prop.get("spec") or {}
            if not isinstance(spec, dict) or spec.get("name") != spec_name:
                continue
            return dashboard_property_value(prop)
        return None

    @staticmethod
    def _device_uuid_from_dashboard_channel(smart_device: DashboardObject) -> str | None:
        car_charger = smart_device.get("carCharger")
        if not isinstance(car_charger, dict):
            return None
        channel = car_charger.get("chargingStateUpdateChannel")
        if not isinstance(channel, dict):
            return None
        name = channel.get("name")
        if not isinstance(name, str):
            return None
        marker = "/devices/"
        if marker not in name:
            return None
        return name.split(marker, 1)[1].split("/", 1)[0] or None

    def _merge_dashboard_capacity(self, station: StationState, payload: DashboardObject) -> bool:
        changed = False
        changed |= self._set_if_changed(
            station, "capacity_protection_active", self._as_bool(payload.get("active"))
        )
        value = payload.get("capacityMaximumPower")
        if value is not None:
            with suppress(TypeError, ValueError):
                changed |= self._set_if_changed(
                    station, "capacity_maximum_power_kw", round(float(value), 1)
                )
        return cast(bool, changed)

    def _merge_dashboard_overload(self, station: StationState, payload: DashboardObject) -> bool:
        changed = False
        changed |= self._set_if_changed(
            station, "overload_protection_active", self._as_bool(payload.get("active"))
        )
        changed |= self._set_if_changed(
            station, "overload_maximum_load_a", self._as_int(payload.get("maximumLoad"))
        )
        return cast(bool, changed)
