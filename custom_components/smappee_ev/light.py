from __future__ import annotations

from typing import Any, override

from aiohttp import ClientError
from homeassistant.components.light import ColorMode, LightEntity, LightServiceArgument
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .api.device_handle import SmappeeDeviceHandle
from .api.errors import SmappeeError
from .const import DEFAULT_LED_BRIGHTNESS
from .coordinator import SmappeeCoordinator
from .entity import SmappeeLedEntity, register_site_entities
from .helpers import station_action_error
from .models.runtime_data import SmappeeEvConfigEntry, SmappeeSiteRuntime
from .models.state import IntegrationData
from .state_updates import async_write, update_station

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: SmappeeEvConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Smappee EV light entities."""
    runtime = config_entry.runtime_data

    entities: list[LightEntity] = []
    register_site_entities(runtime, async_add_entities, _site_entities, entities)


def _site_entities(sid: int, site: SmappeeSiteRuntime) -> list[LightEntity]:
    entities: list[LightEntity] = []
    sid_int = int(sid)
    for st_uuid, bucket in site.stations.items():
        coord = bucket.station_coordinator
        st_client = bucket.station_client
        if coord is None or st_client is None:
            continue
        if bucket.connectors:
            entities.append(
                SmappeeLedLight(
                    coordinator=coord,
                    api_client=st_client,
                    sid=sid_int,
                    station_uuid=st_uuid,
                )
            )
    return entities


class SmappeeLedLight(SmappeeLedEntity, LightEntity):
    """Dimmable LED ring on the Smappee EV charger."""

    _attr_color_mode = ColorMode.BRIGHTNESS
    _attr_supported_color_modes = {ColorMode.BRIGHTNESS}
    _attr_translation_key = "led"

    def __init__(
        self,
        *,
        coordinator: SmappeeCoordinator,
        api_client: SmappeeDeviceHandle,
        sid: int,
        station_uuid: str,
    ) -> None:
        SmappeeLedEntity.__init__(
            self,
            coordinator,
            sid,
            station_uuid,
            unique_suffix="light:led",
        )
        self.api_client = api_client
        self._last_nonzero_brightness: int | None = None

    def _station_brightness(self) -> int | None:
        data: IntegrationData | None = self.coordinator.data
        if not data or not data.station or data.station.led_brightness is None:
            return None
        brightness = max(0, min(100, int(data.station.led_brightness)))
        if brightness > 0:
            self._last_nonzero_brightness = brightness
        return brightness

    @property
    @override
    def is_on(self) -> bool | None:
        brightness = self._station_brightness()
        if brightness is None:
            return None
        return brightness > 0

    @property
    @override
    def brightness(self) -> int | None:
        brightness = self._station_brightness()
        if not brightness:
            return None
        return round(brightness / 100 * 255)

    @override
    async def async_turn_on(self, **kwargs: Any) -> None:
        if LightServiceArgument.BRIGHTNESS in kwargs:
            brightness = int(round((int(kwargs[LightServiceArgument.BRIGHTNESS]) / 255) * 100))
        else:
            current = self._station_brightness()
            brightness = (
                current
                if current and current > 0
                else self._last_nonzero_brightness or DEFAULT_LED_BRIGHTNESS
            )

        await self._set_brightness(max(1, min(100, brightness)))

    @override
    async def async_turn_off(self, **kwargs: Any) -> None:
        brightness = self._station_brightness()
        if brightness and brightness > 0:
            self._last_nonzero_brightness = brightness
        await self._set_brightness(0)

    async def _set_brightness(self, brightness: int) -> None:
        try:
            await async_write(
                self.api_client.set_brightness(brightness),
                self.coordinator.async_schedule_dashboard_refresh,
            )
        except (SmappeeError, ClientError, TimeoutError, RuntimeError, ValueError) as err:
            raise station_action_error("set_brightness", err) from err
        if brightness > 0:
            self._last_nonzero_brightness = brightness
        update_station(self.coordinator, led_brightness=brightness)
