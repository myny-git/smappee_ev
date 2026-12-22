from __future__ import annotations

from collections.abc import Awaitable, Callable
from contextlib import suppress
import logging
from typing import Any, override

from aiohttp import ClientError
from homeassistant.components.number import (
    NumberDeviceClass,
    NumberEntity,
    NumberMode,
    RestoreNumber,
)
from homeassistant.const import UnitOfElectricCurrent, UnitOfPower, UnitOfRatio
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api.device_handle import SmappeeDeviceHandle
from .api.errors import SmappeeError
from .const import DEFAULT_MAX_CURRENT, DEFAULT_MIN_CURRENT, DOMAIN
from .coordinator import SmappeeCoordinator
from .entity import (
    SmappeeConnectorEntity,
    SmappeeSiteEntity,
    SmappeeStationRestEntity,
    chain_entity_id_changed,
)
from .models.runtime_data import SmappeeEvConfigEntry, SmappeeSiteRuntime
from .models.state import ConnectorState, DashboardObject, IntegrationData, StationState
from .registry import async_migrate_site_setting_ids, site_setting_unique_id
from .state_updates import async_write, update_connector, update_station

_LOGGER = logging.getLogger(__name__)
PARALLEL_UPDATES = 1


_COMMAND_ERRORS = (SmappeeError, ClientError, TimeoutError, RuntimeError, ValueError)


def _service_failed(method: str, err: object, *, connector: bool = False) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="connector_service_failed" if connector else "station_service_failed",
        translation_placeholders={"method_name": method, "error": str(err)},
    )


async def _async_number_write[T](
    action: Awaitable[T], refresh: Callable[[], None], method: str, *, connector: bool = False
) -> T:
    """Translate command failures while preserving authentication and cancellation."""
    try:
        return await async_write(action, refresh)
    except _COMMAND_ERRORS as err:
        raise _service_failed(method, err, connector=connector) from err


async def _async_protection_active(dashboard: Any, sid: int, method: str) -> bool:
    """Return whether a protection is on right now, read from Smappee.

    The Dashboard write always carries ``active``. A guess, or a value cached
    since the last refresh, would switch the protection on or off as a side
    effect of changing its limit, for example after it was changed in the app.
    """
    if getattr(dashboard, "monitoring_only", False) is True:
        # The write is refused anyway; do not spend a cloud request first.
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="mqtt_only")
    try:
        payload: DashboardObject | None = await getattr(dashboard, method)(sid)
    except _COMMAND_ERRORS as err:
        raise _service_failed(method, err) from err
    active = payload.get("active") if isinstance(payload, dict) else None
    if not isinstance(active, bool):
        raise _service_failed(method, "Dashboard did not report whether the protection is on")
    return active


async def _async_offline_charging_config(api_client: SmappeeDeviceHandle) -> tuple[bool, int]:
    """Read the offline charging settings, translating failures for the UI."""
    try:
        return await api_client.get_offline_charging_config()
    except _COMMAND_ERRORS as err:
        raise _service_failed("get_offline_charging_config", err) from err


def _dashboard_coord_for_site(site: SmappeeSiteRuntime) -> SmappeeCoordinator | None:
    """Return a station coordinator that can serve site-scoped Dashboard settings."""
    for bucket in site.stations.values():
        coord = bucket.station_coordinator
        if coord is not None and getattr(coord, "dashboard_client", None) is not None:
            return coord
    return None


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: SmappeeEvConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Smappee EV number entities (multi-station)."""
    async_migrate_site_setting_ids(hass, config_entry)
    runtime = config_entry.runtime_data

    entities: list[NumberEntity] = []
    for sid, site in (runtime.sites or {}).items():
        sid_int = int(sid)
        dashboard_coord = _dashboard_coord_for_site(site)
        if dashboard_coord is not None:
            entities.append(
                SmappeeCapacityMaximumPowerNumber(
                    coordinator=dashboard_coord,
                    sid=sid_int,
                )
            )
            entities.append(
                SmappeeOverloadMaximumLoadNumber(
                    coordinator=dashboard_coord,
                    sid=sid_int,
                )
            )

        for st_uuid, bucket in site.stations.items():
            coord = bucket.station_coordinator
            if coord is None:
                continue
            conns = {key: conn.connector_client for key, conn in bucket.connectors.items()}

            if getattr(coord, "dashboard_client", None) is not None:
                st_client: SmappeeDeviceHandle | None = bucket.station_client or getattr(
                    coord, "station_client", None
                )
                if st_client is not None:
                    entities.append(
                        SmappeeOfflineFailsafeCurrentNumber(
                            coordinator=coord,
                            api_client=st_client,
                            sid=sid_int,
                            station_uuid=st_uuid,
                        )
                    )

            # Per connector
            for cuuid, client in (conns or {}).items():
                entities.append(
                    SmappeeCombinedCurrentSlider(
                        coordinator=coord,
                        api_client=client,
                        sid=sid_int,
                        station_uuid=st_uuid,
                        connector_uuid=cuuid,
                    )
                )
                entities.append(
                    SmappeeConnectorMaxCurrentNumber(
                        coordinator=coord,
                        api_client=client,
                        sid=sid_int,
                        station_uuid=st_uuid,
                        connector_uuid=cuuid,
                    )
                )
                entities.append(
                    SmappeeMinSurplusPctNumber(
                        coordinator=coord,
                        api_client=client,
                        sid=sid_int,
                        station_uuid=st_uuid,
                        connector_uuid=cuuid,
                    )
                )

    async_add_entities(entities, False)


class _BaseNumber(RestoreNumber):
    _attr_has_entity_name = True
    _attr_mode = NumberMode.SLIDER

    def _post_init(self, unit: str, min_value: float, max_value: float, step: float) -> None:
        self._attr_native_unit_of_measurement = unit
        self._attr_native_min_value = min_value
        self._attr_native_max_value = max_value
        self._attr_native_step = step


class SmappeeCombinedCurrentSlider(SmappeeConnectorEntity, _BaseNumber):
    """Combined slider showing current (A), with percentage in attributes."""

    _attr_device_class = NumberDeviceClass.CURRENT
    _attr_translation_key = "max_charging_speed"

    def __init__(
        self,
        *,
        coordinator: SmappeeCoordinator,
        api_client: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        connector_uuid: str,
    ) -> None:
        data: IntegrationData | None = coordinator.data
        st: ConnectorState | None = data.connectors.get(connector_uuid) if data else None

        min_current = st.min_current if st else 6
        max_current = st.max_current if st else 32

        SmappeeConnectorEntity.__init__(
            self,
            coordinator,
            api_client,
            sid,
            station_uuid,
            connector_uuid,
            unique_suffix="number:current",
        )
        self.api_client = api_client
        self._post_init(UnitOfElectricCurrent.AMPERE, float(min_current), float(max_current), 0.1)

    def _state(self) -> ConnectorState | None:
        data: IntegrationData | None = self.coordinator.data
        return data.connectors.get(self.connector_uuid) if data else None

    @property
    @override
    def native_value(self) -> float | None:
        st = self._state()
        if not st:
            return None
        if st.selected_current_limit is not None:
            return round(
                max(
                    float(st.min_current),
                    min(float(st.max_current), float(st.selected_current_limit)),
                ),
                1,
            )
        if st.max_current <= st.min_current:
            return round(float(st.min_current), 1)
        rng = st.max_current - st.min_current
        pct = st.selected_percentage_limit or 0
        cur = st.min_current + (float(pct) / 100.0) * rng
        return round(max(float(st.min_current), min(float(st.max_current), cur)), 1)

    @property
    @override
    def extra_state_attributes(self) -> dict[str, Any]:
        st = self._state()
        if not st:
            return {}
        cur = self.native_value
        if cur is None:
            cur = float(st.min_current)
        if st.max_current <= st.min_current:
            return {
                "percentage": None,
                "percentage_formatted": "\u2014",
                "fixed_range": True,
            }
        rng = st.max_current - st.min_current
        pct = int(round((cur - st.min_current) * 100.0 / rng))
        return {"percentage": pct, "percentage_formatted": f"{pct}%", "fixed_range": False}

    @override
    async def async_set_native_value(self, value: float) -> None:
        st = self._state()
        if not st:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="connector_service_failed",
                translation_placeholders={
                    "method_name": "set_current",
                    "error": "connector state is unavailable",
                },
            )
        min_c, max_c = st.min_current, st.max_current
        cur_float, pct_int = await _async_number_write(
            self.api_client.set_current(value, min_current=int(min_c), max_current=int(max_c)),
            self.coordinator.async_schedule_dashboard_refresh,
            "set_current",
            connector=True,
        )
        update_connector(
            self.coordinator,
            self.connector_uuid,
            selected_current_limit=cur_float,
            selected_percentage_limit=pct_int,
        )

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        st = self._state()
        if st:
            new_min = float(st.min_current)
            new_max = float(st.max_current)

            old_min = self._attr_native_min_value
            old_max = self._attr_native_max_value
            if new_max < new_min:
                new_max = new_min
            if old_min != new_min:
                self._attr_native_min_value = new_min
            if old_max != new_max:
                self._attr_native_max_value = new_max
            if old_min != new_min or old_max != new_max:
                _LOGGER.debug(
                    "Updated slider range to %.1f-%.1f A (was %.1f-%.1f)",
                    new_min,
                    new_max,
                    old_min,
                    old_max,
                )

        super()._handle_coordinator_update()

    @callback
    @override
    def async_entity_id_changed(  # type: ignore[misc,unused-ignore]  # base hook: HA 2026.12+
        self, old_entity_id: str
    ) -> None:
        """Change the entity ID in place: restored values do not depend on it."""
        chain_entity_id_changed(super(), old_entity_id)

    @override
    async def async_added_to_hass(self) -> None:  # RestoreEntity
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if not last or last.native_value is None:
            return
        restored = None
        with suppress(TypeError, ValueError):
            restored = round(float(last.native_value), 1)
        if restored is None:
            return
        updated_data = False
        st = self._state()
        if st:
            # Only restore when the API has not provided either representation.
            if st.selected_current_limit is None and st.selected_percentage_limit is None:
                st.selected_current_limit = restored
                # Derive percentage if range known
                if st.max_current > st.min_current:
                    rng = st.max_current - st.min_current
                    pct = int(round((restored - st.min_current) * 100.0 / rng))
                    st.selected_percentage_limit = max(0, min(100, pct))
                data = self.coordinator.data
                if data:
                    self.coordinator.async_update_listeners()
                    updated_data = True
        if not updated_data:
            if getattr(self, "platform", None) is not None:
                self.async_write_ha_state()


class SmappeeConnectorMaxCurrentNumber(SmappeeConnectorEntity, _BaseNumber):
    """Connector configuration maximum current."""

    _attr_device_class = NumberDeviceClass.CURRENT
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "connector_max_current"

    def __init__(
        self,
        coordinator: SmappeeCoordinator,
        api_client: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        connector_uuid: str,
    ) -> None:
        SmappeeConnectorEntity.__init__(
            self,
            coordinator,
            api_client,
            sid,
            station_uuid,
            connector_uuid,
            unique_suffix="number:connector_max_current",
        )
        self.api_client = api_client
        data: IntegrationData | None = coordinator.data
        st: ConnectorState | None = data.connectors.get(connector_uuid) if data else None
        min_current = st.min_current if st else DEFAULT_MIN_CURRENT
        self._post_init(
            UnitOfElectricCurrent.AMPERE,
            float(min_current),
            float(DEFAULT_MAX_CURRENT),
            1,
        )

    def _state(self) -> ConnectorState | None:
        data: IntegrationData | None = self.coordinator.data
        return data.connectors.get(self.connector_uuid) if data else None

    @property
    @override
    def native_value(self) -> int | None:
        st = self._state()
        value = getattr(st, "max_current", None) if st else None
        return int(value) if value is not None else None

    @callback
    @override
    def _handle_coordinator_update(self) -> None:
        st = self._state()
        if st and st.min_current is not None:
            self._attr_native_min_value = float(st.min_current)
        super()._handle_coordinator_update()

    @override
    async def async_set_native_value(self, value: float) -> None:
        st = self._state()
        if not st:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="connector_service_failed",
                translation_placeholders={
                    "method_name": "set_connector_max_current",
                    "error": "connector state is unavailable",
                },
            )
        min_current = int(st.min_current or DEFAULT_MIN_CURRENT)
        amps = max(min_current, min(DEFAULT_MAX_CURRENT, int(round(value))))
        await _async_number_write(
            self.api_client.set_connector_max_current(amps),
            self.coordinator.async_schedule_dashboard_refresh,
            "set_connector_max_current",
            connector=True,
        )
        current = self._state()
        if current is not None:
            update_connector(
                self.coordinator,
                self.connector_uuid,
                max_current=max(current.min_current, amps),
                selected_current_limit=min(float(current.selected_current_limit), float(amps))
                if current.selected_current_limit is not None
                else None,
            )


class SmappeeMinSurplusPctNumber(SmappeeConnectorEntity, _BaseNumber):
    """Min surplus percentage (connector-level)."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "min_surpluspct"

    def __init__(
        self,
        coordinator: SmappeeCoordinator,
        api_client: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        connector_uuid: str,
    ) -> None:
        SmappeeConnectorEntity.__init__(
            self,
            coordinator,
            api_client,
            sid,
            station_uuid,
            connector_uuid,
            unique_suffix="number:min_surpluspct",
        )
        self.api_client = api_client
        self._post_init(UnitOfRatio.PERCENTAGE, 0, 100, 1)

    def _state(self) -> ConnectorState | None:
        data: IntegrationData | None = self.coordinator.data
        return data.connectors.get(self.connector_uuid) if data else None

    @property
    @override
    def native_value(self) -> int | None:
        st = self._state()
        if not st or st.min_surpluspct is None:
            return None
        return int(st.min_surpluspct)

    @override
    async def async_set_native_value(self, value: float) -> None:
        await _async_number_write(
            self.api_client.set_min_surpluspct(int(value)),
            self.coordinator.async_schedule_dashboard_refresh,
            "set_min_surpluspct",
            connector=True,
        )
        update_connector(self.coordinator, self.connector_uuid, min_surpluspct=int(value))

    @callback
    @override
    def async_entity_id_changed(  # type: ignore[misc,unused-ignore]  # base hook: HA 2026.12+
        self, old_entity_id: str
    ) -> None:
        """Change the entity ID in place: restored values do not depend on it."""
        chain_entity_id_changed(super(), old_entity_id)

    @override
    async def async_added_to_hass(self) -> None:  # RestoreEntity
        await super().async_added_to_hass()
        last = await self.async_get_last_number_data()
        if not last or last.native_value is None:
            return
        restored = None
        with suppress(TypeError, ValueError):
            restored = int(float(last.native_value))
        if restored is None:
            return
        st = self._state()
        updated_data = False
        if st and st.min_surpluspct is None:
            st.min_surpluspct = restored
            data = self.coordinator.data
            if data:
                self.coordinator.async_update_listeners()
                updated_data = True
        if not updated_data:
            if getattr(self, "platform", None) is not None:
                self.async_write_ha_state()


class SmappeeCapacityMaximumPowerNumber(SmappeeSiteEntity[SmappeeCoordinator], _BaseNumber):
    """Dashboard capacity protection maximum power setting."""

    _attr_device_class = NumberDeviceClass.POWER
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "capacity_maximum_power"

    def __init__(
        self,
        *,
        coordinator: SmappeeCoordinator,
        sid: int,
        station_uuid: str | None = None,
    ) -> None:
        SmappeeSiteEntity.__init__(
            self,
            coordinator,
            sid,
            unique_suffix="number:capacity_maximum_power",
        )
        self._attr_unique_id = site_setting_unique_id(sid, "capacity_maximum_power")
        self._post_init(UnitOfPower.KILO_WATT, 0, 25, 0.1)

    def _station_state(self) -> StationState | None:
        """Return the current station state."""
        data: IntegrationData | None = self.coordinator.data
        return data.station if data else None

    @property
    @override
    def available(self) -> bool:
        st = self._station_state()
        return bool(
            self._dashboard_available
            and super().available
            and getattr(self.coordinator, "dashboard_client", None)
            and st is not None
        )

    @property
    @override
    def native_value(self) -> float | None:
        st = self._station_state()
        value = getattr(st, "capacity_maximum_power_kw", None) if st else None
        return round(float(value), 1) if value is not None else None

    @override
    async def async_set_native_value(self, value: float) -> None:
        dashboard = getattr(self.coordinator, "dashboard_client", None)
        data = self.coordinator.data
        st = self._station_state()
        if dashboard is None or data is None or st is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="station_unavailable",
            )
        power_kw = round(max(0.0, float(value)), 1)
        active = await _async_protection_active(
            dashboard, self._sid, "async_get_capacity_protection"
        )
        await _async_number_write(
            dashboard.async_set_capacity_protection(self._sid, active, power_kw),
            self.coordinator.async_schedule_dashboard_refresh,
            "async_set_capacity_protection",
        )
        # Show the on/off state Smappee just reported and the write confirmed.
        update_station(
            self.coordinator,
            capacity_maximum_power_kw=power_kw,
            capacity_protection_active=active,
        )


class SmappeeOverloadMaximumLoadNumber(SmappeeSiteEntity[SmappeeCoordinator], _BaseNumber):
    """Dashboard overload protection maximum load setting."""

    _attr_device_class = NumberDeviceClass.CURRENT
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "overload_maximum_load"

    def __init__(
        self,
        *,
        coordinator: SmappeeCoordinator,
        sid: int,
        station_uuid: str | None = None,
    ) -> None:
        SmappeeSiteEntity.__init__(
            self,
            coordinator,
            sid,
            unique_suffix="number:overload_maximum_load",
        )
        self._attr_unique_id = site_setting_unique_id(sid, "overload_maximum_load")
        self._post_init(UnitOfElectricCurrent.AMPERE, 0, 80, 1)

    def _station_state(self) -> StationState | None:
        """Return the current station state."""
        data: IntegrationData | None = self.coordinator.data
        return data.station if data else None

    @property
    @override
    def available(self) -> bool:
        st = self._station_state()
        return bool(
            self._dashboard_available
            and super().available
            and getattr(self.coordinator, "dashboard_client", None)
            and st is not None
        )

    @property
    @override
    def native_value(self) -> int | None:
        st = self._station_state()
        value = getattr(st, "overload_maximum_load_a", None) if st else None
        return int(value) if value is not None else None

    @override
    async def async_set_native_value(self, value: float) -> None:
        dashboard = getattr(self.coordinator, "dashboard_client", None)
        data = self.coordinator.data
        st = self._station_state()
        if dashboard is None or data is None or st is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="station_unavailable",
            )
        maximum_load_a = max(0, int(round(value)))
        active = await _async_protection_active(
            dashboard, self._sid, "async_get_overload_protection"
        )
        await _async_number_write(
            dashboard.async_set_overload_protection(self._sid, active, maximum_load_a),
            self.coordinator.async_schedule_dashboard_refresh,
            "async_set_overload_protection",
        )
        update_station(
            self.coordinator,
            overload_maximum_load_a=maximum_load_a,
            overload_protection_active=active,
        )


class SmappeeOfflineFailsafeCurrentNumber(SmappeeStationRestEntity, _BaseNumber):
    """Station-level offline charging failsafe current."""

    _attr_device_class = NumberDeviceClass.CURRENT
    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "offline_failsafe_current"

    def __init__(
        self,
        *,
        coordinator: SmappeeCoordinator,
        api_client: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
    ) -> None:
        SmappeeStationRestEntity.__init__(
            self,
            coordinator,
            sid,
            station_uuid,
            unique_suffix="number:offline_failsafe_current",
        )
        self.api_client = api_client
        self._post_init(UnitOfElectricCurrent.AMPERE, 0, 32, 1)

    def _station_state(self) -> StationState | None:
        data: IntegrationData | None = self.coordinator.data
        return data.station if data else None

    @property
    @override
    def available(self) -> bool:
        st = self._station_state()
        return bool(
            self._dashboard_available
            and super().available
            and getattr(self.coordinator, "dashboard_client", None)
            and st is not None
            and st.offline_charging_enabled is True
        )

    @property
    @override
    def native_value(self) -> int | None:
        st = self._station_state()
        value = getattr(st, "offline_failsafe_current_a", None) if st else None
        return int(value) if value is not None else None

    @override
    async def async_set_native_value(self, value: float) -> None:
        data = self.coordinator.data
        st = self._station_state()
        if data is None or st is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="station_unavailable",
            )
        failsafe = max(0, int(round(value)))
        # The write also carries "enabled"; read it now rather than trusting a
        # value that may have changed in the app since the last refresh.
        enabled, _ = await _async_offline_charging_config(self.api_client)
        await _async_number_write(
            self.api_client.set_offline_charging_config(enabled, failsafe),
            self.coordinator.async_schedule_dashboard_refresh,
            "set_offline_charging_config",
        )
        update_station(
            self.coordinator, offline_charging_enabled=enabled, offline_failsafe_current_a=failsafe
        )
