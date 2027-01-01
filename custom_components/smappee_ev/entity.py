from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, TypeVar, override

from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr, update_coordinator

from .const import DOMAIN, MANUFACTURER, MQTT_REAL_POWER_FRESHNESS_TIMEOUT
from .coordinator import SmappeeCoordinator, SmappeeSiteCoordinator, SmappeeStationCoordinator
from .coordinators.freshness import MeasurementFreshness
from .device_hierarchy import connector_parent_device_id, connector_shares_station_device
from .helpers import (
    build_connector_id,
    connector_device_identity,
    make_device_info,
    make_unique_id,
    station_serial,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Coroutine

    from homeassistant.helpers.device_registry import DeviceInfo
    from homeassistant.helpers.entity import Entity
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

    from .api.device_handle import SmappeeDeviceHandle
    from .models.runtime_data import RuntimeData, SmappeeSiteRuntime
    from .models.state import ConnectorState

__all__ = [
    "register_site_entities",
    "SmappeeBaseEntity",
    "SmappeeSiteEntity",
    "SmappeeSitePowerEntity",
    "SmappeeStationEntity",
    "SmappeeStationRestEntity",
    "SmappeeLedEntity",
    "SmappeeConnectorEntity",
    "SmappeeConnectorRestEntity",
    "SmappeeConnectorMqttEntity",
]


def register_site_entities[T: Entity](
    runtime: RuntimeData,
    add: AddConfigEntryEntitiesCallback,
    factory: Callable[[int, SmappeeSiteRuntime], list[T]],
    initial: list[T],
) -> None:
    """Publish initial entities and only new IDs when a site gains hardware."""
    for sid, site in runtime.sites.items():
        initial.extend(factory(sid, site))
    known = {entity.unique_id for entity in initial}

    def discovered(sid: int, site: SmappeeSiteRuntime) -> None:
        added = [entity for entity in factory(sid, site) if entity.unique_id not in known]
        if added:
            add(added, False)
            known.update(entity.unique_id for entity in added)

    runtime.site_listeners.append(discovered)
    add(initial, False)


def _text_attr(obj: object, name: str) -> str | None:
    value = getattr(obj, name, None)
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, int):
        return str(value)
    return None


type SmappeeEntityCoordinator = SmappeeSiteCoordinator | SmappeeStationCoordinator
CoordinatorT = TypeVar("CoordinatorT", bound=SmappeeEntityCoordinator)
# Keep the runtime base explicit for CodeQL's import analysis (alert 119).
CoordinatorEntity = update_coordinator.CoordinatorEntity


def _utcnow() -> datetime:
    """Return timezone-aware UTC now for freshness checks."""
    return datetime.now(UTC)


class SmappeeBaseEntity(CoordinatorEntity[CoordinatorT]):
    """Common base providing station/connector id storage and device_info.

    Smappee EV keys nothing on the entity ID: restored values and coordinator
    listeners stay valid when it changes. A subclass that defines
    async_added_to_hass must also define async_entity_id_changed to have its ID
    changed in place; from Home Assistant 2027.11 the re-add fallback is gone.
    """

    _attr_has_entity_name = True
    _attr_attribution = f"Data provided by {MANUFACTURER}"
    _mqtt_field: str | None = None

    def __init__(
        self,
        coordinator: CoordinatorT,
        sid: int,
        station_uuid: str,
        unique_suffix: str = "entity",
        connector_uuid: str | None = None,
        connector_label: str | None = None,
        device_scope: str = "station",
    ) -> None:
        self._sid = sid
        self._station_uuid = station_uuid
        serial = station_serial(coordinator)
        if not serial or serial == "unknown":
            serial = _text_attr(coordinator, "gateway_serial") or "unknown"
        self._serial = serial
        self._connector_label = connector_label
        self._device_scope = device_scope
        self._connector_key = connector_uuid
        unique_suffix = unique_suffix or "entity"
        self._attr_unique_id = make_unique_id(
            sid,
            self._serial,
            station_uuid,
            connector_uuid,
            unique_suffix,
        )
        super().__init__(coordinator)

    @property
    def _measurement_available(self) -> bool | None:
        freshness = getattr(self.coordinator, "measurement_freshness", None)
        if self._mqtt_field is None or not isinstance(freshness, MeasurementFreshness):
            return None
        return freshness.is_fresh(self._mqtt_field, self._connector_key)

    @property
    def _measurement_received(self) -> datetime | None:
        """Return when this entity's MQTT measurement was last accepted."""
        freshness = getattr(self.coordinator, "measurement_freshness", None)
        if self._mqtt_field is None or not isinstance(freshness, MeasurementFreshness):
            return None
        return freshness.received.get((self._connector_key, self._mqtt_field))

    @property
    @override
    def device_info(self) -> DeviceInfo | dr.ChildDeviceInfo:
        station_client = getattr(self.coordinator, "station_client", None)
        site_name = _text_attr(self.coordinator, "site_name")
        gateway_serial = _text_attr(self.coordinator, "gateway_serial")
        gateway_type = _text_attr(self.coordinator, "gateway_type")
        control_sid = _text_attr(station_client, "service_location_id")
        station_name = _text_attr(self.coordinator, "station_name")
        station_model = _text_attr(self.coordinator, "station_model")
        charging_station_serial = _text_attr(station_client, "charging_station_serial")
        if self._device_scope == "station" and not any(
            (
                site_name,
                gateway_serial,
                gateway_type,
                control_sid and control_sid != str(self._sid),
                station_name,
                station_model,
                charging_station_serial,
            )
        ):
            if self._connector_label is None:
                return make_device_info(self._sid, self._serial, self._station_uuid)
            return make_device_info(
                self._sid,
                self._serial,
                self._station_uuid,
                connector_label=self._connector_label,
            )
        metadata: dict[str, Any] = {
            "site_name": site_name,
            "gateway_serial": gateway_serial,
            "gateway_type": gateway_type,
            "control_sid": control_sid,
            "charging_station_serial": charging_station_serial,
            "station_name": station_name,
            "station_model": station_model,
            "connector_key": self._connector_key,
        }
        info = make_device_info(
            self._sid,
            self._serial,
            self._station_uuid,
            connector_label=self._connector_label,
            scope=self._device_scope,
            **metadata,
        )
        if self._device_scope != "connector" or (
            self.platform is None or self.platform.config_entry is None
        ):
            # Without a platform (outside Home Assistant) there is no registry.
            return info
        identity = connector_device_identity(
            self._sid,
            self._serial,
            self._station_uuid,
            self._connector_label,
            control_sid=control_sid,
            charging_station_serial=charging_station_serial,
            station_name=station_name,
            connector_key=self._connector_key,
        )
        registry = dr.async_get(self.hass)
        entry_id = self.platform.config_entry.entry_id
        parent_device_id = connector_parent_device_id(
            registry, entry_id, identity.identifiers, identity.station_identifiers
        )
        if parent_device_id is not None:
            return dr.ChildDeviceInfo(
                identifiers=identity.identifiers,
                name=identity.name,
                parent_device_id=parent_device_id,
            )
        if connector_shares_station_device(
            registry, entry_id, identity.identifiers, identity.station_identifiers
        ):
            # Connector metadata would rename the station device.
            return make_device_info(
                self._sid, self._serial, self._station_uuid, scope="station", **metadata
            )
        return info

    @property
    def _coordinator_available(self) -> bool:
        """Return the base CoordinatorEntity availability state."""
        return super().available

    @override
    async def async_request_call[T](self, coro: Coroutine[Any, Any, T]) -> T:
        """Run an entity action; rejected credentials start reauthentication.

        Home Assistant only starts a reauth flow for ``ConfigEntryAuthFailed`` from
        setup or a coordinator update. From an entity action it would surface as an
        unexplained error, so start the flow here and report it in translated form.
        """
        try:
            return await super().async_request_call(coro)
        except ConfigEntryAuthFailed as err:
            if self.platform is not None and self.platform.config_entry is not None:
                self.platform.config_entry.async_start_reauth_if_available(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="reauth_required"
            ) from err

    @property
    def _dashboard_available(self) -> bool:
        """Controls must never appear usable in a cached monitoring runtime."""
        return getattr(self.coordinator, "monitoring_only", False) is not True


class SmappeeStationEntity(SmappeeBaseEntity[SmappeeCoordinator]):
    """Base for station-scope entities (no connector)."""

    def __init__(
        self,
        coordinator: SmappeeCoordinator,
        sid: int,
        station_uuid: str,
        unique_suffix: str = "entity",
        *,
        device_scope: str = "station",
    ) -> None:
        super().__init__(
            coordinator,
            sid,
            station_uuid,
            unique_suffix=unique_suffix,
            device_scope=device_scope,
        )


class SmappeeSiteEntity(SmappeeBaseEntity[CoordinatorT]):
    """Base for site-scope entities."""

    @property
    @override
    def available(self) -> bool:
        if getattr(self.coordinator, "monitoring_only", False) is True:
            last_rx = self.coordinator.last_real_power_rx
            return bool(
                self._coordinator_available
                and self.coordinator.mqtt_transport_connected
                and last_rx is not None
                and _utcnow() - last_rx <= MQTT_REAL_POWER_FRESHNESS_TIMEOUT
            )
        return super().available

    def __init__(
        self,
        coordinator: CoordinatorT,
        sid: int,
        unique_suffix: str = "entity",
    ) -> None:
        super().__init__(
            coordinator,
            sid,
            station_uuid=f"site-{sid}",
            unique_suffix=unique_suffix,
            device_scope="site",
        )


class SmappeeSitePowerEntity(SmappeeSiteEntity[CoordinatorT]):
    """Base for live site measurements backed by power MQTT data."""

    @property
    @override
    def available(self) -> bool:
        """Return False when site power MQTT data is missing or stale."""
        measured = self._measurement_available
        if measured is not None:
            return bool(
                self._coordinator_available
                and measured
                and (
                    not self.coordinator.monitoring_only
                    or self.coordinator.mqtt_transport_connected
                )
            )
        if not super().available:
            return False
        last_rx = getattr(self.coordinator, "last_real_power_rx", None)
        if not isinstance(last_rx, datetime):
            return False
        return _utcnow() - last_rx <= MQTT_REAL_POWER_FRESHNESS_TIMEOUT


class SmappeeStationRestEntity(SmappeeStationEntity):
    """Base for station-scope entities that depend on REST reachability."""

    @property
    @override
    def available(self) -> bool:
        """Return True when coordinator and station REST reachability are available."""
        if not self._dashboard_available or not super().available:
            return False
        data = getattr(self.coordinator, "data", None)
        if data is None:
            return False
        station = getattr(data, "station", None)
        if station is None:
            return False
        return bool(getattr(station, "api_available", True))


class SmappeeLedEntity(SmappeeStationRestEntity):
    """Base for LED entities attached to the charging station device."""

    def __init__(
        self,
        coordinator: SmappeeCoordinator,
        sid: int,
        station_uuid: str,
        unique_suffix: str,
    ) -> None:
        super().__init__(
            coordinator,
            sid,
            station_uuid,
            unique_suffix=unique_suffix,
            device_scope="station",
        )


class SmappeeConnectorEntity(SmappeeBaseEntity[SmappeeCoordinator]):
    """Base for connector-scope entities."""

    def __init__(
        self,
        coordinator: SmappeeCoordinator,
        api: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        connector_uuid: str,
        unique_suffix: str,
    ) -> None:
        self._connector_uuid = connector_uuid
        self._api = api
        connector_label = build_connector_id(api, connector_uuid)
        super().__init__(
            coordinator,
            sid,
            station_uuid,
            unique_suffix=unique_suffix,
            connector_uuid=connector_uuid,
            connector_label=connector_label,
            device_scope="connector",
        )

    # Convenience accessors
    @property
    def connector_uuid(self) -> str:
        return self._connector_uuid

    @property
    @override
    def available(self) -> bool:
        """Return True when coordinator and connector REST reachability are available."""
        return self._rest_available

    @property
    def _rest_available(self) -> bool:
        """Return True when the connector's REST/Dashboard state can be trusted."""
        if not self._dashboard_available or not super().available:
            return False
        conn = self._conn_state
        if conn is None:
            return False
        return bool(getattr(conn, "api_available", True))

    @property
    def _conn_state(self) -> ConnectorState | None:
        data = getattr(self.coordinator, "data", None)
        if not data:
            return None
        return (getattr(data, "connectors", None) or {}).get(self._connector_uuid)


class SmappeeConnectorRestEntity(SmappeeConnectorEntity):
    """Explicit base for connector entities that require REST/Dashboard reachability."""


class SmappeeConnectorMqttEntity(SmappeeConnectorEntity):
    """Base for connector entities whose values are primarily MQTT-backed."""

    _mqtt_field = "charger_state"

    @property
    @override
    def available(self) -> bool:
        """Return True when coordinator data exists and MQTT is not known down."""
        if not self._coordinator_available:
            return False
        measured = self._measurement_available
        if (
            self._mqtt_field == "charger_state"
            and getattr(self.coordinator, "monitoring_only", False) is not True
        ):
            # Normal mode also refreshes charging state through REST. Preserve
            # that fallback; cached monitoring must rely on actual MQTT state.
            measured = None
        if measured is not None and not measured:
            return False
        if getattr(self.coordinator, "monitoring_only", False) is True and measured is None:
            last_rx = self.coordinator.last_connector_rx.get(self.connector_uuid)
            if (
                not self.coordinator.mqtt_transport_connected
                or last_rx is None
                or _utcnow() - last_rx > MQTT_REAL_POWER_FRESHNESS_TIMEOUT
            ):
                return False
        if (
            getattr(self.coordinator, "monitoring_only", False) is True
            and not self.coordinator.mqtt_transport_connected
        ):
            return False
        conn = self._conn_state
        if conn is None:
            return False
        data = getattr(self.coordinator, "data", None)
        station = getattr(data, "station", None) if data else None
        mqtt_connected = getattr(station, "mqtt_connected", None)
        return mqtt_connected is not False
