"""Sensor platform for the Smappee EV integration."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
import logging
from typing import Any, Protocol, override

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorEntityStateAttribute,
    SensorExtraStoredData,
    SensorStateClass,
)
from homeassistant.const import (
    EntityCategory,
    UnitOfElectricCurrent,
    UnitOfElectricPotential,
    UnitOfEnergy,
    UnitOfPower,
    UnitOfReactivePower,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .api.device_handle import SmappeeDeviceHandle
from .coordinator import SmappeeCoordinator, SmappeeSiteCoordinator
from .coordinators.session_tracking import SESSION_EXPLICIT_MIN_REFRESH_INTERVAL
from .coordinators.status import SmappeeStatusCoordinator
from .coordinators.submeters import MeterReading, Submeter
from .entity import (
    SmappeeConnectorEntity,
    SmappeeConnectorMqttEntity,
    SmappeeSiteEntity,
    SmappeeSitePowerEntity,
    register_site_entities,
)
from .helpers import (
    NO_RESET_EVIDENCE,
    ResetEvidence,
    charging_session_phase,
    format_as_hms,
    next_total_increasing,
    safe_sum,
)
from .models.runtime_data import RuntimeMode, SmappeeEvConfigEntry, SmappeeSiteRuntime
from .models.state import (
    ChargingSchedule,
    ConnectorState,
    IntegrationData,
    SiteData,
    SiteState,
    StationState,
)

_LOGGER = logging.getLogger(__name__)

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: SmappeeEvConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    # Access runtime data directly (preferred over hass.data lookups)
    runtime = config_entry.runtime_data

    entities: list[SensorEntity] = [SmappeeConnectionModeSensor(config_entry)]

    if runtime.status_coordinator is not None:
        entities.append(SmappeeActiveIncidentsSensor(runtime.status_coordinator))

    register_site_entities(runtime, async_add_entities, _site_entities, entities)


def _site_entities(sid: int, site: SmappeeSiteRuntime) -> list[SensorEntity]:
    entities: list[SensorEntity] = []
    sid_int = int(sid)
    site_coord: SmappeeSiteCoordinator | SmappeeCoordinator | None = site.site_coordinator
    if site_coord is None:
        first_bucket = next(iter(site.stations.values()), None)
        site_coord = first_bucket.station_coordinator if first_bucket else None
    if site_coord is not None:
        entities.extend(
            SiteMeasurementSensor(site_coord, sid_int, description)
            for description in SITE_MEASUREMENTS
        )
        entities.append(StationGridEnergyImport(site_coord, None, sid_int, f"site-{sid}"))
        entities.append(StationGridEnergyExport(site_coord, None, sid_int, f"site-{sid}"))
        entities.append(StationPvEnergyImport(site_coord, None, sid_int, f"site-{sid}"))
        entities.append(StationGridCurrents(site_coord, None, sid_int, f"site-{sid}"))
        entities.append(StationPvCurrents(site_coord, None, sid_int, f"site-{sid}"))

    if isinstance(site_coord, SmappeeSiteCoordinator):
        for meter in site_coord.submeters.values():
            for reading in meter.readings.values():
                cls = SubmeterEnergy if reading.metric.startswith("energy_") else SubmeterSensor
                entities.append(cls(site_coord, sid_int, meter, reading))
        storage_metrics = site_coord.storage_measurements.metrics
        if "power" in storage_metrics:
            entities.append(SiteBatteryPower(site_coord, sid_int))
        if "charged_energy" in storage_metrics:
            entities.append(SiteBatteryEnergy(site_coord, sid_int, charging=True))
        if "discharged_energy" in storage_metrics:
            entities.append(SiteBatteryEnergy(site_coord, sid_int, charging=False))

    for st_uuid, bucket in site.stations.items():
        coord: SmappeeCoordinator | None = bucket.station_coordinator
        if coord is None:
            continue
        conns: dict[str, SmappeeDeviceHandle] = {
            key: conn.connector_client for key, conn in bucket.connectors.items()
        }

        # ---- Connector sensors ----
        for cuuid, client in (conns or {}).items():
            entities.append(ConnectorPowerSensor(coord, client, sid_int, st_uuid, cuuid))
            entities.append(ConnectorCurrentASensor(coord, client, sid_int, st_uuid, cuuid))
            entities.append(SmappeeSupportGridSensor(coord, client, sid_int, st_uuid, cuuid))
            entities.append(ConnEnergyImport(coord, client, sid_int, st_uuid, cuuid))
            entities.append(SmappeeChargingStateSensor(coord, client, sid_int, st_uuid, cuuid))
            entities.append(
                SmappeeSmartChargingScheduleSensor(coord, client, sid_int, st_uuid, cuuid)
            )
            entities.append(
                SmappeeStandardChargingScheduleSensor(coord, client, sid_int, st_uuid, cuuid)
            )
            entities.append(SmappeeEVCCStateSensor(coord, client, sid_int, st_uuid, cuuid))
            entities.append(SmappeeEvseStatusSensor(coord, client, sid_int, st_uuid, cuuid))
            entities.append(ConnectorSessionEnergySensor(coord, client, sid_int, st_uuid, cuuid))
            entities.append(ConnectorSessionRfidSensor(coord, client, sid_int, st_uuid, cuuid))
            entities.extend(
                ConnectorMeasurementSensor(coord, client, sid_int, st_uuid, cuuid, description)
                for description in CONNECTOR_MEASUREMENTS
            )
    return entities


# --------------- Bases ---------------


class SmappeeConnectionModeSensor(SensorEntity):
    """Explain when only cached MQTT monitoring is available."""

    _attr_has_entity_name = True
    _attr_translation_key = "connection_mode"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False
    _attr_options = [mode.value for mode in RuntimeMode]

    def __init__(self, entry: SmappeeEvConfigEntry) -> None:
        self._attr_unique_id = f"{entry.entry_id}:connection_mode"
        self._attr_native_value = entry.runtime_data.mode.value


class SmappeeActiveIncidentsSensor(CoordinatorEntity[SmappeeStatusCoordinator], SensorEntity):
    """Counts active (unresolved) Smappee service incidents."""

    _attr_has_entity_name = True
    _attr_translation_key = "active_incidents"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: SmappeeStatusCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.unique_id_prefix}:active_incidents"
        self._attr_device_info = coordinator.device_info

    @property
    @override
    def native_value(self) -> int | None:
        data = self.coordinator.data
        return len(data.active_incidents) if data else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object]:
        data = self.coordinator.data
        if not data or not data.active_incidents:
            return {}
        return {
            "incidents": [
                {
                    "subsystem": inc.get("subsystem"),
                    "level": inc.get("level"),
                    "timestamp": datetime.fromtimestamp(inc["timestamp"] / 1000, tz=UTC).isoformat()
                    if inc.get("timestamp") is not None
                    else None,
                }
                for inc in data.active_incidents
            ]
        }


############################################################
# Station sensors
############################################################


# --------------- Station sensors ---------------


def _site_state(
    coordinator: SmappeeSiteCoordinator | SmappeeCoordinator,
) -> SiteState | StationState | None:
    # Home Assistant types coordinator data as always set; it is None before the first refresh.
    data: SiteData | IntegrationData | None = coordinator.data
    if data is None:
        return None
    return data.site if isinstance(data, SiteData) else data.station


def _safe_write_ha_state(entity: SensorEntity) -> None:
    if entity.platform is not None:
        entity.async_write_ha_state()


def _coerce_float(value: object) -> float | None:
    if isinstance(value, bool | None):
        return None
    if isinstance(value, int | float | str):
        with suppress(TypeError, ValueError):
            return float(value)
    return None


class _RestoredTotalSensor(Protocol):
    _last_value: float | None
    _reset_evidence: ResetEvidence

    @property
    def entity_id(self) -> str:
        """Return the entity ID, for logging."""

    @property
    def _measurement_received(self) -> datetime | None:
        """Return when the measurement was last accepted."""

    async def async_get_last_sensor_data(self) -> SensorExtraStoredData | None:
        """Return restored sensor data."""


def _number(value: float | None) -> float | None:
    return float(value) if isinstance(value, int | float) else None


def _phase(values: list[float] | list[int] | None, index: int) -> float | None:
    return float(values[index]) if isinstance(values, list) and len(values) > index else None


@dataclass(frozen=True, kw_only=True)
class SiteMeasurementDescription(SensorEntityDescription):
    """A live site measurement; the key is also the translation key and unique-ID suffix."""

    mqtt_field: str
    value_fn: Callable[[SiteState | StationState], float | None]
    state_class: SensorStateClass | None = SensorStateClass.MEASUREMENT


@dataclass(frozen=True, kw_only=True)
class ConnectorMeasurementDescription(SensorEntityDescription):
    """A live connector measurement; the key is also the translation key and unique-ID suffix."""

    mqtt_field: str
    value_fn: Callable[[ConnectorState], float | None]
    state_class: SensorStateClass | None = SensorStateClass.MEASUREMENT


_POWER = SensorDeviceClass.POWER
_CURRENT = SensorDeviceClass.CURRENT
_VOLTAGE = SensorDeviceClass.VOLTAGE
_WATT = UnitOfPower.WATT
_AMPERE = UnitOfElectricCurrent.AMPERE
_VOLT = UnitOfElectricPotential.VOLT

SITE_MEASUREMENTS: tuple[SiteMeasurementDescription, ...] = (
    SiteMeasurementDescription(
        key="grid_power",
        mqtt_field="grid_power_total",
        device_class=_POWER,
        native_unit_of_measurement=_WATT,
        value_fn=lambda state: _number(state.grid_power_total),
    ),
    SiteMeasurementDescription(
        key="pv_power",
        mqtt_field="pv_power_total",
        device_class=_POWER,
        native_unit_of_measurement=_WATT,
        value_fn=lambda state: _number(state.pv_power_total),
    ),
    SiteMeasurementDescription(
        key="house_consumption_power",
        mqtt_field="house_consumption_power",
        device_class=_POWER,
        native_unit_of_measurement=_WATT,
        value_fn=lambda state: _number(state.house_consumption_power),
    ),
    SiteMeasurementDescription(
        key="always_on_power",
        mqtt_field="always_on_power",
        device_class=_POWER,
        native_unit_of_measurement=_WATT,
        value_fn=lambda state: _number(state.always_on_power),
    ),
    SiteMeasurementDescription(
        key="grid_current_l1",
        mqtt_field="grid_current_phases",
        device_class=_CURRENT,
        native_unit_of_measurement=_AMPERE,
        value_fn=lambda state: _phase(state.grid_current_phases, 0),
    ),
    SiteMeasurementDescription(
        key="grid_current_l2",
        mqtt_field="grid_current_phases",
        device_class=_CURRENT,
        native_unit_of_measurement=_AMPERE,
        value_fn=lambda state: _phase(state.grid_current_phases, 1),
    ),
    SiteMeasurementDescription(
        key="grid_current_l3",
        mqtt_field="grid_current_phases",
        device_class=_CURRENT,
        native_unit_of_measurement=_AMPERE,
        value_fn=lambda state: _phase(state.grid_current_phases, 2),
    ),
    SiteMeasurementDescription(
        key="pv_current_l1",
        mqtt_field="pv_current_phases",
        device_class=_CURRENT,
        native_unit_of_measurement=_AMPERE,
        value_fn=lambda state: _phase(state.pv_current_phases, 0),
    ),
    SiteMeasurementDescription(
        key="pv_current_l2",
        mqtt_field="pv_current_phases",
        device_class=_CURRENT,
        native_unit_of_measurement=_AMPERE,
        value_fn=lambda state: _phase(state.pv_current_phases, 1),
    ),
    SiteMeasurementDescription(
        key="pv_current_l3",
        mqtt_field="pv_current_phases",
        device_class=_CURRENT,
        native_unit_of_measurement=_AMPERE,
        value_fn=lambda state: _phase(state.pv_current_phases, 2),
    ),
    SiteMeasurementDescription(
        key="grid_voltage_l1",
        mqtt_field="grid_voltage_phases",
        device_class=_VOLTAGE,
        native_unit_of_measurement=_VOLT,
        value_fn=lambda state: _phase(state.grid_voltage_phases, 0),
    ),
    SiteMeasurementDescription(
        key="grid_voltage_l2",
        mqtt_field="grid_voltage_phases",
        device_class=_VOLTAGE,
        native_unit_of_measurement=_VOLT,
        value_fn=lambda state: _phase(state.grid_voltage_phases, 1),
    ),
    SiteMeasurementDescription(
        key="grid_voltage_l3",
        mqtt_field="grid_voltage_phases",
        device_class=_VOLTAGE,
        native_unit_of_measurement=_VOLT,
        value_fn=lambda state: _phase(state.grid_voltage_phases, 2),
    ),
)

CONNECTOR_MEASUREMENTS: tuple[ConnectorMeasurementDescription, ...] = (
    ConnectorMeasurementDescription(
        key="current_l1",
        mqtt_field="current_phases",
        device_class=_CURRENT,
        native_unit_of_measurement=_AMPERE,
        value_fn=lambda state: _phase(state.current_phases, 0),
    ),
    ConnectorMeasurementDescription(
        key="current_l2",
        mqtt_field="current_phases",
        device_class=_CURRENT,
        native_unit_of_measurement=_AMPERE,
        value_fn=lambda state: _phase(state.current_phases, 1),
    ),
    ConnectorMeasurementDescription(
        key="current_l3",
        mqtt_field="current_phases",
        device_class=_CURRENT,
        native_unit_of_measurement=_AMPERE,
        value_fn=lambda state: _phase(state.current_phases, 2),
    ),
)


class SiteMeasurementSensor(SmappeeSitePowerEntity, SensorEntity):
    """One plain site measurement, defined by its description."""

    entity_description: SiteMeasurementDescription

    def __init__(
        self,
        coordinator: SmappeeSiteCoordinator | SmappeeCoordinator,
        sid: int,
        description: SiteMeasurementDescription,
    ) -> None:
        self.entity_description = description
        self._mqtt_field = description.mqtt_field
        self._attr_translation_key = description.key
        super().__init__(coordinator, sid, unique_suffix=f"sensor:{description.key}")

    @property
    @override
    def native_value(self) -> float | None:
        state = _site_state(self.coordinator)
        return self.entity_description.value_fn(state) if state is not None else None


class ConnectorMeasurementSensor(SmappeeConnectorMqttEntity, SensorEntity):
    """One plain connector measurement, defined by its description."""

    entity_description: ConnectorMeasurementDescription

    def __init__(
        self,
        coordinator: SmappeeCoordinator,
        api: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        connector_uuid: str,
        description: ConnectorMeasurementDescription,
    ) -> None:
        self.entity_description = description
        self._mqtt_field = description.mqtt_field
        self._attr_translation_key = description.key
        super().__init__(
            coordinator,
            api,
            sid,
            station_uuid,
            connector_uuid,
            unique_suffix=f"sensor:{description.key}",
        )
        self.api_client = api

    @property
    @override
    def native_value(self) -> float | None:
        state = self._conn_state
        return self.entity_description.value_fn(state) if state is not None else None


def _total_increasing_value(entity: _RestoredTotalSensor, candidate: object) -> float | None:
    """Hold totals steady against glitches, across restarts, but follow a meter reset."""
    last = entity._last_value
    value, entity._reset_evidence = next_total_increasing(
        last,
        _coerce_float(candidate),
        received=entity._measurement_received,
        reset_evidence=entity._reset_evidence,
    )
    if last is not None and value is not None and value < last:
        _LOGGER.info(
            "%s dropped from %s to %s and stayed there; treating it as a meter reset",
            entity.entity_id,
            last,
            value,
        )
    entity._last_value = value
    return value


async def _async_restore_last_total_value(sensor: _RestoredTotalSensor) -> None:
    last = await sensor.async_get_last_sensor_data()
    if last is None or last.native_value is None:
        return
    restored_value = _coerce_float(last.native_value)
    if restored_value is not None:
        sensor._last_value = restored_value


class RestoredEnergyStationSensor(SmappeeSitePowerEntity, RestoreSensor):
    """Station energy sensor with restore support and coordinator lifecycle."""

    _last_value: float | None = None
    _reset_evidence: ResetEvidence = NO_RESET_EVIDENCE
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    def _total_increasing_value(self, candidate: object) -> float | None:
        return _total_increasing_value(self, candidate)

    @callback
    @override
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Change the entity ID in place: restored values do not depend on it."""
        super().async_entity_id_changed(old_entity_id)

    @override
    async def async_added_to_hass(self) -> None:
        await SmappeeSiteEntity.async_added_to_hass(self)
        await _async_restore_last_total_value(self)


class SubmeterEntity(SmappeeSitePowerEntity[SmappeeSiteCoordinator]):
    """One measurement belonging to an appliance device below the site."""

    def __init__(
        self, coordinator: SmappeeSiteCoordinator, sid: int, meter: Submeter, reading: MeterReading
    ) -> None:
        self._meter = meter
        self._reading = reading
        self._mqtt_field = reading.mqtt_field
        self._attr_translation_key = reading.metric
        self._attr_entity_registry_enabled_default = reading.metric in ("power", "energy_import")
        super().__init__(coordinator, sid, unique_suffix=f"sensor:{reading.mqtt_field}")

    @property
    @override
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(identifiers={self._meter.identifier(self._sid)}, name=self._meter.name)


class SubmeterEnergy(SubmeterEntity, RestoredEnergyStationSensor):
    """Keep the same restore and meter reset policy as site energy counters."""

    @property
    @override
    def native_value(self) -> float | None:
        return self._total_increasing_value(self._reading.value)


class SubmeterSensor(SubmeterEntity, SensorEntity):
    """Live CT readings, with only total active power enabled by default."""

    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self, coordinator: SmappeeSiteCoordinator, sid: int, meter: Submeter, reading: MeterReading
    ) -> None:
        super().__init__(coordinator, sid, meter, reading)
        if reading.metric.startswith("power_factor_"):
            self._attr_device_class = SensorDeviceClass.POWER_FACTOR
        elif reading.metric.startswith("current_"):
            self._attr_device_class = SensorDeviceClass.CURRENT
            self._attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
        elif reading.metric == "reactive_power":
            self._attr_device_class = SensorDeviceClass.REACTIVE_POWER
            self._attr_native_unit_of_measurement = UnitOfReactivePower.VOLT_AMPERE_REACTIVE
        else:
            self._attr_device_class = SensorDeviceClass.POWER
            self._attr_native_unit_of_measurement = UnitOfPower.WATT

    @property
    @override
    def native_value(self) -> float | None:
        return self._reading.value


class RestoredEnergyConnectorSensor(SmappeeConnectorMqttEntity, RestoreSensor):
    """Connector energy sensor with restore support and coordinator lifecycle."""

    _last_value: float | None = None
    _reset_evidence: ResetEvidence = NO_RESET_EVIDENCE
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR

    def _total_increasing_value(self, candidate: object) -> float | None:
        return _total_increasing_value(self, candidate)

    @callback
    @override
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Change the entity ID in place: restored values do not depend on it."""
        super().async_entity_id_changed(old_entity_id)

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        await _async_restore_last_total_value(self)


class StationGridEnergyImport(RestoredEnergyStationSensor):
    _mqtt_field = "grid_energy_import_kwh"
    _attr_translation_key = "grid_energy_import"

    def __init__(
        self,
        coordinator: SmappeeSiteCoordinator | SmappeeCoordinator,
        api: SmappeeDeviceHandle | None,
        sid: int,
        station_uuid: str,
    ) -> None:
        SmappeeSiteEntity.__init__(
            self,
            coordinator,
            sid,
            unique_suffix="sensor:grid_energy_import_kwh",
        )

    @property
    @override
    def native_value(self) -> float | None:
        st = _site_state(self.coordinator)
        return self._total_increasing_value(st.grid_energy_import_kwh if st else None)


class StationGridEnergyExport(RestoredEnergyStationSensor):
    _mqtt_field = "grid_energy_export_kwh"
    _attr_translation_key = "grid_energy_export"

    def __init__(
        self,
        coordinator: SmappeeSiteCoordinator | SmappeeCoordinator,
        api: SmappeeDeviceHandle | None,
        sid: int,
        station_uuid: str,
    ) -> None:
        SmappeeSiteEntity.__init__(
            self,
            coordinator,
            sid,
            unique_suffix="sensor:grid_energy_export_kwh",
        )

    @property
    @override
    def native_value(self) -> float | None:
        st = _site_state(self.coordinator)
        return self._total_increasing_value(st.grid_energy_export_kwh if st else None)


class StationPvEnergyImport(RestoredEnergyStationSensor):
    _mqtt_field = "pv_energy_import_kwh"
    _attr_translation_key = "pv_energy_import"

    def __init__(
        self,
        coordinator: SmappeeSiteCoordinator | SmappeeCoordinator,
        api: SmappeeDeviceHandle | None,
        sid: int,
        station_uuid: str,
    ) -> None:
        SmappeeSiteEntity.__init__(
            self,
            coordinator,
            sid,
            unique_suffix="sensor:pv_energy_import_kwh",
        )

    @property
    @override
    def native_value(self) -> float | None:
        st = _site_state(self.coordinator)
        return self._total_increasing_value(st.pv_energy_import_kwh if st else None)


class SiteBatteryPower(SmappeeSitePowerEntity, SensorEntity):
    """Signed battery power: negative charging, positive discharging."""

    _mqtt_field = "storage_power_total"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_translation_key = "battery_power"

    def __init__(self, coordinator: SmappeeSiteCoordinator, sid: int) -> None:
        super().__init__(coordinator, sid, unique_suffix="sensor:battery_power")

    @property
    @override
    def available(self) -> bool:
        return super().available and self.coordinator.storage_measurements.power_available

    @property
    @override
    def native_value(self) -> float | None:
        st = _site_state(self.coordinator)
        return st.storage_power_total if isinstance(st, SiteState) else None


class SiteBatteryEnergy(RestoredEnergyStationSensor):
    """One positive cumulative battery energy direction, in kWh."""

    def __init__(self, coordinator: SmappeeSiteCoordinator, sid: int, *, charging: bool) -> None:
        direction = "charged" if charging else "discharged"
        self._attr_translation_key = f"battery_{direction}_energy"
        self._charging = charging
        self._mqtt_field = f"storage_{direction}_energy_kwh"
        self._storage_metric = f"{direction}_energy"
        super().__init__(coordinator, sid, unique_suffix=f"sensor:battery_{direction}_energy_kwh")

    @property
    @override
    def available(self) -> bool:
        """The total is only current while every battery topic in it is recent."""
        return super().available and self.coordinator.storage_measurements.energy_available(
            self._storage_metric
        )

    @property
    @override
    def native_value(self) -> float | None:
        st = _site_state(self.coordinator)
        if not isinstance(st, SiteState):
            return self._total_increasing_value(None)
        return self._total_increasing_value(
            st.storage_charged_energy_kwh if self._charging else st.storage_discharged_energy_kwh
        )


# --------------- Connector sensors ---------------


############################################################
# Connector sensors
############################################################


class ConnectorPowerSensor(SmappeeConnectorMqttEntity, SensorEntity):
    _unrecorded_attributes = frozenset({"measurement_received"})
    _mqtt_field = "power_total"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_translation_key = "power"

    def __init__(
        self,
        c: SmappeeCoordinator,
        api: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        uuid: str,
    ) -> None:
        SmappeeConnectorEntity.__init__(
            self, c, api, sid, station_uuid, uuid, unique_suffix="sensor:power_total"
        )
        self.api_client = api

    @property
    @override
    def native_value(self) -> float | None:
        st = self._conn_state
        v = st.power_total if st else None
        return float(v) if isinstance(v, int | float) else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object]:
        received = self.coordinator.measurement_freshness.received.get(
            (self._connector_key, "power_total")
        )
        return {"measurement_received": received.isoformat() if received else None}


class ConnectorCurrentASensor(SmappeeConnectorMqttEntity, SensorEntity):
    _mqtt_field = "current_phases"
    _attr_device_class = SensorDeviceClass.CURRENT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
    _attr_translation_key = "current"

    def __init__(
        self,
        c: SmappeeCoordinator,
        api: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        uuid: str,
    ) -> None:
        SmappeeConnectorEntity.__init__(
            self, c, api, sid, station_uuid, uuid, unique_suffix="sensor:current_total"
        )
        self.api_client = api

    @property
    @override
    def native_value(self) -> float | None:
        st = self._conn_state
        vals = st.current_phases if st else None
        if isinstance(vals, list) and vals:
            with suppress(TypeError, ValueError):
                return float(sum(float(x) for x in vals))
        return None


class SmappeeSupportGridSensor(SmappeeConnectorEntity, SensorEntity):
    _attr_device_class = SensorDeviceClass.CURRENT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
    # Smappee configures grid support in whole amperes.
    _attr_suggested_display_precision = 0
    _attr_translation_key = "support_grid"

    def __init__(
        self,
        c: SmappeeCoordinator,
        api: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        uuid: str,
    ) -> None:
        SmappeeConnectorEntity.__init__(
            self, c, api, sid, station_uuid, uuid, unique_suffix="sensor:support_grid"
        )
        self.api_client = api

    @property
    @override
    def native_value(self) -> float | None:
        st = self._conn_state
        v = st.support_grid if st else None
        return float(v) if isinstance(v, int | float) else None


class ConnEnergyImport(RestoredEnergyConnectorSensor):
    _mqtt_field = "energy_import_kwh"
    _attr_translation_key = "energy_import"

    def __init__(
        self,
        c: SmappeeCoordinator,
        api: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        uuid: str,
    ) -> None:
        SmappeeConnectorEntity.__init__(
            self,
            c,
            api,
            sid,
            station_uuid,
            uuid,
            unique_suffix="sensor:energy_import_kwh",
        )
        self.api_client = api

    @property
    @override
    def native_value(self) -> float | None:
        st = self._conn_state
        return self._total_increasing_value(st.energy_import_kwh if st else None)


class StationGridCurrents(SmappeeSitePowerEntity, SensorEntity):
    _mqtt_field = "grid_current_phases"
    _attr_device_class = SensorDeviceClass.CURRENT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
    _attr_translation_key = "grid_currents"

    def __init__(
        self,
        coordinator: SmappeeSiteCoordinator | SmappeeCoordinator,
        api: SmappeeDeviceHandle | None,
        sid: int,
        station_uuid: str,
    ) -> None:
        SmappeeSitePowerEntity.__init__(
            self,
            coordinator,
            sid,
            unique_suffix="sensor:grid_currents",
        )

    @property
    @override
    def native_value(self) -> float | None:
        st = _site_state(self.coordinator)
        vals = st.grid_current_phases if st else None
        total = safe_sum(vals)
        return round(total, 3) if isinstance(total, float) else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        st = _site_state(self.coordinator)
        vals = st.grid_current_phases if st else None
        return (
            {"L1": vals[0], "L2": vals[1], "L3": vals[2]}
            if isinstance(vals, list) and len(vals) >= 3
            else {}
        )


class StationPvCurrents(SmappeeSitePowerEntity, SensorEntity):
    _mqtt_field = "pv_current_phases"
    _attr_device_class = SensorDeviceClass.CURRENT
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = UnitOfElectricCurrent.AMPERE
    _attr_translation_key = "pv_currents"

    def __init__(
        self,
        coordinator: SmappeeSiteCoordinator | SmappeeCoordinator,
        api: SmappeeDeviceHandle | None,
        sid: int,
        station_uuid: str,
    ) -> None:
        SmappeeSitePowerEntity.__init__(
            self,
            coordinator,
            sid,
            unique_suffix="sensor:pv_currents",
        )

    @property
    @override
    def native_value(self) -> float | None:
        st = _site_state(self.coordinator)
        vals = st.pv_current_phases if st else None
        total = safe_sum(vals)
        return round(total, 3) if isinstance(total, float) else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        st = _site_state(self.coordinator)
        vals = st.pv_current_phases if st else None
        return (
            {"L1": vals[0], "L2": vals[1], "L3": vals[2]}
            if isinstance(vals, list) and len(vals) >= 3
            else {}
        )


class SmappeeChargingStateSensor(SmappeeConnectorMqttEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "charging_state"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [
        "initialize",
        "started",
        "suspended",
        "stopped",
        "smart",
    ]

    def __init__(
        self,
        c: SmappeeCoordinator,
        api: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        uuid: str,
    ) -> None:
        SmappeeConnectorEntity.__init__(
            self, c, api, sid, station_uuid, uuid, unique_suffix="sensor:charging_state"
        )
        self.api_client = api

    @property
    @override
    def available(self) -> bool:
        """Stay available on a valid REST or MQTT observation.

        Outside monitoring-only mode the coordinator keeps refreshing the
        session state through REST, so losing MQTT alone must not hide it from
        automations waiting for "started". The REST fallback only counts when
        the last poll reported the very state that is shown. A poll without
        it, a value kept from live MQTT over a different poll answer, or an
        MQTT change after the poll must not look confirmed by REST.
        """
        if super().available:
            return True
        if getattr(self.coordinator, "monitoring_only", False) is True:
            return False
        conn = self._conn_state
        if conn is None or not self._rest_available or conn.rest_session_state is None:
            return False
        return (
            conn.rest_session_state.strip().casefold() == str(conn.session_state).strip().casefold()
        )

    @property
    @override
    def native_value(self) -> str | None:
        """Return the current session state."""
        st = self._conn_state
        if st is None:
            return None

        value = st.session_state
        normalized = str(value).strip().lower() if value is not None else None
        return normalized if normalized in self._attr_options else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        st = self._conn_state
        value = st.session_state if st else None
        return {"raw_status": value} if value is not None else None


_SCHEDULE_DAYS = {
    "MONDAY": (0,),
    "TUESDAY": (1,),
    "WEDNESDAY": (2,),
    "THURSDAY": (3,),
    "FRIDAY": (4,),
    "SATURDAY": (5,),
    "SUNDAY": (6,),
    "WEEKDAY": (0, 1, 2, 3, 4),
    "WEEKEND": (5, 6),
}


def _next_departure(schedules: list[ChargingSchedule], now: datetime) -> str | None:
    """Prefer a Dashboard selection, otherwise rank recurring local wall times."""
    best: tuple[int, str] | None = None
    for schedule in schedules:
        if schedule.active is False or schedule.upcoming is False:
            continue
        hours, minutes = schedule.departure_hours, schedule.departure_minutes
        if hours is None or minutes is None:
            continue
        departure = f"{hours:02d}:{minutes:02d}"
        if schedule.upcoming:
            return departure
        for day_type in schedule.day_types:
            for weekday in _SCHEDULE_DAYS.get(day_type.upper(), ()):
                days = (weekday - now.weekday()) % 7
                if days == 0 and (hours, minutes) <= (now.hour, now.minute):
                    days = 7
                candidate = (days, departure)
                if best is None or candidate < best:
                    best = candidate
    return best[1] if best else None


def _schedule_counts(schedules: list[ChargingSchedule], enabled: bool | None) -> dict[str, object]:
    return {
        "enabled": enabled,
        "schedule_count": len(schedules),
        "enabled_schedule_count": sum(s.active is True for s in schedules),
    }


def _overnight(schedule: ChargingSchedule) -> bool | None:
    start, end = schedule.operating_window_from, schedule.operating_window_to
    return end < start if start and end else None


def _next_standard(st: ConnectorState | None) -> ChargingSchedule | None:
    """Only Smappee knows which window applies to the current session."""
    if st is None or st.standard_schedules_enabled is not True:
        return None
    return next(
        (
            window
            for window in st.standard_charging_schedules or []
            if window.active is True
            and window.upcoming is True
            and window.operating_window_from
            and window.operating_window_to
        ),
        None,
    )


class SmappeeStandardChargingScheduleSensor(SmappeeConnectorEntity, SensorEntity):
    """Start of the upcoming Standard window, including overnight windows."""

    _attr_translation_key = "standard_charging_schedule"
    _unrecorded_attributes = frozenset({"schedules"})

    def __init__(
        self,
        c: SmappeeCoordinator,
        api: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        uuid: str,
    ) -> None:
        super().__init__(
            c, api, sid, station_uuid, uuid, unique_suffix="sensor:standard_charging_schedule"
        )

    @property
    @override
    def native_value(self) -> str | None:
        window = _next_standard(self._conn_state)
        return window.operating_window_from if window else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        st = self._conn_state
        if st is None or st.standard_charging_schedules is None:
            return None
        window = _next_standard(st)
        return {
            **_schedule_counts(st.standard_charging_schedules, st.standard_schedules_enabled),
            "next_start": window.operating_window_from if window else None,
            "next_end": window.operating_window_to if window else None,
            "next_days": window.day_types if window else [],
            "overnight": _overnight(window) if window else None,
            "schedules": [
                {
                    "days": item.day_types,
                    "active": item.active,
                    "start": item.operating_window_from,
                    "end": item.operating_window_to,
                    "upcoming": item is window,
                    "overnight": _overnight(item),
                }
                for item in st.standard_charging_schedules
            ],
        }


class SmappeeSmartChargingScheduleSensor(SmappeeConnectorEntity, SensorEntity):
    """Read-only view of the smart-charging schedules set in the Smappee app.

    The value is the departure time (HH:MM) of the next upcoming schedule;
    every schedule with its target is in the attributes. The coordinator reads
    Dashboard load management and the Smappee app manages changes (#287, #374).
    """

    _attr_translation_key = "smart_charging_schedule"
    _unrecorded_attributes = frozenset({"schedules"})

    def __init__(
        self,
        c: SmappeeCoordinator,
        api: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        uuid: str,
    ) -> None:
        SmappeeConnectorEntity.__init__(
            self, c, api, sid, station_uuid, uuid, unique_suffix="sensor:smart_charging_schedule"
        )
        self.api_client = api

    @property
    @override
    def native_value(self) -> str | None:
        st = self._conn_state
        if st is None or not st.charging_schedules or st.smart_schedules_enabled is False:
            return None
        return _next_departure(st.charging_schedules, dt_util.now())

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        st = self._conn_state
        if st is None or st.charging_schedules is None:
            return None
        return {
            **_schedule_counts(st.charging_schedules, st.smart_schedules_enabled),
            "load_management_active": st.load_management_active,
            "optimization_strategy": st.optimization_strategy,
            "schedules": [
                {
                    "id": schedule.schedule_id,
                    "active": schedule.active,
                    "upcoming": schedule.upcoming,
                    "day_types": schedule.day_types,
                    "departure_time": (
                        f"{schedule.departure_hours:02d}:{schedule.departure_minutes:02d}"
                        if schedule.departure_hours is not None
                        and schedule.departure_minutes is not None
                        else None
                    ),
                    "operating_window_from": schedule.operating_window_from,
                    "operating_window_to": schedule.operating_window_to,
                    "optimisation_target": schedule.optimisation_target,
                    "minimum_driving_range_km": schedule.minimum_driving_range_km,
                    "maximum_additional_range_km": schedule.maximum_additional_range_km,
                    "minimum_additional_kwh": schedule.minimum_additional_kwh,
                    "minimum_target_soc": schedule.minimum_target_soc,
                }
                for schedule in st.charging_schedules
            ],
        }


class SmappeeEVCCStateSensor(SmappeeConnectorMqttEntity, RestoreSensor):
    _unrecorded_attributes = frozenset({"measurement_received", "control_observation"})
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "evcc_state"

    def __init__(
        self,
        c: SmappeeCoordinator,
        api: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        uuid: str,
    ) -> None:
        SmappeeConnectorEntity.__init__(
            self, c, api, sid, station_uuid, uuid, unique_suffix="sensor:evcc_state"
        )
        self.api_client = api
        self._restored_value: str | None = None
        self._restored_attributes: dict[str, object] = {}

    @property
    @override
    def native_value(self) -> str | None:
        st = self._conn_state
        value = st.evcc_state if st else None
        if value is not None:
            return str(value)
        if not self._dashboard_available:
            return None
        return self._restored_value

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        st = self._conn_state
        if st:
            return {
                "control_observation": self.coordinator.control_observation(self._connector_key),
                "measurement_received": (
                    received.isoformat()
                    if (
                        received := self.coordinator.measurement_freshness.received.get(
                            (self._connector_key, "control_complete")
                        )
                    )
                    else None
                ),
                "iec_status": st.iec_status,
                "session_state": st.session_state,
                "charging_mode": st.raw_charging_mode,
                "optimization_strategy": st.optimization_strategy,
                "paused": st.paused,
                "status_current": st.status_current,
            }
        # Return restored attributes if we have them and no current state
        if self._restored_attributes:
            return self._restored_attributes
        return None

    @callback
    @override
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Change the entity ID in place: restored values do not depend on it."""
        super().async_entity_id_changed(old_entity_id)

    @override
    async def async_added_to_hass(self) -> None:
        """Run when entity about to be added."""
        await super().async_added_to_hass()

        # Restore previous state if available
        last_data = await self.async_get_last_sensor_data()
        restored_value = last_data.native_value if last_data else None
        if isinstance(restored_value, str) and restored_value in ("unknown", "unavailable"):
            restored_value = None
        if restored_value is not None:
            self._restored_value = str(restored_value)

        # Restore attributes (not part of RestoreSensor data)
        last_state = await self.async_get_last_state()
        if last_state and last_state.attributes:
            self._restored_attributes = {
                "iec_status": last_state.attributes.get("iec_status"),
                "session_state": last_state.attributes.get("session_state"),
                "charging_mode": last_state.attributes.get("charging_mode"),
                "optimization_strategy": last_state.attributes.get("optimization_strategy"),
                "paused": last_state.attributes.get("paused"),
                "status_current": last_state.attributes.get("status_current"),
            }

        if self._restored_value is not None or self._restored_attributes:
            _safe_write_ha_state(self)


class SmappeeEvseStatusSensor(SmappeeConnectorMqttEntity, RestoreSensor):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "evse_status"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [
        "initialize",
        "available",
        "cable_connected",
        "charging",
        "charging_finished",
        "error",
        "suspended_evse",
    ]

    def __init__(
        self,
        c: SmappeeCoordinator,
        api: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        uuid: str,
    ) -> None:
        SmappeeConnectorEntity.__init__(
            self, c, api, sid, station_uuid, uuid, unique_suffix="sensor:status_current"
        )
        self.api_client = api
        self._restored_value: str | None = None

    @property
    @override
    def native_value(self) -> str | None:
        st = self._conn_state
        value = st.status_current if st else None
        if value is not None:
            normalized = str(value).strip().lower()
            return normalized if normalized in self._attr_options else None
        if not self._dashboard_available:
            return None
        return self._restored_value if self._restored_value in self._attr_options else None

    @property
    @override
    def extra_state_attributes(self) -> dict[str, object] | None:
        st = self._conn_state
        value = st.status_current if st else None
        return {"raw_status": value} if value is not None else None

    @callback
    @override
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Change the entity ID in place: restored values do not depend on it."""
        super().async_entity_id_changed(old_entity_id)

    @override
    async def async_added_to_hass(self) -> None:
        """Run when entity about to be added."""
        await super().async_added_to_hass()

        # Restore previous state if available
        last_data = await self.async_get_last_sensor_data()
        restored_value = last_data.native_value if last_data else None
        if isinstance(restored_value, str):
            lowered = restored_value.strip().lower()
            restored_value = lowered if lowered in self._attr_options else None
        if restored_value is not None:
            self._restored_value = str(restored_value)
            _safe_write_ha_state(self)


def _session_ts_to_datetime(value: object) -> datetime | None:
    """Convert session timestamps that may be seconds or milliseconds."""
    ts = _coerce_float(value)
    if ts is None:
        return None
    if abs(ts) > 10_000_000_000:
        ts /= 1000
    with suppress(OSError, OverflowError, ValueError):
        return datetime.fromtimestamp(ts, tz=UTC)
    return None


def _nested_value(data: dict[str, Any], *paths: tuple[str, ...]) -> object:
    for path in paths:
        cur: object = data
        for key in path:
            if not isinstance(cur, dict) or key not in cur:
                cur = None
                break
            cur = cur[key]
        if cur not in (None, ""):
            return cur
    return None


def _newest_session(sessions: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the session that started last; the API order decides only ties."""

    def started(session: dict[str, Any]) -> float:
        start = _session_ts_to_datetime(session.get("from"))
        return start.timestamp() if start is not None else float("-inf")

    return max(sessions, key=started)


class ConnectorSessionEntity(SmappeeConnectorEntity):
    """Find the recent cloud charging session that belongs to this connector."""

    api_client: SmappeeDeviceHandle

    @override
    async def async_update(self) -> None:
        # Explicit update_entity refreshes session evidence without a control write.
        await self.coordinator._async_refresh_recent_sessions(
            "explicit entity update", minimum_interval=SESSION_EXPLICIT_MIN_REFRESH_INTERVAL
        )

    def _session_matches_connector(self, session: dict[str, Any]) -> bool:
        connector_uuid = str(self.connector_uuid)
        smart_device_id = str(self.api_client.smart_device_id)
        connector_number = str(self.api_client.connector_number or "")
        raw_station_serial = self.api_client.charging_station_serial or self.api_client.serial
        station_serial = str(raw_station_serial) if raw_station_serial else ""

        uuid_value = _nested_value(
            session,
            ("connectorUuid",),
            ("connectorUUID",),
            ("smartDeviceUuid",),
            ("smartDeviceUUID",),
            ("deviceUuid",),
            ("deviceUUID",),
            ("connector", "uuid"),
            ("smartDevice", "uuid"),
            ("device", "uuid"),
        )
        if uuid_value is not None and str(uuid_value) == connector_uuid:
            return True

        id_value = _nested_value(
            session,
            ("connectorId",),
            ("connectorID",),
            ("smartDeviceId",),
            ("smartDeviceID",),
            ("deviceId",),
            ("deviceID",),
            ("connector", "id"),
            ("smartDevice", "id"),
            ("device", "id"),
        )
        if id_value is not None and str(id_value) == smart_device_id:
            return True

        number_value = _nested_value(
            session,
            ("connectorNumber",),
            ("connector", "number"),
            ("connector", "position"),
            ("position",),
            ("controller", "position"),
            ("controller", "label"),
        )
        serial_value = _nested_value(
            session,
            ("chargingStationSerial",),
            ("stationSerial",),
            ("serialNumber",),
            ("chargingStation", "serialNumber"),
            ("chargingStation", "serial"),
            ("station", "serialNumber"),
            ("station", "serial"),
        )
        return (
            number_value is not None
            and bool(connector_number)
            and str(number_value) == connector_number
            and (
                serial_value is None
                or (bool(station_serial) and str(serial_value) == station_serial)
            )
        )

    def _active_session_match(self) -> tuple[dict[str, Any], bool]:
        if not self.coordinator.data:
            return {}, False
        sessions: object = self.coordinator.data.recent_sessions
        if not isinstance(sessions, list):
            return {}, False
        sessions = [session for session in sessions if isinstance(session, dict)]
        matched = [session for session in sessions if self._session_matches_connector(session)]
        if matched:
            return _newest_session(matched), True
        with_energy = [session for session in sessions if "energy" in session]
        if len(self.coordinator.connector_clients) == 1 and with_energy:
            return _newest_session(with_energy), False
        return {}, False


class ConnectorSessionEnergySensor(ConnectorSessionEntity, RestoreSensor):
    """Energy reported for the current or most recent cloud charging session."""

    # The duration changes on every update while charging; keep it out of history.
    _unrecorded_attributes = frozenset(
        {"session_queried_at", "duration_minutes", "duration_formatted"}
    )

    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_translation_key = "session_energy"

    def __init__(
        self,
        c: SmappeeCoordinator,
        api: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        uuid: str,
    ) -> None:
        SmappeeConnectorEntity.__init__(
            self, c, api, sid, station_uuid, uuid, unique_suffix="sensor:session_energy"
        )
        self.api_client = api
        self._reported_session: tuple[dict[str, Any], bool] | None = None

    @callback
    @override
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Change the entity ID in place: restored values do not depend on it."""
        super().async_entity_id_changed(old_entity_id)

    @override
    async def async_added_to_hass(self) -> None:
        """Resume from the last reported session, so a restart cannot step back."""
        await super().async_added_to_hass()
        last_data = await self.async_get_last_sensor_data()
        last_state = await self.async_get_last_state()
        energy = _coerce_float(last_data.native_value) if last_data else None
        raw_reset = (
            last_state.attributes.get(SensorEntityStateAttribute.LAST_RESET) if last_state else None
        )
        last_reset = dt_util.parse_datetime(raw_reset) if isinstance(raw_reset, str) else None
        if energy is not None and last_reset is not None and self._reported_session is None:
            restored = {"energy": energy, "from": int(last_reset.timestamp() * 1000)}
            self._reported_session = (restored, False)

    def _session_to_report(self) -> tuple[dict[str, Any], bool]:
        """Return the session to report, never stepping back to older data.

        A late Dashboard answer can still list the previous session, or an older
        energy value of the current one. With last_reset, reporting the previous
        session again would count its energy as a new cycle in the statistics.
        A record of the same session without energy keeps the last confirmed
        energy value.
        """
        session, matched = self._active_session_match()
        reported = self._reported_session
        if reported is not None:
            start = _session_ts_to_datetime(session.get("from"))
            reported_start = _session_ts_to_datetime(reported[0].get("from"))
            if start is not None and reported_start is not None:
                if start < reported_start:
                    return reported
                energy = _coerce_float(session.get("energy"))
                reported_energy = _coerce_float(reported[0].get("energy"))
                if start == reported_start and reported_energy is not None:
                    if energy is None:
                        # A record without energy must not erase the reference
                        # that stops a later, delayed answer from going back.
                        session = {**session, "energy": reported[0]["energy"]}
                    elif energy < reported_energy:
                        return reported
        if session:
            self._reported_session = (session, matched)
        return session, matched

    @property
    def _active_session_data(self) -> dict[str, Any]:
        return self._session_to_report()[0]

    @property
    @override
    def native_value(self) -> float | None:
        energy_kwh = self._active_session_data.get("energy")
        if energy_kwh is None:
            return None
        with suppress(TypeError, ValueError):
            return round(float(energy_kwh), 2)
        return None

    @property
    @override
    def last_reset(self) -> datetime | None:
        """Start of the reported session: every session counts again from zero.

        Without it, long-term statistics read the drop to zero at a new session
        as negative consumption.
        """
        return _session_ts_to_datetime(self._active_session_data.get("from"))

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the state attributes of the sensor."""
        session, connector_matched = self._session_to_report()
        queried_at = _session_ts_to_datetime(
            self.coordinator.session_queried_at(str(self.connector_uuid))
        )
        attrs: dict[str, Any] = {
            "session_queried_at": queried_at.isoformat() if queried_at else None
        }
        if not session:
            return attrs

        excluded = {
            "energy",
            "controller",
            "station",
            "address",
            "updateChannels",
            "rfidToken",
            "session_queried_at",
            "session_started_at",
            "session_ended_at",
        }
        if not connector_matched:
            excluded |= {"from", "to"}
        attrs.update({k: v for k, v in session.items() if k not in excluded})

        start_time = _session_ts_to_datetime(session.get("from"))
        end_time = _session_ts_to_datetime(session.get("to"))

        if connector_matched:
            attrs["session_started_at"] = start_time.isoformat() if start_time else None
            attrs["session_ended_at"] = end_time.isoformat() if end_time else None

        if connector_matched and start_time:
            attrs["from"] = start_time.isoformat()

            current_time = end_time if end_time else dt_util.now()
            duration = current_time - start_time

            # Keep duration in minutes for legacy/other purposes
            attrs["duration_minutes"] = round(duration.total_seconds() / 60.0, 1)

            # Use the new formatted duration (HH:MM:SS)
            attrs["duration_formatted"] = format_as_hms(duration)

        if connector_matched and end_time:
            attrs["to"] = end_time.isoformat()

        return attrs


class ConnectorSessionRfidSensor(ConnectorSessionEntity, SensorEntity):
    """RFID card of the running charging session, for example to identify the car."""

    _attr_translation_key = "session_rfid"
    # A card number is personal, and its state is kept in the history.
    _attr_entity_registry_enabled_default = False

    def __init__(
        self,
        c: SmappeeCoordinator,
        api: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        uuid: str,
    ) -> None:
        super().__init__(c, api, sid, station_uuid, uuid, unique_suffix="sensor:session_rfid")
        self.api_client = api

    @property
    @override
    def native_value(self) -> str | None:
        """Return the card, but never that of a session that already ended."""
        conn = self._conn_state
        if conn and (
            charging_session_phase(conn.session_state, conn.status_current, conn.session_cause)
            == "finished"
        ):
            # MQTT reports the end before the Dashboard session list does.
            return None
        session = self._active_session_match()[0]
        status = session.get("status")
        if isinstance(status, str) and status.strip():
            if charging_session_phase(status, None, None) == "finished":
                return None
        elif session.get("to"):
            return None
        card = session.get("rfid")
        if isinstance(card, bool) or not isinstance(card, str | int):
            return None
        return str(card).strip() or None
