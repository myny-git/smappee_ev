"""Standard windows, Smart departures and MQTT-triggered schedule reads (#374)."""

import asyncio
from dataclasses import replace
from unittest.mock import AsyncMock, MagicMock, call, patch

from homeassistant.exceptions import ConfigEntryAuthFailed
import pytest

from custom_components.smappee_ev import binary_sensor, sensor
from custom_components.smappee_ev.coordinator import SmappeeStationCoordinator
from custom_components.smappee_ev.models.state import ConnectorState, IntegrationData, StationState
from tests.factories import (
    make_config_entry,
    make_connector_client,
    make_connector_runtime,
    make_runtime_data,
    make_site_runtime,
    make_station_client,
    make_station_runtime,
)

MODULE = "custom_components.smappee_ev.coordinators.dashboard_merge"
TOPIC = (
    "servicelocation/site/etc/carcharger/acchargingcontroller/v1/devices/{}/property/chargingstate"
)


@pytest.fixture
def station(hass):
    clients = {
        key: make_connector_client(smart_device_uuid=key, connector_number=i)
        for i, key in enumerate(("left", "right"), start=1)
    }
    dashboard = MagicMock()
    dashboard.async_get_load_management = AsyncMock(return_value=None)
    coord = SmappeeStationCoordinator(
        hass, make_station_client(service_location_id=42), clients, 60, dashboard_client=dashboard
    )
    coord.data = IntegrationData(
        station=StationState(),
        connectors={
            key: ConnectorState(
                connector_number=client.connector_number, dashboard_device_id=f"id-{key}"
            )
            for key, client in clients.items()
        },
    )
    return coord


def _window(enabled, days, start, end, upcoming):
    return {
        "active": enabled,
        "dayTypes": days,
        "operatingWindow": {
            "from": {"hours": start, "minutes": 0},
            "to": {"hours": end, "minutes": 0},
        },
        **({"upcoming": True} if upcoming else {}),
    }


def _payload(group=True, weekdays=True, weekend=True, upcoming="weekend"):
    return {
        "active": True,
        "optimizationStrategy": "NONE",
        "schedules": [{"hours": 6, "minutes": 45, "active": True}],
        "schedulesForOptimizationStrategy": [
            {
                "active": group,
                "optimizationStrategies": ["NONE"],
                "schedules": [
                    _window(
                        weekdays,
                        ["FRIDAY", "THURSDAY", "MONDAY", "TUESDAY", "WEDNESDAY"],
                        7,
                        22,
                        upcoming == "weekday",
                    ),
                    _window(weekend, ["SATURDAY", "SUNDAY"], 21, 9, upcoming == "weekend"),
                ],
            },
            {
                "active": True,
                "optimizationStrategies": ["SCHEDULES_ONLY", "SCHEDULES_FIRST_THEN_EXCESS"],
                "schedules": [
                    {
                        "active": True,
                        "upcoming": True,
                        "hours": 7,
                        "minutes": 30,
                        "dayTypes": ["MONDAY"],
                        "minimumDrivingRange": 350,
                    }
                ],
            },
        ],
    }


def _entities(station):
    args = (station, station.connector_clients["left"], 42, "station", "left")
    return (
        sensor.SmappeeStandardChargingScheduleSensor(*args),
        sensor.SmappeeSmartChargingScheduleSensor(*args),
        binary_sensor.SmappeeSchedulesEnabled(*args, smart=False),
        binary_sensor.SmappeeSchedulesEnabled(*args, smart=True),
    )


@pytest.mark.parametrize(
    ("group", "weekday", "weekend", "upcoming", "start", "end"),
    [
        (False, True, True, None, None, None),
        (True, True, True, "weekend", "21:00", "09:00"),
        (True, True, False, "weekday", "07:00", "22:00"),
        (True, False, False, None, None, None),
        (True, False, True, "weekend", "21:00", "09:00"),
        (True, True, True, None, None, None),
        (False, True, True, "weekend", None, None),
        (True, False, True, "weekday", None, None),
    ],
)
def test_standard_windows_and_independent_smart_departure(
    station, group, weekday, weekend, upcoming, start, end
):
    conn = station.data.connectors["left"]
    body = _payload(group, weekday, weekend, upcoming)
    assert station._merge_dashboard_load_management(conn, body)
    standard, smart, standard_flag, smart_flag = _entities(station)
    assert standard_flag.is_on is group
    assert smart_flag.is_on is True
    assert smart.native_value == "07:30"
    assert smart.extra_state_attributes["schedules"][0]["minimum_driving_range_km"] == 350
    assert standard.native_value == start
    attrs = standard.extra_state_attributes
    assert attrs["enabled"] is group
    assert attrs["schedule_count"] == 2
    assert attrs["enabled_schedule_count"] == int(weekday) + int(weekend)
    assert attrs["next_start"] == start
    assert attrs["next_end"] == end
    assert attrs["schedules"][0]["overnight"] is False
    assert attrs["schedules"][1]["overnight"] is True
    if start:
        assert attrs["overnight"] is (start == "21:00")
        assert attrs["next_days"] == attrs["schedules"][int(start == "21:00")]["days"]
    else:
        assert attrs["next_days"] == []
        assert not any(row["upcoming"] for row in attrs["schedules"])
    body["schedulesForOptimizationStrategy"].reverse()
    body["schedulesForOptimizationStrategy"][0]["optimizationStrategies"].reverse()
    assert not station._merge_dashboard_load_management(conn, body)


def test_partial_legacy_and_grouped_responses(station):
    standard, smart, standard_flag, smart_flag = _entities(station)
    conn = station.data.connectors["left"]
    assert standard.native_value is None
    assert standard.extra_state_attributes is None
    assert standard_flag.is_on is None
    assert smart_flag.is_on is None
    station._merge_dashboard_load_management(
        conn, {"active": True, "schedules": _payload()["schedules"]}
    )
    assert smart_flag.is_on is None
    assert standard_flag.is_on is None
    assert smart.extra_state_attributes["schedules"][0]["departure_time"] == "06:45"
    body = _payload()
    groups = body["schedulesForOptimizationStrategy"]
    groups[1]["active"] = False
    groups[0]["schedules"][1]["operatingWindow"]["from"]["hours"] = 24
    groups.extend(
        [
            None,
            {},
            {"optimizationStrategies": ["EXCESS_ONLY"], "active": True},
            {"optimizationStrategies": "NONE"},
        ]
    )
    station._merge_dashboard_load_management(conn, body)
    assert smart_flag.is_on is False
    assert smart.native_value is None
    assert standard.native_value is None
    assert standard.extra_state_attributes["schedules"][1]["overnight"] is None
    groups[0]["schedules"] = []
    groups[1]["schedules"] = []
    station._merge_dashboard_load_management(conn, body)
    assert standard.extra_state_attributes["schedule_count"] == 0
    assert smart.extra_state_attributes["schedules"] == []
    station.data = None
    assert standard_flag.is_on is None


async def test_platforms_create_four_stable_schedule_entities_per_connector(hass, station):
    bucket = make_station_runtime(
        coordinator=station,
        station_client=station.station_client,
        connectors={
            key: make_connector_runtime(connector_key=key, connector_client=client)
            for key, client in station.connector_clients.items()
        },
    )
    site = make_site_runtime(site_location_id=42, stations={"station": bucket})
    entry = make_config_entry(runtime_data=make_runtime_data(sites={42: site}))
    entities = []
    for platform in (binary_sensor, sensor):
        add = MagicMock()
        await platform.async_setup_entry(hass, entry, add)
        entities.extend(
            e for e in add.call_args.args[0] if "charging_schedule" in (e.translation_key or "")
        )
    assert len(entities) == 8
    assert len({e.unique_id for e in entities}) == 8
    for key in station.connector_clients:
        assert {e.translation_key for e in entities if e.connector_uuid == key} == {
            "standard_charging_schedule",
            "smart_charging_schedule",
            "standard_charging_schedules_enabled",
            "smart_charging_schedules_enabled",
        }
    station.dashboard_client.async_get_load_management.assert_not_called()


def _packet(target=True, mode="NORMAL", strategy="NONE"):
    return {
        "chargingState": "STARTED",
        "chargingMode": mode,
        "optimizationStrategy": strategy,
        "iecStatus": {"current": "C2"},
        "status": {"current": "CHARGING"},
        **(
            {
                "optimisationTarget": "NONE" if mode == "NORMAL" else "KWH",
                "estimatedDuration": 76211,
                "expectedSoC": 0,
            }
            if target
            else {}
        ),
    }


@pytest.mark.parametrize(("mode", "strategy"), [("NORMAL", "NONE"), ("SMART", "SCHEDULES_ONLY")])
async def test_mqtt_toggle_refreshes_one_connector_without_changing_live_mode(
    station, mode, strategy
):
    get = station.dashboard_client.async_get_load_management
    get.return_value = _payload(False)
    topic = TOPIC.format("left")
    send = station.apply_mqtt_properties
    with patch(f"{MODULE}.async_call_later") as later:
        send(topic, _packet(True, mode, strategy))
        send(topic, {"chargingState": "STARTED"})
        send(topic, {**_packet(True, mode, strategy), "estimatedDuration": 12})
        send(TOPIC.format("right"), _packet(False))
        later.assert_not_called()
        send(topic, _packet(False, mode, strategy))
        assert later.call_count == 1
        assert later.call_args.args[1] == 3
        send(topic, _packet(False, mode, strategy))
        assert later.call_count == 1
        later.call_args.args[2](None)
        with patch.object(station, "async_update_listeners") as notify:
            await station._schedule_refresh_task
            notify.assert_called_once()
        get.assert_awaited_once_with(42, "id-left")
        conn = station.data.connectors["left"]
        assert conn.standard_schedules_enabled is False
        assert conn.optimization_strategy == strategy
        assert station.data.connectors["right"].standard_schedules_enabled is None
        assert station._last_dashboard_refresh == 0
        station.dashboard_client.async_get_charging_station_details.assert_not_called()
        send(topic, _packet(True, mode, strategy))
        assert later.call_count == 2
        assert 3 < later.call_args.args[1] <= 15
        station.cancel_delayed_refreshes()
        later.return_value.assert_called_once()


async def test_partial_packets_only_trigger_on_explicit_mode_changes(station):
    topic = TOPIC.format("left")
    send = station.apply_mqtt_properties
    with patch(f"{MODULE}.async_call_later") as later:
        send(topic, {"chargingMode": "NORMAL"})
        send(topic, _packet())
        send(topic, {"chargingMode": "NORMAL", "chargingState": "SUSPENDED"})
        send(topic, {"optimizationStrategy": "NONE"})
        later.assert_not_called()
        send(topic, {"chargingMode": "SMART"})
        later.assert_called_once()
        later.call_args.args[2](None)
        await station._schedule_refresh_task
        station.dashboard_client.async_get_load_management.assert_awaited_once_with(42, "id-left")


async def test_changed_device_does_not_receive_a_stale_response(station):
    async def read(location, device):
        station.data = replace(
            station.data,
            connectors={"left": ConnectorState(connector_number=1, dashboard_device_id="other")},
        )
        return _payload()

    station.dashboard_client.async_get_load_management.side_effect = read
    with patch.object(station, "async_update_listeners") as notify:
        station._pending_schedules.add("left")
        await station._async_refresh_schedules()
        notify.assert_not_called()
        assert station.data.connectors["left"].standard_charging_schedules is None


async def test_mode_and_strategy_changes_batch_and_follow_up_during_request(station):
    get = station.dashboard_client.async_get_load_management
    started, release = asyncio.Event(), asyncio.Event()

    async def read(location, device):
        started.set()
        await release.wait()
        return _payload()

    get.side_effect = read
    send = station.apply_mqtt_properties
    a, b = TOPIC.format("left"), TOPIC.format("right")
    with patch(f"{MODULE}.async_call_later") as later:
        send(a, _packet())
        send(b, _packet(True, "SMART", "SCHEDULES_ONLY"))
        send(a, _packet(True, "SMART", "SCHEDULES_ONLY"))
        send(b, _packet(True, "SMART", "SCHEDULES_FIRST_THEN_EXCESS"))
        later.return_value.assert_called_once()
        later.call_args.args[2](None)
        await asyncio.wait_for(started.wait(), timeout=2)
        old = station.data
        station.data = replace(old, connectors={u: replace(c) for u, c in old.connectors.items()})
        send(a, _packet(False, "SMART", "SCHEDULES_ONLY"))
        assert later.call_count == 2
        release.set()
        await station._schedule_refresh_task
        assert get.await_args_list == [call(42, "id-left"), call(42, "id-right")]
        assert old.connectors["left"].standard_schedules_enabled is None
        assert station.data.connectors["left"].standard_schedules_enabled
        assert later.call_count == 3
        later.call_args.args[2](None)
        await station._schedule_refresh_task
        assert get.await_args_list[-1] == call(42, "id-left")
        assert get.await_count == 3


async def test_schedule_refresh_auth_failure_and_shutdown(station):
    get = station.dashboard_client.async_get_load_management
    get.side_effect = ConfigEntryAuthFailed("expired")
    with (
        patch.object(station, "_start_background_reauth") as reauth,
        patch(f"{MODULE}.async_call_later") as later,
    ):
        station.monitoring_only = True
        station._queue_schedule_refresh("left")
        later.assert_not_called()
        station.monitoring_only = False
        station._queue_schedule_refresh("left")
        later.call_args.args[2](None)
        await station._schedule_refresh_task
        reauth.assert_called_once()
        async with station._dashboard_refresh_lock:
            station._queue_schedule_refresh("left")
            later.call_args.args[2](None)
            task = station._schedule_refresh_task
            await station.async_shutdown()
            assert task.cancelled()
        station._start_schedule_refresh(None)
        assert get.await_count == 1
