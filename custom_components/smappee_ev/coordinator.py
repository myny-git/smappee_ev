"""Coordinator logic for Smappee EV service locations and charging stations."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
import logging
from time import monotonic as _monotonic, time as _now
from typing import Any, override

from aiohttp import ClientError
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed

from .api.dashboard_client import SmappeeDashboardClient
from .api.device_handle import SmappeeDeviceHandle, SmartDeviceRequests
from .api.discovery import MqttChannelSpec
from .api.errors import SmappeeError
from .const import (
    MQTT_REAL_POWER_FRESHNESS_TIMEOUT,
    SMARTDEVICE_FALLBACK_INTERVAL,
    SMARTDEVICE_REFRESH_INTERVAL,
)
from .coordinators.api_state import ConnectorRestSnapshot, StationApiMixin
from .coordinators.dashboard_merge import DashboardMixin
from .coordinators.freshness import MeasurementFreshness, MqttApplyResult
from .coordinators.freshness_coordinator import FreshnessCoordinator
from .coordinators.mqtt_apply import MqttMixin
from .coordinators.power import (
    PowerMixin,
    empty_power_topic_map,
    indexes_and_field_from_aspect_paths,
    indexes_from_aspect_paths,
    mqtt_channel_topic,
    power_aggregate_values,
    power_group_updates,
    to_int,
)
from .coordinators.session_tracking import SessionTrackingMixin
from .coordinators.storage import StorageMeasurements
from .coordinators.submeters import MeterReading, build_submeters
from .coordinators.update_failure import update_failed
from .helpers import anonymize_uuid
from .models.state import (
    ConnectorState,
    DashboardObject,
    HighLevelConfigMap,
    IntegrationData,
    SiteData,
    SiteState,
)
from .mqtt_specs import mqtt_specs_from_highlevel_configs
from .state_updates import StateChanges, StateConfirmations, state_staging_copy

_LOGGER = logging.getLogger(__name__)


class SmappeeSiteCoordinator(FreshnessCoordinator[SiteData]):
    """Single source of truth for one site/service-location MQTT state."""

    def __init__(
        self,
        hass: HomeAssistant,
        *,
        site_location_id: int,
        site_name: str,
        site_uuid: str | None,
        gateway_serial: str | None,
        gateway_type: str | None,
        update_interval: int,
        config_entry: ConfigEntry[Any] | None = None,
        highlevel_configs: HighLevelConfigMap | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=f"Smappee EV Site Coordinator {site_location_id}",
            update_interval=timedelta(seconds=update_interval),
            config_entry=config_entry,
        )
        self.site_location_id = int(site_location_id)
        self.site_name = site_name
        self.site_uuid = site_uuid
        self.gateway_serial = gateway_serial
        self.gateway_type = gateway_type
        self._highlevel_configs = highlevel_configs or {}
        self.configure_meters(mqtt_specs_from_highlevel_configs(self._highlevel_configs, log=False))
        self.monitoring_only = False
        self.measurement_freshness = MeasurementFreshness()
        self._power_index_maps_by_topic: dict[str, DashboardObject] | None = None
        self._power_map_retry_after = 0.0
        self.mqtt_transport_connected = False
        self.last_valid_charger_telemetry_rx: datetime | None = None
        self.last_real_power_rx: datetime | None = None
        self.last_heartbeat_rx: datetime | None = None

    def configure_meters(self, specs: list[MqttChannelSpec]) -> None:
        """Compile site mappings once, from Dashboard discovery or the private snapshot."""
        self.storage_measurements = StorageMeasurements.from_specs(specs)
        self.submeters = build_submeters(specs)
        self._index_meters(specs)

    def add_submeters(self, specs: list[MqttChannelSpec]) -> None:
        """Keep existing reading objects, which are also held by their entities."""
        for key, meter in build_submeters(specs).items():
            self.submeters.setdefault(key, meter)
        self._index_meters(specs)

    def _index_meters(self, specs: list[MqttChannelSpec]) -> None:
        self._meter_readings: dict[str, list[MeterReading]] = {}
        for meter in self.submeters.values():
            for reading in meter.readings.values():
                self._meter_readings.setdefault(reading.topic, []).append(reading)
        self._submeter_only_topics = self._meter_readings.keys() - {
            spec.topic for spec in specs if spec.role not in ("submeter", "car_charger")
        }

    @override
    async def _async_update_data(self) -> SiteData:
        await self._ensure_power_index_map()
        return self.data or SiteData(site=SiteState())

    async def _ensure_power_index_map(self) -> None:
        if self._power_index_maps_by_topic is not None:
            return
        mapping = self._build_measurement_index_maps_by_topic_from_highlevel_configs(
            self._highlevel_configs
        )
        if mapping:
            self._power_index_maps_by_topic = mapping

    def _build_measurement_index_maps_by_topic_from_highlevel_configs(
        self, configs: HighLevelConfigMap
    ) -> dict[str, DashboardObject] | None:
        maps_by_topic: dict[str, DashboardObject] = {}
        for cfg in configs.values():
            mapping = self._build_measurement_index_maps_by_topic_from_highlevel(cfg)
            if not mapping:
                continue
            for topic, topic_map in mapping.items():
                merged = maps_by_topic.setdefault(topic, empty_power_topic_map())
                for role in ("grid", "pv"):
                    for key in ("power", "power_field", "current", "energy"):
                        value = topic_map[role].get(key)
                        if value and not merged[role].get(key):
                            merged[role][key] = value
        return maps_by_topic or None

    def _build_measurement_index_maps_by_topic_from_highlevel(
        self, cfg: DashboardObject
    ) -> dict[str, DashboardObject] | None:
        maps_by_topic: dict[str, DashboardObject] = {}
        for meas in cfg.get("measurements") or []:
            if not isinstance(meas, dict):
                continue
            channels = meas.get("updateChannels") or {}
            if not isinstance(channels, dict):
                continue
            power_idx, power_field = indexes_and_field_from_aspect_paths(
                channels.get("activePower"), "activePowerData", "channelData"
            )
            power_topic = mqtt_channel_topic(channels.get("activePower"))
            current_idx = indexes_from_aspect_paths(channels.get("current"), "currentData")
            current_topic = mqtt_channel_topic(channels.get("current"))
            energy_idx = indexes_from_aspect_paths(
                channels.get("meterReadings"), "importActiveEnergyData"
            )
            energy_topic = mqtt_channel_topic(channels.get("meterReadings"))
            mtype = str(meas.get("type") or "").upper()
            if mtype == "GRID":
                if power_topic:
                    topic_map = maps_by_topic.setdefault(power_topic, empty_power_topic_map())
                    topic_map["grid"]["power"] = power_idx
                    topic_map["grid"]["power_field"] = power_field
                if current_topic:
                    topic_map = maps_by_topic.setdefault(current_topic, empty_power_topic_map())
                    topic_map["grid"]["current"] = current_idx
                if energy_topic:
                    topic_map = maps_by_topic.setdefault(energy_topic, empty_power_topic_map())
                    topic_map["grid"]["energy"] = energy_idx
                continue
            if mtype == "PRODUCTION":
                if power_topic:
                    topic_map = maps_by_topic.setdefault(power_topic, empty_power_topic_map())
                    topic_map["pv"]["power"] = power_idx
                    topic_map["pv"]["power_field"] = power_field
                if current_topic:
                    topic_map = maps_by_topic.setdefault(current_topic, empty_power_topic_map())
                    topic_map["pv"]["current"] = current_idx
                if energy_topic:
                    topic_map = maps_by_topic.setdefault(energy_topic, empty_power_topic_map())
                    topic_map["pv"]["energy"] = energy_idx
        return maps_by_topic or None

    def _set_if_changed(self, obj: object, attr: str, value: object) -> bool:
        if value is None:
            return False
        cur = getattr(obj, attr, None)
        if value != cur:
            setattr(obj, attr, value)
            return True
        return False

    def _apply_site_group(
        self,
        site: SiteState,
        payload: dict,
        power_idxs: list[int],
        current_idxs: list[int],
        energy_idxs: list[int],
        power_key_prefix: str,
        power_field: str | None = None,
        accepted: set[str] | None = None,
    ) -> bool:
        accepted = accepted if accepted is not None else set()
        changed = False
        for field, updates in power_group_updates(
            payload, power_idxs, current_idxs, energy_idxs, power_key_prefix, power_field
        ):
            accepted.add(field)
            for attr, value in updates.items():
                changed |= self._set_if_changed(site, attr, value)
        return changed

    def _handle_power(
        self, topic: str, payload: dict, result: MqttApplyResult | None = None
    ) -> bool:
        data = self.data
        if not data:
            return False
        idx_map = (self._power_index_maps_by_topic or {}).get(topic)
        site = data.site
        accepted = result.site_fields if result is not None else set()
        changed = self.storage_measurements.apply(site, topic, payload, accepted)
        for reading in self._meter_readings.get(topic, ()):
            changed |= reading.apply(payload, accepted)
        # A dedicated appliance topic may contain placeholder site totals.
        if topic in self._submeter_only_topics:
            return changed
        grid = idx_map.get("grid", {}) if idx_map else {}
        pv = idx_map.get("pv", {}) if idx_map else {}
        changed |= self._apply_site_group(
            site,
            payload,
            grid.get("power", []),
            grid.get("current", []),
            grid.get("energy", []),
            "grid",
            grid.get("power_field"),
            accepted,
        )
        changed |= self._apply_site_group(
            site,
            payload,
            pv.get("power", []),
            pv.get("current", []),
            pv.get("energy", []),
            "pv",
            pv.get("power_field"),
            accepted,
        )

        payload_location_id = payload.get("serviceLocationId")
        if payload_location_id is not None:
            # to_int returns 0 (or a default) if parsing fails safely
            if to_int(payload_location_id, -1) != self.site_location_id:
                return changed

        for field, value in power_aggregate_values(payload):
            accepted.add(field)
            changed |= self._set_if_changed(site, field, int(value))
        return changed

    def apply_mqtt_connection_change(self, up: bool) -> None:
        data = self.data
        if not data:
            return
        site = data.site
        changed = False
        site.last_mqtt_rx = _now()
        if up and not getattr(site, "mqtt_connected", False):
            site.mqtt_connected = True
            changed = True
            _LOGGER.info("Site %s MQTT availability recovered", anonymize_uuid(self.site_uuid))
        elif not up and getattr(site, "mqtt_connected", None) is not False:
            site.mqtt_connected = False
            changed = True
            _LOGGER.log(
                logging.DEBUG if self.hass.is_stopping is True else logging.INFO,
                "Site %s MQTT unavailable",
                anonymize_uuid(self.site_uuid),
            )
        if changed:
            self.async_update_listeners()

    def apply_mqtt_properties(self, topic: str, payload: dict) -> MqttApplyResult:
        result = MqttApplyResult()
        data = self.data
        if not data:
            return result
        data.site.last_mqtt_rx = _now()
        changed = False
        if not getattr(data.site, "mqtt_connected", False):
            data.site.mqtt_connected = True
            changed = True
        changed |= self._handle_power(topic, payload, result)
        changed |= self.measurement_freshness.record(result)
        if changed:
            self.async_update_listeners()
        return result


class SmappeeStationCoordinator(
    SessionTrackingMixin,
    StationApiMixin,
    MqttMixin,
    PowerMixin,
    DashboardMixin,
    FreshnessCoordinator[IntegrationData],
):
    """Single source of truth: fetch station + all connector state here."""

    def __init__(
        self,
        hass: HomeAssistant,
        station_client: SmappeeDeviceHandle,
        connector_clients: dict[str, SmappeeDeviceHandle],  # keyed by UUID
        update_interval: int,
        config_entry: ConfigEntry[Any] | None = None,
        dashboard_client: SmappeeDashboardClient | None = None,
        highlevel_configs: HighLevelConfigMap | None = None,
        site_name: str | None = None,
        gateway_serial: str | None = None,
        gateway_type: str | None = None,
        station_name: str | None = None,
        station_model: str | None = None,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="Smappee EV Coordinator",
            update_interval=timedelta(seconds=update_interval),
            config_entry=config_entry,
        )
        self.station_client = station_client
        self.connector_clients = connector_clients
        self.dashboard_client = dashboard_client
        self.monitoring_only = False
        self._highlevel_configs = highlevel_configs or {}
        self.site_name = site_name
        self.gateway_serial = gateway_serial
        self.gateway_type = gateway_type
        self.station_name = station_name
        self.station_model = station_model
        self.last_connector_rx: dict[str, datetime] = {}
        self._state_confirmations = StateConfirmations()
        self.measurement_freshness = MeasurementFreshness()
        self.station_client.dashboard_client = dashboard_client
        for client in self.connector_clients.values():
            client.dashboard_client = dashboard_client
        self._power_index_maps_by_topic: dict[str, DashboardObject] | None = None
        self._power_map_retry_after = 0.0
        self.mqtt_transport_connected = False
        self.last_valid_charger_telemetry_rx: datetime | None = None
        self.last_real_power_rx: datetime | None = None
        self.last_heartbeat_rx: datetime | None = None
        self._station_api_available: bool | None = None
        self._connector_api_available: dict[str, bool] = {}
        # Last raw smartdevice payload per connector UUID; read by diagnostics only.
        self.last_smartdevice_payloads: dict[str, DashboardObject] = {}
        self._connector_session_available: dict[str, bool] = {}
        self._session_query_success: dict[str, float] = {}
        self._complete_control: dict[str, dict[str, str]] = {}
        self._last_session_api_attempt = 0.0
        self._session_refresh_unsub: CALLBACK_TYPE | None = None
        self._session_active_loop_unsub: CALLBACK_TYPE | None = None
        self._session_active_loop_interval: int | None = None
        self._session_start_refresh_unsubs: dict[str | None, list[CALLBACK_TYPE]] = {}
        self._paused_session_connectors: set[str | None] = set()
        self._session_final_refresh_unsubs: dict[str | None, list[CALLBACK_TYPE]] = {}
        self._session_final_refresh_scheduled: set[str | None] = set()
        self._session_refresh_lock = asyncio.Lock()
        self._session_refresh_task: asyncio.Task[None] | None = None
        self._session_tracking_started = False
        self._last_dashboard_refresh = 0.0
        self._last_smartdevice_refresh: float | None = None
        self._smartdevice_refresh_error: Exception | None = None
        self._force_smartdevice_refresh = False
        # Transport callbacks only; payloads may mark the published state online.
        self._mqtt_connection_up: bool | None = None
        self._last_dashboard_warning = 0.0
        self._dashboard_refresh_lock = asyncio.Lock()
        self._dashboard_refresh_unsub: CALLBACK_TYPE | None = None
        self._dashboard_refresh_task: asyncio.Task | None = None
        self._schedule_signals: dict[str, tuple[str | None, str | None, bool | None]] = {}
        self._pending_schedules: set[str] = set()
        self._schedule_refresh_unsub: CALLBACK_TYPE | None = None
        self._schedule_refresh_task: asyncio.Task[None] | None = None
        self._schedule_refresh_after = 0.0
        self._shutting_down = False

    @override
    async def _async_update_data(self) -> IntegrationData:
        """Check freshness locally; only poll REST when its deadline is reached."""
        if self._is_stopping:
            return self.data
        now = _monotonic()
        if (
            not self._force_smartdevice_refresh
            and self._last_smartdevice_refresh is not None
            and now - self._last_smartdevice_refresh
            < self._smartdevice_poll_interval().total_seconds()
        ):
            # A local timer tick must not turn a failed REST update into a recovery.
            if self._smartdevice_refresh_error is not None:
                raise self._smartdevice_refresh_error
            return self.data

        self._force_smartdevice_refresh = False
        self._last_smartdevice_refresh = now
        self._smartdevice_refresh_error = None
        try:
            return await self._async_fetch_data()
        except asyncio.CancelledError:
            # An interrupted attempt supplied no snapshot to reuse on later ticks.
            self._last_smartdevice_refresh = None
            raise
        except Exception as err:
            self._smartdevice_refresh_error = err
            raise

    def extend_inventory(
        self, clients: dict[str, SmappeeDeviceHandle], configs: HighLevelConfigMap
    ) -> None:
        """Attach newly discovered connectors while preserving live coordinator state."""
        for uuid, client in clients.items():
            client.dashboard_client = self.dashboard_client
            self.connector_clients[uuid] = client
            self.data.connectors[uuid] = ConnectorState(
                connector_number=client.connector_number or 1, api_available=False
            )
        if clients:
            self._force_smartdevice_refresh = True
            self._last_dashboard_refresh = 0
        if configs:
            self._highlevel_configs = configs
            self._power_index_maps_by_topic = (
                self._build_measurement_index_maps_by_topic_from_highlevel_configs(configs)
            )

    def _smartdevice_poll_interval(self) -> timedelta:
        """Use slow REST checks only with fresh charger traffic and reachable REST."""
        data = self.data
        if self._smartdevice_refresh_error is not None or (
            data is not None
            and (
                data.station.api_available is False
                or any(conn.api_available is False for conn in data.connectors.values())
            )
        ):
            return SMARTDEVICE_FALLBACK_INTERVAL
        last_rx = self.last_valid_charger_telemetry_rx
        if (
            self.mqtt_transport_connected
            and last_rx is not None
            and timedelta(0) <= datetime.now(UTC) - last_rx < MQTT_REAL_POWER_FRESHNESS_TIMEOUT
        ):
            return SMARTDEVICE_REFRESH_INTERVAL
        return SMARTDEVICE_FALLBACK_INTERVAL

    async def _async_fetch_data(self) -> IntegrationData:
        """Fetch and merge one fresh station/connector REST snapshot."""
        # Share successes and failures for this refresh only. The next refresh
        # must fetch a new list rather than replaying an older REST snapshot.
        requests: SmartDeviceRequests = {}
        refresh_start = state_staging_copy(self.data) if self.data is not None else None
        confirmation_version = self._state_confirmations.version
        try:
            # Fetch remote values into isolated objects. Do not preserve live
            # telemetry from a snapshot retained while network I/O is pending.
            rest_station = await self._fetch_station_state(self.station_client, requests=requests)

            # ---- Connectors in parallel ----
            pairs = list(self.connector_clients.items())  # [(uuid, client), ...]
            coros = [self._fetch_connector_state(client, requests=requests) for _, client in pairs]
            results = await asyncio.gather(*coros, return_exceptions=True)

            await self._ensure_power_index_map()
            baseline = state_staging_copy(
                self.data
                or IntegrationData(
                    station=rest_station,
                    connectors={
                        uuid: ConnectorState(connector_number=client.connector_number or 1)
                        for uuid, client in pairs
                    },
                )
            )
            staged = state_staging_copy(baseline)
            await self._maybe_refresh_dashboard_data(staged)
            dashboard_changes = StateChanges.between(baseline, staged)

            # All awaits are finished. Merge remote fields into the CURRENT
            # snapshot and return without yielding, preserving MQTT and sessions.
            current = self.data
            station_state = self._merge_station_rest_state(
                current.station if current else None, rest_station
            )

            connectors_state: dict[str, ConnectorState] = {}
            for (uuid, client), res in zip(pairs, results, strict=True):
                if isinstance(res, asyncio.CancelledError):
                    raise res
                if isinstance(res, ConfigEntryAuthFailed):
                    raise res
                if isinstance(res, Exception):
                    self._log_connector_api_transition(uuid, False, res)
                    # Preserve last-known values, but mark this connector unreachable
                    # for Home Assistant availability.
                    prev = (self.data.connectors or {}).get(uuid) if self.data else None
                    if prev is not None:
                        connectors_state[uuid] = replace(prev, api_available=False)
                    else:
                        connectors_state[uuid] = ConnectorState(
                            connector_number=getattr(client, "connector_number", 1),
                            api_available=False,
                        )
                elif isinstance(res, ConnectorState | ConnectorRestSnapshot):
                    self._log_connector_api_transition(uuid, True)
                    if isinstance(res, ConnectorRestSnapshot) and res.payload is not None:
                        self.last_smartdevice_payloads[uuid] = res.payload
                    prev = (current.connectors or {}).get(uuid) if current else None
                    # A poll may lag behind MQTT; live charger state takes precedence.
                    connectors_state[uuid] = self._merge_connector_rest_state(
                        prev, res, keep_session_state=self._mqtt_reports_charger_state(uuid)
                    )

            # A hardware scan may have added connectors while this poll was in flight.
            if current is not None and len(self.connector_clients) > len(pairs):
                for uuid in current.connectors.keys() - {key for key, _ in pairs}:
                    connectors_state[uuid] = current.connectors[uuid]
            data = IntegrationData(
                station=station_state,
                connectors=connectors_state,
                recent_sessions=current.recent_sessions if current else [],
            )
            dashboard_changes.apply(data)
            if refresh_start is not None and current is not None:
                # New commands and MQTT state take precedence over responses
                # that were already in flight when those updates arrived.
                StateChanges.between(refresh_start, current).apply(data)
            if current is not None:
                self._state_confirmations.since(confirmation_version, current).apply(data)
            self._sync_dashboard_client_metadata(data)
            # Last step, on the final merged state and without yielding: the
            # returned snapshot is published as soon as this method returns.
            self._apply_rest_session_transitions(current, data)
            return data

        except asyncio.CancelledError:
            raise
        except ConfigEntryAuthFailed:
            raise
        except (SmappeeError, ClientError, TimeoutError) as err:
            # Translated: a failed first refresh shows this as the setup retry reason.
            raise update_failed(err, "update_failed") from err

    def async_start_session_tracking(self) -> None:
        """Start the state-driven recent-session refresh manager."""
        if self._session_tracking_started:
            return
        self._session_tracking_started = True
        self._schedule_session_refresh("startup", delay=0, force=True)
        self._sync_session_tracking_from_current_state()

    @override
    async def async_shutdown(self) -> None:
        """Cancel session refresh callbacks and background tasks."""
        self.cancel_delayed_refreshes()
        await super().async_shutdown()
        tasks = [
            task
            for task in (
                self._dashboard_refresh_task,
                self._session_refresh_task,
                self._schedule_refresh_task,
            )
            if task is not None
        ]
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def control_observation(self, connector_uuid: str | None) -> dict[str, str] | None:
        """Return the last complete control packet received for a connector."""
        return self._complete_control.get(connector_uuid) if connector_uuid else None

    def session_queried_at(self, connector_uuid: str) -> float | None:
        """Return when the session query last succeeded for a connector, in epoch seconds."""
        return self._session_query_success.get(connector_uuid)

    def record_confirmed_write(self, connector_uuid: str | None, changes: dict[str, Any]) -> None:
        """Protect confirmed command fields from older in-flight responses."""
        self._state_confirmations.record(connector_uuid, changes)

    def cancel_delayed_refreshes(self) -> None:
        """Synchronously cancel delayed refresh callbacks/tasks during shutdown."""
        self._shutting_down = True
        self.cancel_freshness_timer()

        self._cancel_session_refresh()
        self._cancel_active_session_loop()
        self._cancel_start_session_refreshes()
        self._cancel_final_session_refreshes()
        self._cancel_dashboard_refresh_timer()
        self._pending_schedules.clear()
        if self._schedule_refresh_unsub is not None:
            self._schedule_refresh_unsub()
            self._schedule_refresh_unsub = None
        if self._schedule_refresh_task is not None:
            self._schedule_refresh_task.cancel()

        task = self._dashboard_refresh_task
        if task is not None and not task.done():
            task.cancel()
        session_task = self._session_refresh_task
        if session_task is not None and not session_task.done():
            session_task.cancel()

    @property
    def _is_stopping(self) -> bool:
        """Return True when the coordinator should avoid new background I/O."""
        return (
            self.monitoring_only
            or self._shutting_down
            or getattr(self.hass, "is_stopping", False) is True
        )

    def _start_background_reauth(self) -> None:
        """Start reauth for auth failures raised outside coordinator polling."""
        entry = self.config_entry
        if entry is None:
            _LOGGER.warning("Smappee background task failed authentication")
            return
        entry.async_start_reauth_if_available(self.hass)

    def _log_background_task_exception(self, task: asyncio.Task) -> None:
        """Consume and log unexpected background task exceptions."""
        if task.cancelled():
            return
        try:
            exc = task.exception()
        except asyncio.CancelledError:
            return
        if exc is None or isinstance(exc, ConfigEntryAuthFailed):
            return
        _LOGGER.warning("Smappee background task failed", exc_info=exc)

    # ---------- split sub-helpers ----------
    def _record_live_state_fields(self, obj: object, names: tuple[str, ...]) -> None:
        """Record confirmations on live objects; staging merges are excluded."""
        data: IntegrationData | None = self.data
        if data is None:
            return
        if obj is data.station:
            self._state_confirmations.record(None, names)
        elif isinstance(obj, ConnectorState):
            for uuid, connector in data.connectors.items():
                if obj is connector:
                    self._state_confirmations.record(uuid, names)
                    break

    def _set_if_changed(
        self, obj: object, attr: str, value: object, *, confirm: bool = True
    ) -> bool:
        """Apply a non-None value and return whether the field changed.

        On live state, confirm=True also protects an unchanged incoming value
        against older in-flight remote responses. Use confirm=False for derived
        or fallback values that do not independently confirm the field.
        Staging objects never record live confirmations.
        """
        if value is None:
            return False
        if confirm:
            self._record_live_state_fields(obj, (attr,))
        cur = getattr(obj, attr, None)
        if value != cur:
            setattr(obj, attr, value)
            return True
        return False


# Backwards-compatible public name used by older tests and platform code.
SmappeeCoordinator = SmappeeStationCoordinator
