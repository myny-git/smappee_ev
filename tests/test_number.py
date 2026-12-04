"""Comprehensive tests for number.py: SmappeeCombinedCurrentSlider and SmappeeMinSurplusPctNumber."""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.number import NumberEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity import EntityCategory
import pytest

from custom_components.smappee_ev.api.device_handle import SmappeeDeviceHandle
from custom_components.smappee_ev.const import DOMAIN
from custom_components.smappee_ev.coordinator import SmappeeCoordinator
from custom_components.smappee_ev.models.runtime_data import RuntimeData
from custom_components.smappee_ev.models.state import ConnectorState, IntegrationData, StationState
from custom_components.smappee_ev.number import (
    SmappeeCapacityMaximumPowerNumber,
    SmappeeCombinedCurrentSlider,
    SmappeeConnectorMaxCurrentNumber,
    SmappeeMinSurplusPctNumber,
    SmappeeOfflineFailsafeCurrentNumber,
    SmappeeOverloadMaximumLoadNumber,
    async_setup_entry,
)
from tests.factories import make_connector_runtime, make_site_runtime, make_station_runtime
from tests.ha_common import device_info_fields


@pytest.mark.parametrize(
    "entity_cls",
    [SmappeeCapacityMaximumPowerNumber, SmappeeOverloadMaximumLoadNumber],
)
def test_site_dashboard_numbers_remain_available_when_power_is_stale(entity_cls):
    """Dashboard settings must not depend on site power MQTT freshness."""
    coordinator = MagicMock(spec=SmappeeCoordinator)
    coordinator.last_update_success = True
    coordinator.last_real_power_rx = datetime.now(UTC) - timedelta(hours=1)
    coordinator.dashboard_client = MagicMock()
    coordinator.data = IntegrationData(station=StationState(), connectors={})
    coordinator.station_client = MagicMock(spec=SmappeeDeviceHandle)
    coordinator.station_client.charging_station_serial = "STATION123"

    entity = entity_cls(coordinator=coordinator, sid=12345)

    assert entity.available is True


@pytest.fixture
def connector_state():
    return ConnectorState(
        connector_number=1,
        session_state="Charging",
        selected_current_limit=16,
        selected_percentage_limit=50,
        selected_mode="STANDARD",
        min_current=6,
        max_current=32,
        min_surpluspct=20,
    )


@pytest.fixture
def station_state():
    return StationState(led_brightness=70, available=True)


@pytest.fixture
def integration_data(connector_state, station_state):
    return IntegrationData(
        station=station_state,
        connectors={"uuid": connector_state},
    )


@pytest.fixture
def coordinator(integration_data):
    coord = MagicMock(spec=SmappeeCoordinator)
    coord.data = integration_data
    coord.async_update_listeners = MagicMock()
    coord.async_schedule_dashboard_refresh = MagicMock()
    return coord


@pytest.fixture
def api_client():
    client = MagicMock(spec=SmappeeDeviceHandle)
    client.set_current = AsyncMock(return_value=(16, 50))
    client.start_charging = AsyncMock(return_value=(6, 100))
    client.set_brightness = AsyncMock()
    client.set_min_surpluspct = AsyncMock()
    client.set_connector_max_current = AsyncMock()
    client.get_offline_charging_config = AsyncMock(return_value=(True, 6))
    return client


@pytest.fixture
def dashboard_client():
    client = MagicMock()
    client.async_get_capacity_protection = AsyncMock(return_value={"active": True})
    client.async_get_overload_protection = AsyncMock(return_value={"active": True})
    client.async_set_capacity_protection = AsyncMock()
    client.async_set_overload_protection = AsyncMock()
    return client


# --- SmappeeCombinedCurrentSlider ---
def test_current_slider_native_value(coordinator, api_client):
    slider = SmappeeCombinedCurrentSlider(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
        connector_uuid="uuid",
    )
    assert slider.native_value == 16
    attrs = slider.extra_state_attributes
    assert attrs["percentage"] == 38
    assert attrs["percentage_formatted"] == "38%"
    assert attrs["fixed_range"] is False


@pytest.mark.asyncio
async def test_current_slider_set_native_value(coordinator, api_client):
    slider = SmappeeCombinedCurrentSlider(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
        connector_uuid="uuid",
    )
    # Test normal range - mock returns (16.0, 50) simulating 50% of 6-32A range
    state = slider._state()
    state.max_current = 32
    state.min_current = 6
    state.selected_current_limit = None
    state.selected_percentage_limit = None
    api_client.set_current = AsyncMock(return_value=(16.0, 50))
    await slider.async_set_native_value(20)
    assert state.selected_current_limit == 16.0
    assert state.selected_percentage_limit == 50
    coordinator.async_update_listeners.assert_called_once_with()
    # Test fixed range - mock returns (6.0, 100) for 100% of fixed 6-6A range
    coordinator.async_update_listeners.reset_mock()
    state.max_current = 6
    state.min_current = 6
    api_client.set_current = AsyncMock(return_value=(6.0, 100))
    await slider.async_set_native_value(6)
    assert state.selected_current_limit == 6.0
    assert state.selected_percentage_limit == 100
    coordinator.async_update_listeners.assert_called_once_with()


def test_current_slider_derives_value_from_percentage(coordinator, api_client):
    state = coordinator.data.connectors["uuid"]
    state.selected_current_limit = None
    state.selected_percentage_limit = 25
    slider = SmappeeCombinedCurrentSlider(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
        connector_uuid="uuid",
    )

    assert slider.native_value == 12.5
    assert slider.extra_state_attributes == {
        "percentage": 25,
        "percentage_formatted": "25%",
        "fixed_range": False,
    }


def test_current_slider_clamps_explicit_value_to_configured_max(coordinator, api_client):
    state = coordinator.data.connectors["uuid"]
    state.min_current = 6
    state.max_current = 16
    state.selected_current_limit = 20
    slider = SmappeeCombinedCurrentSlider(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
        connector_uuid="uuid",
    )

    assert slider.native_value == 16


@pytest.mark.asyncio
async def test_connector_max_current_number_updates_config_without_charging_limit_action(
    coordinator, api_client
):
    state = coordinator.data.connectors["uuid"]
    state.min_current = 6
    state.max_current = 32
    state.selected_current_limit = 20
    number = SmappeeConnectorMaxCurrentNumber(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
        connector_uuid="uuid",
    )

    await number.async_set_native_value(16)

    api_client.set_connector_max_current.assert_awaited_once_with(16)
    api_client.set_current.assert_not_awaited()
    assert state.max_current == 16
    assert state.selected_current_limit == 16
    coordinator.async_update_listeners.assert_called_once_with()
    coordinator.async_schedule_dashboard_refresh.assert_called_once_with()


@pytest.mark.asyncio
async def test_connector_max_current_number_clamps_to_live_range(coordinator, api_client):
    state = coordinator.data.connectors["uuid"]
    state.min_current = 8
    state.max_current = 20
    state.selected_current_limit = 18
    number = SmappeeConnectorMaxCurrentNumber(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
        connector_uuid="uuid",
    )

    await number.async_set_native_value(4)

    api_client.set_connector_max_current.assert_awaited_once_with(8)
    assert state.max_current == 8
    assert state.selected_current_limit == 8


def test_connector_max_current_number_updates_live_minimum_from_coordinator(
    coordinator, api_client
):
    state = coordinator.data.connectors["uuid"]
    state.min_current = 6
    number = SmappeeConnectorMaxCurrentNumber(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
        connector_uuid="uuid",
    )
    assert number.native_min_value == 6

    state.min_current = 10

    with patch.object(SmappeeConnectorMaxCurrentNumber.__mro__[1], "_handle_coordinator_update"):
        number._handle_coordinator_update()

    assert number.native_min_value == 10


@pytest.mark.asyncio
async def test_connector_max_current_number_missing_state_raises(coordinator, api_client):
    coordinator.data = None
    number = SmappeeConnectorMaxCurrentNumber(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
        connector_uuid="uuid",
    )

    with pytest.raises(HomeAssistantError):
        await number.async_set_native_value(16)

    api_client.set_connector_max_current.assert_not_awaited()


@pytest.mark.asyncio
async def test_connector_max_current_number_api_error_preserves_state(coordinator, api_client):
    state = coordinator.data.connectors["uuid"]
    state.max_current = 32
    state.selected_current_limit = 20
    api_client.set_connector_max_current.side_effect = RuntimeError("dashboard down")
    number = SmappeeConnectorMaxCurrentNumber(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
        connector_uuid="uuid",
    )

    with pytest.raises(HomeAssistantError):
        await number.async_set_native_value(16)

    assert state.max_current == 32
    assert state.selected_current_limit == 20
    coordinator.async_update_listeners.assert_not_called()
    coordinator.async_schedule_dashboard_refresh.assert_called_once()


_PROTECTIONS = {
    "capacity": (
        SmappeeCapacityMaximumPowerNumber,
        "async_get_capacity_protection",
        "async_set_capacity_protection",
        "capacity_protection_active",
        "capacity_maximum_power_kw",
        5.06,
        5.1,
    ),
    "overload": (
        SmappeeOverloadMaximumLoadNumber,
        "async_get_overload_protection",
        "async_set_overload_protection",
        "overload_protection_active",
        "overload_maximum_load_a",
        24.6,
        25,
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", list(_PROTECTIONS))
@pytest.mark.parametrize("reported", [True, False])
@pytest.mark.parametrize("cached", ["unknown", "stale"])
async def test_protection_limit_sends_back_the_flag_smappee_reports_now(
    coordinator, dashboard_client, kind, reported, cached
):
    """Changing a limit must not switch the protection on or off as a side effect.

    The Dashboard write always carries ``active``. The flag is read right before
    every write: neither a guess nor a value cached since a change in the
    Smappee app may be sent back.
    """
    cls, read, write, flag, field, value, rounded = _PROTECTIONS[kind]
    coordinator.dashboard_client = dashboard_client
    setattr(coordinator.data.station, flag, None if cached == "unknown" else not reported)
    setattr(dashboard_client, read, AsyncMock(return_value={"active": reported}))
    number = cls(coordinator=coordinator, sid=1, station_uuid="station")

    await number.async_set_native_value(value)

    getattr(dashboard_client, read).assert_awaited_once_with(1)
    getattr(dashboard_client, write).assert_awaited_once_with(1, reported, rounded)
    assert getattr(coordinator.data.station, field) == rounded
    assert getattr(coordinator.data.station, flag) is reported
    coordinator.async_schedule_dashboard_refresh.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", list(_PROTECTIONS))
@pytest.mark.parametrize(
    "answer", [RuntimeError("dashboard down"), None, {"maximumLoad": 16}, {"active": "yes"}]
)
async def test_protection_limit_refuses_write_when_flag_stays_unknown(
    coordinator, dashboard_client, kind, answer
):
    """Without a confirmed on/off state the limit write is refused, not guessed."""
    cls, read, write, flag, field, value, _rounded = _PROTECTIONS[kind]
    coordinator.dashboard_client = dashboard_client
    station = coordinator.data.station
    setattr(station, flag, None)
    previous = getattr(station, field)
    mock = (
        AsyncMock(side_effect=answer)
        if isinstance(answer, Exception)
        else AsyncMock(return_value=answer)
    )
    setattr(dashboard_client, read, mock)
    number = cls(coordinator=coordinator, sid=1, station_uuid="station")

    with pytest.raises(HomeAssistantError) as caught:
        await number.async_set_native_value(value)

    assert caught.value.translation_key == "station_service_failed"
    getattr(dashboard_client, write).assert_not_awaited()
    assert getattr(station, field) == previous
    coordinator.async_update_listeners.assert_not_called()


@pytest.mark.asyncio
async def test_capacity_maximum_power_missing_station_state_raises(coordinator, dashboard_client):
    coordinator.dashboard_client = dashboard_client
    coordinator.data = None
    number = SmappeeCapacityMaximumPowerNumber(
        coordinator=coordinator,
        sid=1,
        station_uuid="station",
    )

    with pytest.raises(HomeAssistantError):
        await number.async_set_native_value(5)

    dashboard_client.async_set_capacity_protection.assert_not_awaited()


@pytest.mark.asyncio
async def test_capacity_maximum_power_api_error_preserves_previous_value(
    coordinator, dashboard_client
):
    coordinator.dashboard_client = dashboard_client
    station = coordinator.data.station
    station.capacity_maximum_power_kw = 4.2
    dashboard_client.async_get_capacity_protection.return_value = {"active": False}
    dashboard_client.async_set_capacity_protection.side_effect = RuntimeError("offline")
    number = SmappeeCapacityMaximumPowerNumber(
        coordinator=coordinator,
        sid=1,
        station_uuid="station",
    )

    with pytest.raises(HomeAssistantError):
        await number.async_set_native_value(6)

    dashboard_client.async_set_capacity_protection.assert_awaited_once_with(1, False, 6.0)
    assert station.capacity_maximum_power_kw == 4.2
    coordinator.async_update_listeners.assert_not_called()
    coordinator.async_schedule_dashboard_refresh.assert_called_once()


@pytest.mark.asyncio
async def test_overload_maximum_load_missing_station_state_raises(coordinator, dashboard_client):
    coordinator.dashboard_client = dashboard_client
    coordinator.data = None
    number = SmappeeOverloadMaximumLoadNumber(
        coordinator=coordinator,
        sid=1,
        station_uuid="station",
    )

    with pytest.raises(HomeAssistantError):
        await number.async_set_native_value(16)

    dashboard_client.async_set_overload_protection.assert_not_awaited()


def test_current_slider_fixed_range_and_missing_state(coordinator, api_client):
    state = coordinator.data.connectors["uuid"]
    state.selected_current_limit = None
    state.selected_percentage_limit = None
    state.min_current = 10
    state.max_current = 10
    slider = SmappeeCombinedCurrentSlider(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
        connector_uuid="uuid",
    )

    assert slider.native_value == 10
    assert slider.extra_state_attributes == {
        "percentage": None,
        "percentage_formatted": "\u2014",
        "fixed_range": True,
    }

    coordinator.data = None
    assert slider.native_value is None
    assert slider.extra_state_attributes == {}


@pytest.mark.asyncio
async def test_current_slider_set_native_value_without_state(coordinator, api_client):
    coordinator.data = None
    slider = SmappeeCombinedCurrentSlider(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
        connector_uuid="uuid",
    )

    with pytest.raises(HomeAssistantError):
        await slider.async_set_native_value(20)

    api_client.set_current.assert_not_awaited()


def test_current_slider_updates_range_from_coordinator(coordinator, api_client):
    slider = SmappeeCombinedCurrentSlider(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
        connector_uuid="uuid",
    )
    state = coordinator.data.connectors["uuid"]
    state.min_current = 8
    state.max_current = 4

    with patch.object(SmappeeCombinedCurrentSlider.__mro__[1], "_handle_coordinator_update"):
        slider._handle_coordinator_update()

    assert slider.native_min_value == 8
    assert slider.native_max_value == 8


@pytest.mark.asyncio
async def test_current_slider_remains_usable_after_transient_invalid_rest_maximum(
    coordinator, api_client
):
    slider = SmappeeCombinedCurrentSlider(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
        connector_uuid="uuid",
    )
    previous = coordinator.data.connectors["uuid"]
    previous.optimization_strategy = "NONE"
    rest = ConnectorState(
        connector_number=1,
        selected_percentage_limit=50,
        min_current=6,
        max_current=0,
    )
    coordinator.data.connectors["uuid"] = SmappeeCoordinator._merge_connector_rest_state(
        previous, rest
    )

    with patch.object(SmappeeCombinedCurrentSlider.__mro__[1], "_handle_coordinator_update"):
        slider._handle_coordinator_update()

    assert slider.native_min_value == 6
    assert slider.native_max_value == 32
    api_client.set_current = AsyncMock(return_value=(13.0, 27))

    await slider.async_set_native_value(13)

    api_client.set_current.assert_awaited_once_with(13, min_current=6, max_current=32)


def test_dashboard_station_number_ranges(coordinator, dashboard_client):
    coordinator.dashboard_client = dashboard_client

    capacity = SmappeeCapacityMaximumPowerNumber(
        coordinator=coordinator,
        sid=1,
        station_uuid="station",
    )
    overload = SmappeeOverloadMaximumLoadNumber(
        coordinator=coordinator,
        sid=1,
        station_uuid="station",
    )

    assert capacity.native_min_value == 0
    assert capacity.native_max_value == 10
    assert capacity.native_step == 0.1
    assert overload.native_min_value == 0
    assert overload.native_max_value == 32
    assert overload.native_step == 1


@pytest.mark.asyncio
async def test_offline_failsafe_set_native_value(coordinator, api_client, dashboard_client):
    coordinator.dashboard_client = dashboard_client
    coordinator.last_update_success = True
    station = coordinator.data.station
    station.offline_charging_enabled = True
    station.offline_failsafe_current_a = 6
    api_client.set_offline_charging_config = AsyncMock()

    number = SmappeeOfflineFailsafeCurrentNumber(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
    )

    assert number.available is True
    assert number.native_value == 6

    await number.async_set_native_value(10)

    api_client.set_offline_charging_config.assert_awaited_once_with(True, 10)
    assert station.offline_failsafe_current_a == 10
    coordinator.async_update_listeners.assert_called_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("reported", [True, False])
@pytest.mark.parametrize("cached", ["unknown", "stale"])
async def test_offline_failsafe_sends_back_current_enabled_flag_and_clamps_negative_current(
    coordinator, api_client, dashboard_client, reported, cached
):
    """Changing the failsafe current must not switch offline charging on or off.

    The flag is read from Smappee right before the write, so neither a guess nor
    a value changed in the app since the last refresh is sent back.
    """
    coordinator.dashboard_client = dashboard_client
    station = coordinator.data.station
    station.offline_charging_enabled = None if cached == "unknown" else not reported
    station.offline_failsafe_current_a = 12
    api_client.get_offline_charging_config = AsyncMock(return_value=(reported, 12))
    api_client.set_offline_charging_config = AsyncMock()
    number = SmappeeOfflineFailsafeCurrentNumber(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
    )

    await number.async_set_native_value(-3)

    api_client.set_offline_charging_config.assert_awaited_once_with(reported, 0)
    assert station.offline_charging_enabled is reported
    assert station.offline_failsafe_current_a == 0
    coordinator.async_update_listeners.assert_called_once_with()
    coordinator.async_schedule_dashboard_refresh.assert_called_once_with()


@pytest.mark.asyncio
async def test_offline_failsafe_refuses_write_when_enabled_flag_stays_unknown(
    coordinator, api_client, dashboard_client
):
    """A failed read of the offline charging settings blocks the write."""
    coordinator.dashboard_client = dashboard_client
    station = coordinator.data.station
    station.offline_charging_enabled = None
    station.offline_failsafe_current_a = 12
    api_client.get_offline_charging_config = AsyncMock(side_effect=RuntimeError("no details"))
    api_client.set_offline_charging_config = AsyncMock()
    number = SmappeeOfflineFailsafeCurrentNumber(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
    )

    with pytest.raises(HomeAssistantError):
        await number.async_set_native_value(6)

    api_client.set_offline_charging_config.assert_not_awaited()
    assert station.offline_failsafe_current_a == 12


@pytest.mark.asyncio
async def test_offline_failsafe_missing_station_state_raises(coordinator, api_client):
    coordinator.data = None
    number = SmappeeOfflineFailsafeCurrentNumber(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
    )

    with pytest.raises(HomeAssistantError):
        await number.async_set_native_value(10)


def test_offline_failsafe_available_only_when_supported(coordinator, api_client, dashboard_client):
    coordinator.last_update_success = True
    coordinator.dashboard_client = dashboard_client
    station = coordinator.data.station
    number = SmappeeOfflineFailsafeCurrentNumber(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
    )

    station.offline_charging_enabled = False
    assert number.available is False

    station.offline_charging_enabled = True
    assert number.available is True

    coordinator.dashboard_client = None
    assert number.available is False


# --- SmappeeMinSurplusPctNumber ---
def test_min_surpluspct_native_value(coordinator, api_client):
    min_pct = SmappeeMinSurplusPctNumber(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
        connector_uuid="uuid",
    )
    assert min_pct.native_value == 20
    assert min_pct.entity_category is EntityCategory.CONFIG


@pytest.mark.asyncio
async def test_min_surpluspct_set_native_value(coordinator, api_client):
    min_pct = SmappeeMinSurplusPctNumber(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
        connector_uuid="uuid",
    )
    state = min_pct._state()
    await min_pct.async_set_native_value(17)
    assert state.min_surpluspct == 17
    api_client.set_min_surpluspct.assert_awaited_with(17)
    coordinator.async_update_listeners.assert_called_once_with()
    coordinator.async_schedule_dashboard_refresh.assert_called_once_with()


@pytest.mark.asyncio
async def test_min_surpluspct_api_error_preserves_state_and_raises_homeassistant_error(
    coordinator, api_client
):
    state = coordinator.data.connectors["uuid"]
    state.min_surpluspct = 20
    api_client.set_min_surpluspct.side_effect = RuntimeError("dashboard down")
    min_pct = SmappeeMinSurplusPctNumber(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
        connector_uuid="uuid",
    )

    with pytest.raises(HomeAssistantError):
        await min_pct.async_set_native_value(17)

    assert state.min_surpluspct == 20
    coordinator.async_update_listeners.assert_not_called()
    coordinator.async_schedule_dashboard_refresh.assert_called_once()


def test_min_surpluspct_native_value_returns_none_without_state(coordinator, api_client):
    min_pct = SmappeeMinSurplusPctNumber(
        coordinator=coordinator,
        api_client=api_client,
        sid=1,
        station_uuid="station",
        connector_uuid="uuid",
    )

    coordinator.data.connectors["uuid"].min_surpluspct = None
    assert min_pct.native_value is None

    coordinator.data = None
    assert min_pct.native_value is None


@pytest.mark.asyncio
async def test_async_setup_entry_adds_connector_numbers(hass, coordinator, api_client):
    station_client = MagicMock(spec=SmappeeDeviceHandle)
    station_client.serial = "STATION123"
    station_client.connector_number = None
    runtime = MagicMock(spec=RuntimeData)
    runtime.sites = {
        1: make_site_runtime(
            site_location_id=1,
            stations={
                "station": make_station_runtime(
                    site_location_id=1,
                    control_location_id=1,
                    station_uuid="station",
                    coordinator=coordinator,
                    station_client=station_client,
                    connectors={
                        "uuid": make_connector_runtime(
                            connector_key="uuid",
                            connector_uuid="uuid",
                            connector_client=api_client,
                        )
                    },
                )
            },
        )
    }
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "number-test-entry"
    entry.runtime_data = runtime
    async_add_entities = MagicMock()

    await async_setup_entry(hass, entry, async_add_entities)

    async_add_entities.assert_called_once()
    entities = async_add_entities.call_args.args[0]
    assert len(entities) == 3
    assert all(isinstance(entity, NumberEntity) for entity in entities)
    assert async_add_entities.call_args.args[1] is False


@pytest.mark.asyncio
async def test_async_setup_entry_adds_site_dashboard_numbers_once(hass, dashboard_client):
    site_coordinator = MagicMock(spec=SmappeeCoordinator)
    site_coordinator.dashboard_client = dashboard_client
    site_coordinator.data = IntegrationData(station=StationState(), connectors={})
    site_coordinator.last_update_success = True
    site_coordinator.site_name = "Main site"
    site_coordinator.gateway_serial = "PARKGW"
    site_coordinator.gateway_type = "Infinity"
    site_coordinator.station_client = MagicMock(spec=SmappeeDeviceHandle)
    site_coordinator.station_client.charging_station_serial = "STATION123"
    site_coordinator.station_client.service_location_id = 317443

    other_coordinator = MagicMock(spec=SmappeeCoordinator)
    other_coordinator.dashboard_client = dashboard_client
    other_coordinator.data = IntegrationData(station=StationState(), connectors={})
    other_coordinator.last_update_success = True
    other_coordinator.station_client = MagicMock(spec=SmappeeDeviceHandle)
    other_coordinator.station_client.charging_station_serial = "STATION456"
    other_coordinator.station_client.service_location_id = 317444

    runtime = MagicMock(spec=RuntimeData)
    runtime.sites = {
        317418: make_site_runtime(
            site_location_id=317418,
            stations={
                "station-a": make_station_runtime(
                    site_location_id=317418,
                    control_location_id=317443,
                    station_uuid="station-a",
                    coordinator=site_coordinator,
                    connectors={},
                ),
                "station-b": make_station_runtime(
                    site_location_id=317418,
                    control_location_id=317444,
                    station_uuid="station-b",
                    coordinator=other_coordinator,
                    connectors={},
                ),
            },
        )
    }
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "number-test-entry"
    entry.runtime_data = runtime
    async_add_entities = MagicMock()

    await async_setup_entry(hass, entry, async_add_entities)

    entities = async_add_entities.call_args.args[0]
    capacity = [e for e in entities if isinstance(e, SmappeeCapacityMaximumPowerNumber)]
    overload = [e for e in entities if isinstance(e, SmappeeOverloadMaximumLoadNumber)]
    assert len(capacity) == 1
    assert len(overload) == 1
    assert device_info_fields(capacity[0].device_info)["identifiers"] == {(DOMAIN, "site:317418")}
    assert device_info_fields(overload[0].device_info)["identifiers"] == {(DOMAIN, "site:317418")}


@pytest.mark.asyncio
async def test_async_setup_entry_handles_empty_sites(hass):
    runtime = MagicMock(spec=RuntimeData)
    runtime.sites = {}
    entry = MagicMock(spec=ConfigEntry)
    entry.entry_id = "number-test-entry"
    entry.runtime_data = runtime
    async_add_entities = MagicMock()

    await async_setup_entry(hass, entry, async_add_entities)

    async_add_entities.assert_called_once_with([], False)


@pytest.mark.parametrize("connector", [False, True])
@pytest.mark.parametrize("failure", ["transport", "auth", "cancel"])
async def test_number_write_translates_errors_and_preserves_auth(connector, failure):
    """Failed commands refresh uncertain state while auth/cancellation propagate."""
    import asyncio

    from homeassistant.exceptions import ConfigEntryAuthFailed

    from custom_components.smappee_ev.api.errors import SmappeeConnectionError
    from custom_components.smappee_ev.number import _async_number_write

    error = {
        "transport": SmappeeConnectionError("offline"),
        "auth": ConfigEntryAuthFailed("expired"),
        "cancel": asyncio.CancelledError(),
    }[failure]
    action = AsyncMock(side_effect=error)
    refresh = MagicMock()
    expected = HomeAssistantError if failure == "transport" else type(error)
    with pytest.raises(expected) as caught:
        await _async_number_write(action(), refresh, "set_current", connector=connector)
    if failure == "auth":
        refresh.assert_not_called()
    else:
        refresh.assert_called_once()
    if failure == "transport":
        assert caught.value.translation_key == (
            "connector_service_failed" if connector else "station_service_failed"
        )
