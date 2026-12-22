from __future__ import annotations

from typing import override

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api.device_handle import SmappeeDeviceHandle
from .coordinator import SmappeeCoordinator, SmappeeSiteCoordinator
from .coordinators.status import STATUS_SUBSYSTEMS, SmappeeStatusCoordinator
from .entity import SmappeeConnectorEntity, SmappeeSiteEntity
from .helpers import station_serial
from .models.runtime_data import SmappeeEvConfigEntry

PARALLEL_UPDATES = 0


def _station_serial(coord: SmappeeCoordinator) -> str:
    return station_serial(coord)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: SmappeeEvConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    runtime = config_entry.runtime_data

    entities: list[BinarySensorEntity] = []

    if (status_coordinator := runtime.status_coordinator) is not None:
        subsystems = set(STATUS_SUBSYSTEMS)
        if status_coordinator.data is not None:
            subsystems.update(status_coordinator.data.subsystems)
        entities.extend(
            SmappeeServiceStatusSensor(status_coordinator, subsystem)
            for subsystem in sorted(subsystems)
        )

        @callback
        def add_new_subsystems() -> None:
            new_subsystems = (
                set(status_coordinator.data.subsystems) - subsystems
                if status_coordinator.data is not None
                else set()
            )
            subsystems.update(new_subsystems)
            if new_subsystems:
                async_add_entities(
                    SmappeeServiceStatusSensor(status_coordinator, subsystem)
                    for subsystem in sorted(new_subsystems)
                )

        config_entry.async_on_unload(status_coordinator.async_add_listener(add_new_subsystems))

    for sid, site in (runtime.sites or {}).items():
        sid_int = int(sid)
        coord: SmappeeSiteCoordinator | SmappeeCoordinator | None = site.site_coordinator
        if coord is None:
            first_bucket = next(iter(site.stations.values()), None)
            coord = first_bucket.station_coordinator if first_bucket else None
        if coord is not None:
            entities.append(SmappeeMqttConnectivity(coord, sid_int))
        for station_uuid, bucket in site.stations.items():
            station = bucket.station_coordinator
            if station is None:
                continue
            for uuid, connector in bucket.connectors.items():
                entities.extend(
                    SmappeeSchedulesEnabled(
                        station,
                        connector.connector_client,
                        sid_int,
                        station_uuid,
                        uuid,
                        smart=smart,
                    )
                    for smart in (False, True)
                )
                entities.append(
                    SmappeeConnectorConnectivity(
                        station, connector.connector_client, sid_int, station_uuid, uuid
                    )
                )

    async_add_entities(entities, False)


_SUBSYSTEM_LABELS: dict[str, str] = {
    "website": "Website",
    "dashboard": "Dashboard",
    "android": "Android app",
    "ios": "iOS app",
    "api": "API",
    "cloud": "Cloud",
    "livedata": "Live data",
    "historical": "Historical data",
    "evline": "Smappee EV Line",
    "evline-ocpp": "Smappee EV Line OCPP",
    "evline-csms": "Smappee EV Line CSMS",
    "global": "Global",
}


class SmappeeServiceStatusSensor(CoordinatorEntity[SmappeeStatusCoordinator], BinarySensorEntity):
    """Binary sensor per Smappee service subsystem: off=ok, on=problem."""

    _attr_has_entity_name = True
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "service_status"

    def __init__(self, coordinator: SmappeeStatusCoordinator, subsystem: str) -> None:
        super().__init__(coordinator)
        self._subsystem = subsystem
        self._attr_unique_id = f"{coordinator.unique_id_prefix}:{subsystem}"
        label = _SUBSYSTEM_LABELS.get(subsystem, subsystem)
        self._attr_translation_placeholders = {"subsystem": label}
        self._attr_device_info = coordinator.device_info

    @property
    @override
    def is_on(self) -> bool | None:
        data = self.coordinator.data
        status = data.subsystems.get(self._subsystem) if data else None
        return None if status is None else status != "ok"


class SmappeeSchedulesEnabled(SmappeeConnectorEntity, BinarySensorEntity):
    """The Dashboard group flag is independent of each schedule and the current mode."""

    def __init__(
        self,
        coordinator: SmappeeCoordinator,
        api: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        uuid: str,
        *,
        smart: bool,
    ) -> None:
        self._smart = smart
        key = "smart_charging_schedules_enabled" if smart else "standard_charging_schedules_enabled"
        self._attr_translation_key = key
        super().__init__(
            coordinator, api, sid, station_uuid, uuid, unique_suffix=f"binary_sensor:{key}"
        )

    @property
    @override
    def is_on(self) -> bool | None:
        st = self._conn_state
        if st is None:
            return None
        return st.smart_schedules_enabled if self._smart else st.standard_schedules_enabled


class SmappeeMqttConnectivity(SmappeeSiteEntity, BinarySensorEntity):
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "mqtt_connected"

    @property
    @override
    def available(self) -> bool:
        return self._coordinator_available

    def __init__(
        self,
        coordinator: SmappeeSiteCoordinator | SmappeeCoordinator,
        sid: int,
        api_client: object | None = None,
        station_uuid: str | None = None,
    ) -> None:
        SmappeeSiteEntity.__init__(
            self,
            coordinator,
            sid,
            unique_suffix="mqtt_connected",
        )
        if station_uuid is not None:
            self._station_uuid = station_uuid
        self.api_client = api_client

    @property
    @override
    def is_on(self) -> bool:
        data = self.coordinator.data if self.coordinator.data else None
        site = getattr(data, "site", None) or getattr(data, "station", None)
        return bool(getattr(site, "mqtt_connected", False))

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object]:
        return {
            "service_location_id": self._sid,
            "station_serial": self._serial,
            "station_uuid": self._station_uuid,
            "gateway_serial": getattr(self.coordinator, "gateway_serial", None),
            "site_uuid": getattr(self.coordinator, "site_uuid", None),
        }


class SmappeeConnectorConnectivity(SmappeeConnectorEntity, BinarySensorEntity):
    """Per-connector online/offline state reported by Smappee (#339).

    The value comes from the connector ``connectionStatus`` the coordinator
    already receives over MQTT (``/state`` topic), with the Dashboard
    car-charger payload as a set-if-empty fallback, so this adds no extra
    API calls. Unknown until Smappee first reports a status, so a station
    that has never reported is never shown as offline. Availability only
    follows the coordinator: an offline station must read as off, not
    unavailable.
    """

    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "connector_connected"

    def __init__(
        self,
        coordinator: SmappeeCoordinator,
        api: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        connector_uuid: str,
    ) -> None:
        SmappeeConnectorEntity.__init__(
            self,
            coordinator,
            api,
            sid,
            station_uuid,
            connector_uuid,
            unique_suffix="binary_sensor:connector_connected",
        )
        self.api_client = api

    @property
    @override
    def available(self) -> bool:
        return self._coordinator_available

    @property
    @override
    def is_on(self) -> bool | None:
        conn = self._conn_state
        status = getattr(conn, "connection_status", None) if conn else None
        if not status:
            return None
        normalized = str(status).strip().upper()
        if normalized == "CONNECTED":
            return True
        if normalized == "DISCONNECTED":
            return False
        return None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        conn = self._conn_state
        if conn is None:
            return None
        last_rx = getattr(self.coordinator, "last_connector_rx", {}).get(self.connector_uuid)
        return {
            "connection_status": getattr(conn, "connection_status", None),
            "configuration_errors": list(getattr(conn, "configuration_errors", None) or []),
            "last_telemetry": last_rx.isoformat() if last_rx is not None else None,
        }
