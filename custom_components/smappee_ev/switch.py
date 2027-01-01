from __future__ import annotations

import asyncio
from collections.abc import Coroutine
import logging
from math import isfinite
from typing import Any, override

from aiohttp import ClientError
from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity, UpdateFailed

from .api.dashboard_client import SmappeeDashboardClient
from .api.device_handle import SmappeeDeviceHandle
from .api.errors import SmappeeError
from .const import DOMAIN, MANUFACTURER
from .coordinator import SmappeeCoordinator
from .entity import (
    SmappeeConnectorEntity,
    SmappeeSiteEntity,
    SmappeeStationRestEntity,
    register_site_entities,
)
from .helpers import anonymize_uuid, site_device_identifier
from .models.runtime_data import RuntimeMode, SmappeeEvConfigEntry, SmappeeSiteRuntime
from .models.state import IntegrationData, StationState
from .output_module import OutputCoordinator, OutputKey
from .registry import site_setting_unique_id
from .site_settings import (
    COMMAND_ERRORS,
    async_read_protection,
    dashboard_coord_for_site,
    service_failed,
)
from .state_updates import async_write, update_connector, update_station

_LOGGER = logging.getLogger(__name__)
PARALLEL_UPDATES = 1


# station_serial no longer needed; provided by base entity


def _charging_action_error(method_name: str, err: Exception) -> HomeAssistantError:
    """Return a translated error for a failed charging action, keeping HA errors as-is."""
    if isinstance(err, HomeAssistantError):
        return err
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="connector_service_failed",
        translation_placeholders={"method_name": method_name, "error": str(err)},
    )


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: SmappeeEvConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Smappee EV switches (multi-station)."""
    runtime = config_entry.runtime_data

    entities: list[SwitchEntity] = []
    dashboard = runtime.dashboard or runtime.api
    if (
        runtime.mode == RuntimeMode.NORMAL
        and isinstance(dashboard, SmappeeDashboardClient)
        and not dashboard.monitoring_only
    ):

        async def setup_outputs(
            sid: int, site: SmappeeSiteRuntime, initial: list[SwitchEntity] | None = None
        ) -> None:
            outputs = OutputCoordinator(hass, config_entry, sid, dashboard)
            site.output_coordinator = outputs
            parent = dr.async_get(hass).async_get_device_by_identifier(
                site_device_identifier(sid), config_entry.entry_id
            )
            known: set[OutputKey] = set()

            def new_outputs() -> list[OutputSwitch]:
                keys = [key for key in outputs.data if key not in known]
                known.update(keys)
                return [OutputSwitch(outputs, key, parent.id if parent else None) for key in keys]

            @callback
            def discovered() -> None:
                if outputs.enabled and outputs.last_update_success and (added := new_outputs()):
                    async_add_entities(added, False)

            await outputs.async_refresh()
            if not outputs.enabled:
                return
            if outputs.last_update_success:
                if initial is not None:
                    initial.extend(new_outputs())
                else:
                    discovered()
            else:
                outputs.retry_discovery()
            runtime.cleanup_callbacks.append(outputs.async_add_listener(discovered))

        for sid, site in runtime.sites.items():
            await setup_outputs(int(sid), site, entities)
        runtime.setup_outputs = setup_outputs

    register_site_entities(runtime, async_add_entities, _site_entities, entities)


def _site_entities(sid: int, site: SmappeeSiteRuntime) -> list[SwitchEntity]:
    entities: list[SwitchEntity] = []
    sid_int = int(sid)
    dashboard_coord = dashboard_coord_for_site(site)
    if dashboard_coord is not None:
        entities.append(
            SmappeeCapacityProtectionSwitch(
                coordinator=dashboard_coord,
                sid=sid_int,
                write_lock=site.capacity_protection_lock,
            )
        )
    for st_uuid, bucket in site.stations.items():
        coord: SmappeeCoordinator | None = bucket.station_coordinator
        st_client: SmappeeDeviceHandle | None = bucket.station_client
        conns: dict[str, SmappeeDeviceHandle] = {
            key: conn.connector_client for key, conn in bucket.connectors.items()
        }

        if coord is not None and st_client is not None and conns:
            # Station-level switch
            entities.append(
                SmappeeAvailabilitySwitch(
                    coordinator=coord,
                    api_client=st_client,
                    sid=sid_int,
                    station_uuid=st_uuid,
                )
            )
            entities.append(
                SmappeeOfflineChargingSwitch(
                    coordinator=coord,
                    api_client=st_client,
                    sid=sid_int,
                    station_uuid=st_uuid,
                    write_lock=bucket.offline_charging_lock,
                )
            )

            # Connector-level switches
            for cuuid, client in (conns or {}).items():
                entities.append(
                    SmappeeChargingSwitch(
                        coordinator=coord,
                        api_client=client,
                        sid=sid_int,
                        station_uuid=st_uuid,
                        connector_uuid=cuuid,
                    )
                )
    return entities


class OutputSwitch(CoordinatorEntity[OutputCoordinator], SwitchEntity):
    """Expose the Dashboard's logical action, including blocking actions."""

    _attr_has_entity_name = True

    def __init__(
        self, coordinator: OutputCoordinator, key: OutputKey, parent_id: str | None
    ) -> None:
        super().__init__(coordinator)
        self.key = key
        serial, cid = key
        identifier = coordinator.identifier(serial)
        control = coordinator.data[key]
        self._attr_unique_id = f"{identifier}:{cid}"
        self._attr_name = control.name
        self._attr_device_info = dr.DeviceInfo(
            identifiers={(DOMAIN, identifier)},
            name=f"Output Module {serial}",
            manufacturer=MANUFACTURER,
            model="Output Module",
            serial_number=serial,
            sw_version=control.firmware,
            via_device_id=parent_id,
        )

    @property
    @override
    def available(self) -> bool:
        return self.is_on is not None

    @property
    @override
    def is_on(self) -> bool | None:
        return self.coordinator.state(self.key)

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_state(self.key, True)

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_set_state(self.key, False)

    @override
    async def async_request_call[T](self, coro: Coroutine[Any, Any, T]) -> T:
        """Only output services bypass the platform semaphore during confirmation.

        The coordinator serializes the actual PUTs. Charger services continue
        using Entity.async_request_call and the existing PARALLEL_UPDATES limit.
        """
        return await coro


# ====================================================================================
# Charging ON/OFF (acts like a start/pause toggle on the connector)
# ====================================================================================


class SmappeeChargingSwitch(SmappeeConnectorEntity, SwitchEntity, RestoreEntity):
    """Switch to control start/pause charging on a specific connector."""

    _attr_has_entity_name = True
    _attr_translation_key = "evcc_charging"

    def __init__(
        self,
        *,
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
            unique_suffix="switch:charging",
        )
        self.api_client = api_client
        self._is_on = False

    # ---------- HA hooks ----------

    @property
    @override
    def is_on(self) -> bool:
        """Show last EVCC intent only (not physical session state)."""
        return self._is_on

    @callback
    @override
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Change the entity ID in place: restored values do not depend on it."""
        super().async_entity_id_changed(old_entity_id)

    @override
    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Restore last EVCC intent across restarts
        last = await self.async_get_last_state()
        if last is not None:
            self._is_on = last.state == "on"

    # ---------- Actions ----------

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        """Set charging mode to STANDARD via the configured API path."""
        try:
            _LOGGER.debug(
                "Charging switch ON -> STANDARD (sid=%s, uuid=%s)",
                self._sid,
                anonymize_uuid(self.connector_uuid),
            )
            await async_write(
                self.api_client.set_charging_mode("STANDARD"),
                self.coordinator.async_schedule_dashboard_refresh,
            )
            update_connector(self.coordinator, self.connector_uuid, selected_mode="STANDARD")
            self._is_on = True
            self.async_write_ha_state()
        except asyncio.CancelledError:
            raise
        except ConfigEntryAuthFailed:
            raise
        except (
            SmappeeError,
            ClientError,
            TimeoutError,
            HomeAssistantError,
            UpdateFailed,
            RuntimeError,
        ) as err:
            _LOGGER.warning(
                "Failed to start charging on %s: %s", anonymize_uuid(self.connector_uuid), err
            )
            self.async_write_ha_state()
            error = _charging_action_error("set_charging_mode", err)
            if error is err:
                raise
            raise error from err

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        """Pause charging via the configured API path."""
        try:
            _LOGGER.debug(
                "Charging switch OFF -> pause (sid=%s, uuid=%s)",
                self._sid,
                anonymize_uuid(self.connector_uuid),
            )
            await async_write(
                self.api_client.pause_charging(), self.coordinator.async_schedule_dashboard_refresh
            )
            self._is_on = False
            self.async_write_ha_state()
        except asyncio.CancelledError:
            raise
        except ConfigEntryAuthFailed:
            raise
        except (
            SmappeeError,
            ClientError,
            TimeoutError,
            HomeAssistantError,
            UpdateFailed,
            RuntimeError,
        ) as err:
            _LOGGER.warning(
                "Failed to pause charging on %s: %s", anonymize_uuid(self.connector_uuid), err
            )
            self.async_write_ha_state()
            error = _charging_action_error("pause_charging", err)
            if error is err:
                raise
            raise error from err


# ====================================================================================
# Availability ON/OFF (expose/take connector available for charging)
# ====================================================================================


class SmappeeAvailabilitySwitch(SmappeeStationRestEntity, SwitchEntity):
    """Switch to toggle station availability (acchargingstation action)."""

    _attr_has_entity_name = True
    _attr_translation_key = "station_available"

    def __init__(
        self,
        *,
        coordinator: SmappeeCoordinator,
        api_client: SmappeeDeviceHandle,  # <-- station client
        sid: int,
        station_uuid: str,
    ) -> None:
        SmappeeStationRestEntity.__init__(
            self,
            coordinator,
            sid,
            station_uuid,
            unique_suffix="switch:station_available",
        )
        self.api_client = api_client

    def _station_state(self) -> StationState | None:
        data: IntegrationData | None = self.coordinator.data
        return data.station if data else None

    @property
    @override
    def is_on(self) -> bool | None:
        """Return live availability, else the Dashboard's, else unknown.

        MQTT and confirmed commands are the live source. Until one of them
        reports, the Dashboard station details show the stored setting. Without
        either, the state is unknown rather than assumed available.
        """
        st = self._station_state()
        if st is None:
            return None
        if st.available is not None:
            return st.available
        return st.dashboard_available

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set_available(True)

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set_available(False)

    async def _set_available(self, value: bool) -> None:
        data: IntegrationData | None = self.coordinator.data
        st = self._station_state()
        if data is None or st is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="station_unavailable",
            )

        try:
            await async_write(
                self.api_client.set_available() if value else self.api_client.set_unavailable(),
                self.coordinator.async_schedule_dashboard_refresh,
            )
        except ConfigEntryAuthFailed:
            raise
        except (
            SmappeeError,
            ClientError,
            TimeoutError,
            HomeAssistantError,
            UpdateFailed,
            RuntimeError,
            ValueError,
        ) as err:
            _LOGGER.warning("Set station availability failed (sid=%s): %s", self._sid, err)
            if isinstance(err, HomeAssistantError):
                raise
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="station_service_failed",
                translation_placeholders={
                    "method_name": "set_available" if value else "set_unavailable",
                    "error": str(err),
                },
            ) from err

        update_station(self.coordinator, available=value)


class SmappeeOfflineChargingSwitch(SmappeeStationRestEntity, SwitchEntity):
    """Switch to toggle station-level offline charging/failsafe mode."""

    _attr_has_entity_name = True
    _attr_translation_key = "offline_charging"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        *,
        coordinator: SmappeeCoordinator,
        api_client: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        write_lock: asyncio.Lock | None = None,
    ) -> None:
        SmappeeStationRestEntity.__init__(
            self,
            coordinator,
            sid,
            station_uuid,
            unique_suffix="switch:offline_charging",
        )
        self.api_client = api_client
        self._write_lock = write_lock or asyncio.Lock()

    def _station_state(self) -> StationState | None:
        data: IntegrationData | None = self.coordinator.data
        return data.station if data else None

    @property
    @override
    def is_on(self) -> bool:
        st = self._station_state()
        return bool(getattr(st, "offline_charging_enabled", False)) if st else False

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set_offline_charging(True)

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set_offline_charging(False)

    async def _set_offline_charging(self, enabled: bool) -> None:
        # Both offline settings are written together in a single PATCH.
        async with self._write_lock:
            data: IntegrationData | None = self.coordinator.data
            st = self._station_state()
            if data is None or st is None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="station_unavailable",
                )

            try:
                # The write always carries failSafe. Read it now: a guess, or a value
                # changed in the app since the last refresh, would overwrite it.
                _, failsafe = await self.api_client.get_offline_charging_config()
                await async_write(
                    self.api_client.set_offline_charging_config(enabled, failsafe),
                    self.coordinator.async_schedule_dashboard_refresh,
                )
            except ConfigEntryAuthFailed:
                raise
            except (
                SmappeeError,
                ClientError,
                TimeoutError,
                HomeAssistantError,
                UpdateFailed,
                RuntimeError,
                ValueError,
            ) as err:
                _LOGGER.warning("Set offline charging failed (sid=%s): %s", self._sid, err)
                if isinstance(err, HomeAssistantError):
                    raise
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="station_service_failed",
                    translation_placeholders={
                        "method_name": "set_offline_charging_config",
                        "error": str(err),
                    },
                ) from err

            update_station(
                self.coordinator,
                offline_charging_enabled=enabled,
                offline_failsafe_current_a=failsafe,
            )


class SmappeeCapacityProtectionSwitch(SmappeeSiteEntity[SmappeeCoordinator], SwitchEntity):
    """Switch to toggle the site's Dashboard capacity protection."""

    _attr_has_entity_name = True
    _attr_translation_key = "capacity_protection"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self, *, coordinator: SmappeeCoordinator, sid: int, write_lock: asyncio.Lock
    ) -> None:
        SmappeeSiteEntity.__init__(
            self,
            coordinator,
            sid,
            unique_suffix="switch:capacity_protection",
        )
        self._attr_unique_id = site_setting_unique_id(sid, "capacity_protection", "switch")
        self._write_lock = write_lock

    def _station_state(self) -> StationState | None:
        data: IntegrationData | None = self.coordinator.data
        return data.station if data else None

    @property
    @override
    def available(self) -> bool:
        return bool(
            self._dashboard_available
            and super().available
            and getattr(self.coordinator, "dashboard_client", None)
            and self._station_state() is not None
        )

    @property
    @override
    def is_on(self) -> bool | None:
        """Return the state Smappee reported, or None while it is unknown."""
        st = self._station_state()
        return st.capacity_protection_active if st else None

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        await self._set_active(True)

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._set_active(False)

    async def _set_active(self, active: bool) -> None:
        dashboard = getattr(self.coordinator, "dashboard_client", None)
        if dashboard is None or self._station_state() is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="station_unavailable",
            )

        # The maximum capacity number writes the same Dashboard setting.
        async with self._write_lock:
            read = "async_get_capacity_protection"
            payload = await async_read_protection(dashboard, self._sid, read)
            limit = payload.get("capacityMaximumPower")
            if (
                isinstance(limit, bool)
                or not isinstance(limit, int | float)
                or not isfinite(limit)
                or limit < 0
            ):
                raise service_failed(read, "Dashboard did not report a valid maximum capacity")
            try:
                await async_write(
                    dashboard.async_set_capacity_protection(self._sid, active, limit),
                    self.coordinator.async_schedule_dashboard_refresh,
                )
            except COMMAND_ERRORS as err:
                raise service_failed("async_set_capacity_protection", err) from err
            update_station(
                self.coordinator,
                capacity_protection_active=active,
                capacity_maximum_power_kw=limit,
            )
