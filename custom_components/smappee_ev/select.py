from typing import override

from aiohttp import ClientError
from homeassistant.components.select import SelectEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity

from .api.device_handle import SmappeeDeviceHandle
from .api.errors import SmappeeError
from .const import CHARGING_MODES, DOMAIN
from .coordinator import SmappeeCoordinator
from .entity import SmappeeConnectorEntity, register_site_entities
from .models.runtime_data import SmappeeEvConfigEntry, SmappeeSiteRuntime
from .models.state import ConnectorState, IntegrationData
from .state_updates import async_write, update_connector

PARALLEL_UPDATES = 1
MODES = [mode.lower() for mode in CHARGING_MODES]


def _connector_action_error(method_name: str, err: BaseException) -> HomeAssistantError:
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
    runtime = config_entry.runtime_data

    entities: list[SelectEntity] = []
    register_site_entities(runtime, async_add_entities, _site_entities, entities)


def _site_entities(sid: int, site: SmappeeSiteRuntime) -> list[SelectEntity]:
    entities: list[SelectEntity] = []
    sid_int = int(sid)
    for st_uuid, bucket in site.stations.items():
        coord = bucket.station_coordinator
        if coord is None:
            continue
        conns = {key: conn.connector_client for key, conn in bucket.connectors.items()}

        for cuuid, client in (conns or {}).items():
            entities.append(
                SmappeeModeSelect(
                    coordinator=coord,
                    api_client=client,
                    sid=sid_int,
                    station_uuid=st_uuid,
                    connector_uuid=cuuid,
                )
            )
    return entities


class SmappeeModeSelect(SmappeeConnectorEntity, SelectEntity, RestoreEntity):
    """Home Assistant select entity for Smappee charging mode."""

    _attr_has_entity_name = True
    _attr_options = MODES
    _attr_translation_key = "charging_mode"

    def __init__(
        self,
        *,
        coordinator: SmappeeCoordinator,
        api_client: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
        connector_uuid: str,
    ):
        SmappeeConnectorEntity.__init__(
            self,
            coordinator,
            api_client,
            sid,
            station_uuid,
            connector_uuid,
            unique_suffix="select:charging_mode",
        )
        self.api_client = api_client

    def _state(self) -> ConnectorState | None:
        data: IntegrationData | None = self.coordinator.data
        return data.connectors.get(self._connector_uuid) if data else None

    @property
    @override
    def current_option(self) -> str | None:
        st = self._state()

        mode = getattr(st, "selected_mode", None) or getattr(st, "ui_mode_base", None)
        option = mode.lower() if mode else None
        return option if option in MODES else None

    @override
    async def async_select_option(self, option: str) -> None:
        try:
            await async_write(
                self.api_client.set_charging_mode(option.upper()),
                self.coordinator.async_schedule_dashboard_refresh,
            )
        except (SmappeeError, ClientError, TimeoutError, RuntimeError, ValueError) as err:
            raise _connector_action_error("set_charging_mode", err) from err
        update_connector(self.coordinator, self.connector_uuid, selected_mode=option)
        self.async_write_ha_state()

    @callback
    @override
    def async_entity_id_changed(self, old_entity_id: str) -> None:
        """Change the entity ID in place: restored values do not depend on it."""
        super().async_entity_id_changed(old_entity_id)

    @override
    async def async_added_to_hass(self) -> None:  # RestoreEntity
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if not last or last.state in (None, "unknown", "unavailable"):
            return
        restored = last.state
        if restored not in MODES:
            return
        st = self._state()
        updated_data = False
        if st and st.selected_mode is None:
            st.selected_mode = restored
            data = self.coordinator.data
            if data:
                self.coordinator.async_update_listeners()
                updated_data = True
        if not updated_data:
            if getattr(self, "platform", None) is not None:
                self.async_write_ha_state()
