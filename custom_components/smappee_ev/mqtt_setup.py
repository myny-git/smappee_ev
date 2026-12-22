"""MQTT runtime wiring for Smappee EV setup."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
import logging
import time

from homeassistant.core import HomeAssistant

from .api.discovery import MqttChannelSpec
from .api.mqtt_gateway import SmappeeMqtt, redact_mqtt_topic
from .const import MQTT_HEARTBEAT_TOPIC_SUFFIX, MQTT_RESYNC_MAX_PASSES, MQTT_RESYNC_MIN_INTERVAL
from .coordinator import SmappeeSiteCoordinator, SmappeeStationCoordinator
from .helpers import led_update_brightness
from .models.mqtt_diagnostics import (
    LedUpdateDiagnostic,
    MqttRouteDiagnosticTarget,
    MqttRoutingDiagnostics,
)
from .models.runtime_data import MqttRuntimeValue, SmappeeStationRuntime
from .models.state import MqttPayload
from .mqtt_specs import group_mqtt_specs_by_credentials

_LOGGER = logging.getLogger(__name__)

MqttRouteTarget = SmappeeSiteCoordinator | SmappeeStationCoordinator

_SITE_MEASUREMENT_ROLES = frozenset({"grid", "production", "storage", "submeter"})
_SITE_AGGREGATE_ROLES = frozenset({"consumption", "production_total", "always_on"})
_POWER_MEASUREMENT_FIELDS = frozenset(
    {
        "grid_power_total",
        "pv_power_total",
        "house_consumption_power",
        "always_on_power",
        "storage_power_total",
        "power_total",
    }
)


@dataclass
class MqttFreshnessState:
    """Own shared transport/heartbeat state; coordinators own accepted telemetry."""

    clients_connected: dict[int, bool] = field(default_factory=dict)
    last_heartbeat_rx: datetime | None = None

    @property
    def mqtt_transport_connected(self) -> bool:
        """Report healthy only when every configured client is connected."""
        return bool(self.clients_connected) and all(self.clients_connected.values())

    def record_connection(self, client_index: int, up: bool) -> bool:
        """Record one client's state and return whether aggregate state changed."""
        previous = self.mqtt_transport_connected
        self.clients_connected[client_index] = up
        return previous != self.mqtt_transport_connected

    def record_message(self, topic: str, *, now: datetime | None = None) -> None:
        """Record only heartbeats; a routed target records its own telemetry clocks."""
        if topic.endswith(MQTT_HEARTBEAT_TOPIC_SUFFIX):
            self.last_heartbeat_rx = now if now is not None else datetime.now(UTC)


def _led_update_info(payload: MqttPayload, now: float) -> LedUpdateDiagnostic:
    """Record the last LED update without retaining identifiers or the raw payload."""
    props = payload.get("configurationPropertyValues")
    count = len(props) if isinstance(props, list) else None
    found, brightness = led_update_brightness(props)
    return LedUpdateDiagnostic(
        received_at=now,
        device_uuid_present=bool(payload.get("deviceUUID")),
        device_id_present=bool(payload.get("deviceId")),
        configuration_property_count=count,
        brightness_property_present=found,
        brightness=brightness,
    )


def _diagnostic_targets(
    targets: list[MqttRouteTarget],
    site_coordinator: SmappeeSiteCoordinator | None,
    stations: dict[str, SmappeeStationRuntime],
) -> list[MqttRouteDiagnosticTarget]:
    """Describe route targets without retaining coordinator objects."""
    station_keys_by_id = {
        id(bucket.station_coordinator): station_key
        for station_key, bucket in stations.items()
        if bucket.station_coordinator is not None
    }
    described: list[MqttRouteDiagnosticTarget] = []
    for target in targets:
        target_id = id(target)
        station_key = station_keys_by_id.get(target_id)
        described.append(
            MqttRouteDiagnosticTarget(
                target_type="site" if target is site_coordinator else "station",
                coordinator_id=target_id,
                station_key=station_key,
            )
        )
    return described


def _diagnostic_control_location_ids(
    stations: dict[str, SmappeeStationRuntime],
) -> tuple[int, ...]:
    """Return control ids when available on complete or partial runtime buckets."""
    control_ids: set[int] = set()
    for bucket in stations.values():
        control_id = getattr(bucket, "control_location_id", None)
        if isinstance(control_id, int):
            control_ids.add(control_id)
    return tuple(sorted(control_ids))


def _station_targets_for_power_spec(
    spec: MqttChannelSpec,
    stations: dict[str, SmappeeStationRuntime],
) -> list[SmappeeStationCoordinator]:
    """Return only stations whose finalized power mapping owns the topic."""
    targets: list[SmappeeStationCoordinator] = []
    for bucket in stations.values():
        coord = bucket.station_coordinator
        if coord is None:
            continue
        topic_maps = getattr(coord, "_power_index_maps_by_topic", None)
        if isinstance(topic_maps, dict):
            topic_map = topic_maps.get(spec.topic)
            if isinstance(topic_map, dict) and topic_map.get("cars"):
                targets.append(coord)
    if targets:
        return targets

    return [
        bucket.station_coordinator
        for bucket in stations.values()
        if bucket.station_coordinator is not None
        and getattr(bucket, "control_location_id", None) == spec.service_location_id
    ]


def _build_mqtt_routes(
    mqtt_specs: list[MqttChannelSpec] | None,
    site_coordinator: SmappeeSiteCoordinator | None,
    stations: dict[str, SmappeeStationRuntime],
) -> dict[str, list[MqttRouteTarget]]:
    """Build explicit MQTT topic routes for site and station coordinators."""
    routes: dict[str, list[MqttRouteTarget]] = {}
    for spec in mqtt_specs or []:
        if spec.role in _SITE_MEASUREMENT_ROLES:
            if site_coordinator is not None:
                routes.setdefault(spec.topic, []).append(site_coordinator)
            continue
        if spec.role in _SITE_AGGREGATE_ROLES:
            if (
                site_coordinator is not None
                and spec.service_location_id == site_coordinator.site_location_id
            ):
                routes.setdefault(spec.topic, []).append(site_coordinator)
            continue
        if spec.role == "car_charger":
            for coord in _station_targets_for_power_spec(spec, stations):
                routes.setdefault(spec.topic, []).append(coord)

    deduped_routes: dict[str, list[MqttRouteTarget]] = {}
    for topic, targets in routes.items():
        seen: set[int] = set()
        deduped_targets: list[MqttRouteTarget] = []
        for target in targets:
            target_id = id(target)
            if target_id in seen:
                continue
            seen.add(target_id)
            deduped_targets.append(target)
        deduped_routes[topic] = deduped_targets
    return deduped_routes


def _topic_device_id(topic: str) -> str | None:
    """Return the device identifier embedded in a wildcard MQTT topic."""
    marker = "/devices/"
    if marker not in topic:
        return None
    value = topic.split(marker, 1)[1].split("/", 1)[0]
    if not value or value.casefold() == "updated":
        return None
    return value


def _topic_station_serial(topic: str) -> str | None:
    """Return the station serial embedded in a station-properties topic."""
    marker = "/acchargingstation/v1/"
    if marker not in topic:
        return None
    value = topic.split(marker, 1)[1].split("/", 1)[0]
    return value or None


def _led_update_targets(
    payload: MqttPayload, stations: dict[str, SmappeeStationRuntime]
) -> list[MqttRouteTarget]:
    """Deliver a controller update to exactly one known station or leave it unrouted."""
    identifier = payload.get("deviceUUID") or payload.get("deviceId")
    if isinstance(identifier, bool) or not isinstance(identifier, str | int):
        return []
    value = str(identifier).strip()
    if not value:
        return []
    owners = [
        station.station_coordinator
        for station in stations.values()
        if any(
            value in {key, led.led_device_id, led.led_device_uuid}
            for key, led in station.led_devices.items()
        )
    ]
    if len(owners) != 1 or owners[0] is None:
        return []
    return [owners[0]]


def _dynamic_mqtt_targets(
    topic: str,
    payload: MqttPayload,
    site_coordinator: SmappeeSiteCoordinator | None,
    stations: dict[str, SmappeeStationRuntime],
    *,
    legacy_power: bool,
) -> list[MqttRouteTarget]:
    """Resolve wildcard device topics to only their owning coordinator."""
    if "/etc/led/acledcontroller/" in topic and topic.endswith("/devices/updated"):
        return _led_update_targets(payload, stations)
    if topic.endswith("/power") and legacy_power:
        targets: list[MqttRouteTarget] = []
        if site_coordinator is not None:
            targets.append(site_coordinator)
        targets.extend(
            bucket.station_coordinator
            for bucket in stations.values()
            if bucket.station_coordinator is not None
        )
        return targets

    device_id = _topic_device_id(topic)
    payload_device_id = payload.get("deviceUUID")
    if device_id is None and payload_device_id is not None:
        device_id = str(payload_device_id)
    station_serial = _topic_station_serial(topic)

    targets = []
    for bucket in stations.values():
        coord = bucket.station_coordinator
        if coord is None:
            continue
        if device_id is not None:
            if device_id in bucket.connectors:
                targets.append(coord)
                continue
            if any(
                device_id in {led_key, led.led_device_id, led.led_device_uuid}
                for led_key, led in bucket.led_devices.items()
            ):
                targets.append(coord)
                continue
        if station_serial is not None and station_serial == bucket.charging_station_serial:
            targets.append(coord)
    return targets


def _mqtt_runtime_value(mqtt_clients: list[SmappeeMqtt]) -> MqttRuntimeValue:
    """Return a backwards-compatible MQTT runtime value."""
    if not mqtt_clients:
        return None
    if len(mqtt_clients) == 1:
        return mqtt_clients[0]
    return mqtt_clients


def _build_mqtt_clients(
    *,
    suuid: str | None,
    serial_str: str,
    sid: int | str,
    client_id_prefix: str,
    on_properties: Callable[[str, MqttPayload], None],
    on_connection_change: Callable[[bool], None] | None,
    mqtt_specs: list[MqttChannelSpec] | None,
    on_connection_change_factory: Callable[[int], Callable[[bool], None]] | None = None,
    tracking_serials: dict[str, str] | None = None,
) -> list[SmappeeMqtt]:
    """Create one or more MQTT clients for a site based on credential sets."""
    if mqtt_specs is None:
        return [
            SmappeeMqtt(
                service_location_uuid=suuid,
                tracking_serials=tracking_serials,
                client_id=f"{client_id_prefix}-{sid}",
                serial_number=serial_str,
                on_properties=on_properties,
                service_location_id=sid,
                on_connection_change=(
                    on_connection_change_factory(0)
                    if on_connection_change_factory is not None
                    else on_connection_change
                ),
            )
        ]

    spec_groups = group_mqtt_specs_by_credentials(suuid, mqtt_specs)
    mqtt_clients: list[SmappeeMqtt] = []
    for index, (specs, service_location_uuids, service_location_ids_by_uuid) in enumerate(
        spec_groups, start=1
    ):
        mqtt_clients.append(
            SmappeeMqtt(
                service_location_uuid=service_location_uuids[0]
                if service_location_uuids
                else suuid,
                service_location_uuids=service_location_uuids,
                service_location_ids_by_uuid=service_location_ids_by_uuid,
                client_id=f"{client_id_prefix}-{sid}"
                if len(spec_groups) == 1
                else f"{client_id_prefix}-{sid}-{index}",
                serial_number=serial_str,
                on_properties=on_properties,
                service_location_id=sid,
                on_connection_change=(
                    on_connection_change_factory(index - 1)
                    if on_connection_change_factory is not None
                    else on_connection_change
                ),
                mqtt_specs=specs,
                tracking_serials=tracking_serials,
            )
        )
    return mqtt_clients


def _log_mqtt_subscriptions(
    sid: int | str,
    suuid: str | None,
    mqtt_specs: list[MqttChannelSpec] | None,
) -> None:
    """Log MQTT subscriptions without leaking credentials."""
    seen_topics: set[str] = set()
    for spec in mqtt_specs or []:
        if spec.topic in seen_topics:
            continue
        seen_topics.add(spec.topic)
        _LOGGER.debug(
            "Smappee MQTT subscription: sid=%s topic=%s username_present=%s source=highlevel",
            spec.service_location_id,
            redact_mqtt_topic(spec.topic),
            bool(spec.username),
        )
    if suuid and not mqtt_specs:
        _LOGGER.debug(
            "Smappee MQTT subscription: sid=%s topic=%s username_present=True source=legacy",
            sid,
            redact_mqtt_topic(f"servicelocation/{suuid}/power"),
        )


def _handle_mqtt_refresh_done(
    refresh_tasks: dict[int, asyncio.Task], done_task: asyncio.Task, key: int
) -> None:
    """Drop a finished MQTT fallback refresh task and consume its exception."""
    if refresh_tasks.get(key) is done_task:
        refresh_tasks.pop(key)
    if done_task.cancelled():
        return
    try:
        exc = done_task.exception()
    except asyncio.CancelledError:
        return
    if exc is not None:
        _LOGGER.debug("MQTT fallback refresh failed: %s", exc)


def _handle_mqtt_connection_change(
    up: bool,
    site_coordinator: SmappeeSiteCoordinator | None,
    stations: dict[str, SmappeeStationRuntime],
    update_interval: int,
    schedule_refresh: Callable[[SmappeeStationCoordinator], None],
) -> None:
    """Apply MQTT connection state to site and station coordinators."""
    if site_coordinator is not None:
        site_coordinator.apply_mqtt_connection_change(up)
    for bucket in stations.values():
        coord = bucket.station_coordinator
        if coord:
            if coord._shutting_down or coord.hass.is_stopping:
                continue
            previous = coord._mqtt_connection_up
            coord._mqtt_connection_up = up
            if coord.update_interval is None and not coord.monitoring_only:
                object.__setattr__(coord, "update_interval", timedelta(seconds=update_interval))
            coord.apply_mqtt_connection_change(up)
            # HA can start the refresh eagerly; publish the transport state
            # before it captures the previous snapshot for the REST merge.
            # Initial connection needs no extra poll. A return from an outage
            # does: configuration changes are not necessarily replayed by MQTT.
            if not coord.monitoring_only and previous != up and (not up or previous is False):
                schedule_refresh(coord)


def setup_mqtt(  # noqa: C901 - setup keeps callback state in one closure
    hass: HomeAssistant,
    suuid: str | None,
    serial_str: str,
    sid: int | str,
    stations: dict[str, SmappeeStationRuntime],
    client_id_prefix: str,
    update_interval: int,
    mqtt_specs: list[MqttChannelSpec] | None = None,
    site_coordinator: SmappeeSiteCoordinator | None = None,
    background_tasks: set[asyncio.Task] | None = None,
    start_clients: bool = True,
    tracking_serials: dict[str, str] | None = None,
) -> MqttRuntimeValue:
    if not suuid and not mqtt_specs:
        _LOGGER.warning("No serviceLocationUuid for %s; MQTT disabled for this site", sid)
        return None

    freshness = MqttFreshnessState()
    routing_diagnostics = MqttRoutingDiagnostics(
        site_location_id=sid,
        control_location_ids=_diagnostic_control_location_ids(stations),
        site_coordinator_id=id(site_coordinator) if site_coordinator is not None else None,
        station_coordinator_ids={
            station_key: id(bucket.station_coordinator)
            for station_key, bucket in stations.items()
            if bucket.station_coordinator is not None
        },
    )

    def _sync_freshness() -> None:
        # Payloads change neither transport connectivity nor the heartbeat time.
        # Synchronize these compatibility attributes only at their source events.
        if site_coordinator is not None:
            site_coordinator.mqtt_transport_connected = freshness.mqtt_transport_connected
            site_coordinator.last_heartbeat_rx = freshness.last_heartbeat_rx
        for bucket in stations.values():
            coord = bucket.station_coordinator
            if coord is None:
                continue
            coord.mqtt_transport_connected = freshness.mqtt_transport_connected
            coord.last_heartbeat_rx = freshness.last_heartbeat_rx

    def _on_props(topic: str, payload: MqttPayload) -> None:
        now = time.time()
        routing_diagnostics.messages_received += 1
        routing_diagnostics.messages_received_by_topic[topic] = (
            routing_diagnostics.messages_received_by_topic.get(topic, 0) + 1
        )
        routing_diagnostics.last_message_rx = now
        if topic.endswith(MQTT_HEARTBEAT_TOPIC_SUFFIX):
            routing_diagnostics.heartbeat_messages += 1
            freshness.record_message(topic)
            _sync_freshness()
            return
        targets = mqtt_routes.get(topic)
        if targets is None:
            targets = _dynamic_mqtt_targets(
                topic,
                payload,
                site_coordinator,
                stations,
                legacy_power=not mqtt_specs,
            )
        routing_diagnostics.observed_routes[topic] = _diagnostic_targets(
            targets, site_coordinator, stations
        )
        if "/etc/led/acledcontroller/" in topic and topic.endswith("/devices/updated"):
            routing_diagnostics.led_updates[topic] = _led_update_info(payload, now)
        if targets:
            routing_diagnostics.routed_messages += 1
            routing_diagnostics.target_deliveries += len(targets)
            routing_diagnostics.last_routed_rx = now
        else:
            routing_diagnostics.unrouted_messages += 1
            routing_diagnostics.last_unrouted_rx = now
        for coord in targets:
            if coord:
                try:
                    result = coord.apply_mqtt_properties(topic, payload)
                    now_utc = datetime.now(UTC)
                    all_fields = result.site_fields.union(*result.connector_fields.values())
                    valid_power = bool(all_fields & _POWER_MEASUREMENT_FIELDS)
                    # Any accepted charger measurement proves MQTT telemetry is
                    # live; individual fields retain their own freshness clocks.
                    valid_charger = coord is not site_coordinator and bool(all_fields)
                    if coord is site_coordinator and valid_power:
                        coord.last_real_power_rx = now_utc
                    elif coord is not site_coordinator:
                        if valid_charger:
                            coord.last_valid_charger_telemetry_rx = now_utc
                        if valid_power:
                            coord.last_real_power_rx = now_utc
                        if isinstance(coord, SmappeeStationCoordinator):
                            for uuid, accepted_fields in result.connector_fields.items():
                                if accepted_fields:
                                    coord.last_connector_rx[uuid] = now_utc
                except Exception:
                    routing_diagnostics.delivery_failures += 1
                    _LOGGER.exception(
                        "Failed to apply MQTT properties from %s", redact_mqtt_topic(topic)
                    )

    refresh_tasks: dict[int, asyncio.Task] = {}

    resync_started: dict[tuple[int, bool | None], float] = {}

    async def _refresh_until_synced(coord: SmappeeStationCoordinator) -> None:
        # async_refresh waits for HA's coordinator lock, unlike a debounced
        # request which can be absorbed by a poll already in flight. The force
        # flag is consumed at the START of a REST poll. A later connection edge
        # sets it again, coalescing edges into one fresh follow-up poll.
        # The pass limit keeps a flag that is never consumed from spinning here;
        # the coordinator's regular tick then performs the pending read.
        for _ in range(MQTT_RESYNC_MAX_PASSES):
            if not coord._force_smartdevice_refresh or coord._is_stopping:
                return
            await coord.async_refresh()

    def _schedule_refresh(coord: SmappeeStationCoordinator) -> None:
        if coord._is_stopping:
            return
        # The forced read always happens: now, or at the next regular tick.
        coord._force_smartdevice_refresh = True
        task_key = id(coord)
        existing = refresh_tasks.get(task_key)
        if existing is not None and not existing.done():
            return
        # One immediate read per direction and interval: a normal outage reads
        # when MQTT drops and again when it returns, but a flapping broker
        # cannot turn into a REST request per flap.
        edge = (task_key, coord._mqtt_connection_up)
        now = time.monotonic()
        if now - resync_started.get(edge, float("-inf")) < MQTT_RESYNC_MIN_INTERVAL:
            return
        resync_started[edge] = now

        task: asyncio.Task[None] = hass.async_create_task(_refresh_until_synced(coord))
        refresh_tasks[task_key] = task
        if background_tasks is not None:
            background_tasks.add(task)
        task.add_done_callback(
            lambda done_task: _handle_mqtt_refresh_done(refresh_tasks, done_task, task_key)
        )
        if background_tasks is not None:
            task.add_done_callback(background_tasks.discard)

    def _connection_callback(client_index: int) -> Callable[[bool], None]:
        def _on_conn(up: bool) -> None:
            aggregate_changed = freshness.record_connection(client_index, up)
            _sync_freshness()
            if aggregate_changed:
                _handle_mqtt_connection_change(
                    freshness.mqtt_transport_connected,
                    site_coordinator,
                    stations,
                    update_interval,
                    _schedule_refresh,
                )

        return _on_conn

    mqtt_routes = _build_mqtt_routes(mqtt_specs, site_coordinator, stations)
    routing_diagnostics.configured_routes = {
        topic: _diagnostic_targets(targets, site_coordinator, stations)
        for topic, targets in mqtt_routes.items()
    }

    mqtt_clients = _build_mqtt_clients(
        suuid=suuid,
        serial_str=serial_str,
        sid=sid,
        client_id_prefix=client_id_prefix,
        on_properties=_on_props,
        on_connection_change=None,
        mqtt_specs=mqtt_specs,
        on_connection_change_factory=_connection_callback,
        tracking_serials=tracking_serials,
    )
    freshness.clients_connected.update(dict.fromkeys(range(len(mqtt_clients)), False))
    routing_diagnostics.client_count = len(mqtt_clients)
    for mqtt_client in mqtt_clients:
        mqtt_client._routing_diagnostics = routing_diagnostics
    _sync_freshness()
    # MQTT starts disconnected. Keep the REST safety net active from the outset,
    # without scheduling a redundant refresh after the required first refresh.
    for bucket in stations.values():
        coord = bucket.station_coordinator
        if coord is None:
            continue
        if coord.update_interval is None and not coord.monitoring_only:
            object.__setattr__(coord, "update_interval", timedelta(seconds=update_interval))
    mqtt_runtime = _mqtt_runtime_value(mqtt_clients)
    if start_clients:
        start_mqtt_clients(hass, mqtt_runtime)

    _log_mqtt_subscriptions(sid, suuid, mqtt_specs)
    return mqtt_runtime


def start_mqtt_clients(hass: HomeAssistant, value: MqttRuntimeValue) -> None:
    """Start prepared MQTT clients after topology commit."""
    for mqtt_client in iter_mqtt_clients(value):
        diagnostics = getattr(mqtt_client, "_routing_diagnostics", None)
        if isinstance(diagnostics, MqttRoutingDiagnostics):
            diagnostics.started = True
        mqtt_client.track_start_task(hass.async_create_task(mqtt_client.start()))


def mqtt_routing_diagnostics(value: MqttRuntimeValue) -> list[MqttRoutingDiagnostics]:
    """Return distinct routing diagnostic states attached to MQTT clients."""
    states: list[MqttRoutingDiagnostics] = []
    seen: set[int] = set()
    for mqtt in iter_mqtt_clients(value):
        state = getattr(mqtt, "_routing_diagnostics", None)
        if not isinstance(state, MqttRoutingDiagnostics) or id(state) in seen:
            continue
        seen.add(id(state))
        states.append(state)
    return states


def iter_mqtt_clients(value: MqttRuntimeValue) -> list[SmappeeMqtt]:
    """Return MQTT clients from single-client or grouped-client runtime values."""
    if isinstance(value, list):
        return list(value)
    return [value] if value is not None else []


def _mqtt_client_count(mqtt_by_site: dict[int, MqttRuntimeValue]) -> int:
    """Return the total number of MQTT clients across all sites."""
    return sum(len(iter_mqtt_clients(mqtt)) for mqtt in mqtt_by_site.values())
