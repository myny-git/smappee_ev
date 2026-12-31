"""The capacity protection switch and limit number share one Dashboard setting."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
import pytest

from custom_components.smappee_ev import number, switch
from custom_components.smappee_ev.api.errors import SmappeeConnectionError
from custom_components.smappee_ev.models.state import StationState
from custom_components.smappee_ev.registry import site_setting_unique_id
from tests.factories import (
    make_config_entry,
    make_runtime_data,
    make_site_runtime,
    make_station_client,
    make_station_coordinator,
    make_station_runtime,
)


class FakeDashboard:
    """Remember the setting like Smappee does, yielding during every request."""

    monitoring_only = False

    def __init__(self, active: bool, limit: float) -> None:
        self.setting = {"active": active, "capacityMaximumPower": limit}
        self.async_get_capacity_protection = AsyncMock(side_effect=self._get)
        self.async_set_capacity_protection = AsyncMock(side_effect=self._set)

    async def _get(self, sid):
        answer = dict(self.setting)
        await asyncio.sleep(0)
        return answer

    async def _set(self, sid, active, limit):
        await asyncio.sleep(0)
        self.setting = {"active": active, "capacityMaximumPower": limit}


async def _setup(hass, dashboard, *, active=None):
    """Set up both platforms for one site with two charging stations."""
    stations = {}
    for key in ("station-1", "station-2"):
        client = make_station_client(serial=key)
        coordinator = make_station_coordinator(
            station_client=client, station_state=StationState(capacity_protection_active=active)
        )
        coordinator.dashboard_client = dashboard
        coordinator.monitoring_only = False
        stations[key] = make_station_runtime(
            station_uuid=key, station_client=client, coordinator=coordinator
        )
    entry = make_config_entry(
        runtime_data=make_runtime_data(sites={1: make_site_runtime(stations=stations)})
    )
    entities = []
    for platform in (number, switch):
        add = MagicMock()
        await platform.async_setup_entry(hass, entry, add)
        entities.extend(add.call_args.args[0])
    return entities


def _only(entities, cls):
    (entity,) = [entity for entity in entities if isinstance(entity, cls)]
    return entity


async def _switch(hass, dashboard, **kwargs):
    return _only(await _setup(hass, dashboard, **kwargs), switch.SmappeeCapacityProtectionSwitch)


async def test_one_switch_per_site_with_two_stations(hass):
    entity = await _switch(hass, FakeDashboard(True, 5.1), active=True)

    assert entity.unique_id == "1:site-1:switch:capacity_protection"
    assert entity.translation_key == "capacity_protection"
    assert entity.entity_category is EntityCategory.CONFIG
    assert entity.available is True


def test_existing_site_setting_unique_ids_are_unchanged():
    assert site_setting_unique_id(1, "capacity_maximum_power") == (
        "1:site-1:number:capacity_maximum_power"
    )
    assert site_setting_unique_id(1, "overload_maximum_load") == (
        "1:site-1:number:overload_maximum_load"
    )


@pytest.mark.parametrize("state", [True, False, None])
async def test_switch_shows_the_reported_state_and_never_guesses(hass, state):
    entity = await _switch(hass, FakeDashboard(True, 5.1), active=state)

    assert entity.is_on is state


async def test_switch_without_station_data_is_unknown_and_refuses_to_write(hass):
    dashboard = FakeDashboard(True, 5.1)
    entity = await _switch(hass, dashboard, active=True)
    entity.coordinator.data = None

    assert entity.is_on is None
    assert entity.available is False
    with pytest.raises(HomeAssistantError) as caught:
        await entity.async_turn_off()

    assert caught.value.translation_key == "station_unavailable"
    dashboard.async_get_capacity_protection.assert_not_awaited()
    dashboard.async_set_capacity_protection.assert_not_awaited()


@pytest.mark.parametrize("target", [True, False])
async def test_switching_keeps_the_limit_smappee_reports_now(hass, target):
    dashboard = FakeDashboard(not target, 5.1)
    entity = await _switch(hass, dashboard, active=not target)
    station = entity.coordinator.data.station
    station.capacity_maximum_power_kw = 9.0  # Changed in the app since the last refresh.

    await (entity.async_turn_on() if target else entity.async_turn_off())

    dashboard.async_set_capacity_protection.assert_awaited_once_with(1, target, 5.1)
    assert entity.is_on is target
    assert station.capacity_maximum_power_kw == 5.1
    entity.coordinator.async_schedule_dashboard_refresh.assert_called_once_with()


@pytest.mark.parametrize(
    "answer",
    [
        SmappeeConnectionError("dashboard down"),
        None,
        {"active": True},
        *(
            {"active": True, "capacityMaximumPower": limit}
            for limit in (None, "high", True, -1, float("nan"))
        ),
    ],
)
async def test_switch_writes_nothing_without_a_valid_limit(hass, answer):
    dashboard = FakeDashboard(True, 5.1)
    dashboard.async_get_capacity_protection = AsyncMock(side_effect=[answer])
    entity = await _switch(hass, dashboard, active=True)

    with pytest.raises(HomeAssistantError) as caught:
        await entity.async_turn_off()

    assert caught.value.translation_key == "station_service_failed"
    dashboard.async_set_capacity_protection.assert_not_awaited()
    assert entity.is_on is True


async def test_failed_write_keeps_the_state_and_schedules_a_refresh(hass):
    dashboard = FakeDashboard(True, 5.1)
    dashboard.async_set_capacity_protection.side_effect = SmappeeConnectionError("lost")
    entity = await _switch(hass, dashboard, active=True)

    with pytest.raises(HomeAssistantError) as caught:
        await entity.async_turn_off()

    assert caught.value.translation_key == "station_service_failed"
    assert entity.is_on is True
    entity.coordinator.async_schedule_dashboard_refresh.assert_called_once_with()


@pytest.mark.parametrize("active", [True, False])
async def test_changing_the_limit_keeps_the_switch_state(hass, active):
    dashboard = FakeDashboard(active, 5.1)
    entities = await _setup(hass, dashboard)

    await _only(entities, number.SmappeeCapacityMaximumPowerNumber).async_set_native_value(7)

    assert dashboard.setting == {"active": active, "capacityMaximumPower": 7.0}
    assert _only(entities, switch.SmappeeCapacityProtectionSwitch).is_on is active


@pytest.mark.parametrize("number_first", [True, False])
async def test_simultaneous_number_and_switch_changes_are_both_kept(hass, number_first):
    dashboard = FakeDashboard(True, 5.1)
    entities = await _setup(hass, dashboard, active=True)
    limit = _only(entities, number.SmappeeCapacityMaximumPowerNumber)
    toggle = _only(entities, switch.SmappeeCapacityProtectionSwitch)

    actions = [limit.async_set_native_value(7), toggle.async_turn_off()]
    await asyncio.gather(*(actions if number_first else reversed(actions)))

    assert dashboard.setting == {"active": False, "capacityMaximumPower": 7.0}
    assert toggle.is_on is False
    assert limit.native_value == 7.0
