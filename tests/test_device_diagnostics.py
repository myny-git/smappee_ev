"""Tests for the per-download smart-device inventory and LED observations."""

import json
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from custom_components.smappee_ev.api.dashboard_client import (
    DashboardRequestStats,
    SmappeeDashboardClient,
)
from custom_components.smappee_ev.api.errors import SmappeeError, SmappeeRateLimitError
from custom_components.smappee_ev.device_diagnostics import (
    async_device_inventory,
    gateway_type,
    module_inventory,
    phase_field_status,
    phase_settings,
)
from custom_components.smappee_ev.diagnostics import (
    _connector_tracking,
    _mqtt_routing_info,
    async_get_config_entry_diagnostics,
)
from custom_components.smappee_ev.models.runtime_data import RuntimeMode
from custom_components.smappee_ev.models.state import ChargingSchedule, ConnectorState
from custom_components.smappee_ev.mqtt_setup import (
    _led_update_info,
    mqtt_routing_diagnostics,
    setup_mqtt,
)
from tests.factories import (
    make_config_entry,
    make_runtime_data,
    make_site_runtime,
    make_station_runtime,
)

BRIGHTNESS = "etc.smart.device.type.car.charger.led.config.brightness"


@pytest.mark.asyncio
async def test_device_inventory_includes_parent_and_children_once(hass):
    site = make_site_runtime(
        site_location_id=123456,
        control_location_ids=[234567, 345678],
        measurement_location_ids=[234567, 123456],
        highlevel_configs={234567: {}, 123456: {}},
    )
    module = {
        "name": "Private garage",
        "uuid": "private-uuid",
        "id": 789012,
        "type": {
            "category": "OUTPUT_MODULE",
            "name": "etc.smart.device.type.output.module",
            "actions": [
                {
                    "name": "toggle",
                    "parameterSpecs": [
                        {"name": "outputIndex", "value": "private"},
                        {"name": "private"},
                    ],
                },
                {"name": "Private scene"},
            ],
        },
        "online": True,
        "available": False,
        "properties": [
            {"spec": {"name": "relayState"}, "value": "private-state"},
            {"spec": {"name": "Private property"}, "value": 342342},
        ],
        "configurationProperties": [
            {"spec": {"name": "etc.smart.device.type.output.mode"}, "values": ["private"]}
        ],
        "outputModule": {"outputs": [{"name": "Private relay"}, {"id": 987654}]},
        "mqtt": {"password": "private", "topic": "private"},
    }
    client = MagicMock(spec=SmappeeDashboardClient)
    client.monitoring_only = False
    client.async_get_smart_devices = AsyncMock(
        side_effect=[
            [module, None, {"type": "SENSOR", "name": "Private sensor"}],
            SmappeeError("private"),
            [],
        ]
    )
    runtime = make_runtime_data(dashboard=client, sites={123456: site})
    with patch(
        "custom_components.smappee_ev.diagnostics.async_get_integration", new_callable=AsyncMock
    ):
        report = await async_get_config_entry_diagnostics(
            hass, make_config_entry(runtime_data=runtime)
        )
    assert client.async_get_smart_devices.await_args_list == [
        call(123456),
        call(234567),
        call(345678),
    ]
    inventory = report["sites_detail"][0]["smart_devices"]
    parent, unavailable, empty = inventory
    assert parent["location_alias"] == "location_2"
    assert parent["is_site"]
    assert parent["is_measurement"]
    assert not parent["is_control"]
    assert parent["available"]
    assert parent["count"] == 2
    output, sensor = parent["devices"]
    assert output["category"] == "OUTPUT_MODULE"
    assert output["type_spec"] == "etc.smart.device.type.output.module"
    assert output["output_module_present"]
    assert output["output_count"] == 2
    assert output["online"]
    assert not output["available"]
    assert output["identifier_fields_present"] == ["id", "uuid"]
    assert output["actions"] == ["toggle"]
    assert output["action_parameters"] == {"toggle": ["outputIndex"]}
    assert output["properties"] == ["relayState"]
    assert output["configurationProperties"] == ["etc.smart.device.type.output.mode"]
    assert sensor["category"] == "SENSOR"
    assert unavailable["location_alias"] == "location_1"
    assert not unavailable["available"]
    assert "count" not in unavailable
    assert empty["available"]
    assert empty["count"] == 0
    for secret in ("private", "123456", "234567", "345678", "789012", "342342", "987654"):
        assert secret not in json.dumps(inventory).lower()


@pytest.mark.asyncio
async def test_device_inventory_skips_offline_and_stopping_and_handles_missing_data():
    client = MagicMock(spec=SmappeeDashboardClient)
    client.async_get_smart_devices = AsyncMock(
        side_effect=[None, TimeoutError, [{"category": "Private label", "numberOfOutputs": 4}]]
    )
    site = make_site_runtime(site_location_id=1, control_location_ids=[2, 3])
    runtime = make_runtime_data(
        api=client, sites={1: site, 2: make_site_runtime(site_location_id=2)}
    )
    client.monitoring_only = True
    assert await async_device_inventory(runtime) == {}
    client.monitoring_only = False
    runtime.mode = RuntimeMode.MQTT_ONLY
    assert await async_device_inventory(runtime) == {}
    runtime.mode = RuntimeMode.NORMAL
    runtime.stopping = True
    assert await async_device_inventory(runtime) == {}
    client.async_get_smart_devices.assert_not_awaited()
    runtime.stopping = False
    inventory = await async_device_inventory(runtime)
    assert list(inventory) == [3]
    assert client.async_get_smart_devices.await_count == 3
    device = inventory[3]["devices"][0]
    assert device["category"] is None
    assert device["output_count"] == 4


@pytest.mark.asyncio
async def test_device_inventory_observes_recovery_and_stops_at_rate_limit():
    client = MagicMock(spec=SmappeeDashboardClient)
    client.monitoring_only = False
    client.async_get_smart_devices = AsyncMock(side_effect=[[], SmappeeRateLimitError(60)])
    site = make_site_runtime(site_location_id=1, control_location_ids=[2, 3])
    runtime = make_runtime_data(dashboard=client, sites={1: site})
    runtime.recovery.status = "waiting"
    assert await async_device_inventory(runtime) == {}
    client.async_get_smart_devices.assert_not_awaited()
    runtime.recovery.status = "recovered"
    inventory = await async_device_inventory(runtime)
    assert list(inventory) == [1]
    assert client.async_get_smart_devices.await_args_list == [call(1), call(2)]


def test_module_inventory_preserves_hardware_positions_and_filters_identifiers():
    child = {
        "type": "OUTPUT_MODULE",
        "position": 0,
        "smartDevice": {
            "type": {"category": "OUTPUT"},
            "outputModule": {"outputs": [{"name": "Private door"}, {}]},
            "actions": [{"name": "switchOutput", "value": "Private"}],
        },
    }
    summary = module_inventory(
        {
            "modules": [
                {
                    "type": "POWER_BOARD",
                    "active": False,
                    "positionLabel": "A",
                    "childModules": [None, child],
                },
                {
                    "type": "Private type",
                    "positionLabel": "Private location",
                    "firmwareVersion": "Private",
                },
                {
                    "type": "ACCHARGINGCONTROLLER",
                    "midBusAddress": 1,
                    "supportsDynamicInstallation": True,
                    "smartDevice": {"type": "CARCHARGER"},
                },
                {
                    "type": "AC_LED_CONTROLLER",
                    "id": 987654,
                    "serialNumber": "Private serial",
                    "firmwareVersion": "1.2.3",
                    "firmware": {"current": "v1.2", "target": "Private"},
                    "smartDevice": {
                        "id": 987654,
                        "uuid": "Private UUID",
                        "type": {"category": "LED"},
                        "name": "Private name",
                    },
                },
            ]
        }
    )
    assert summary["available"]
    assert summary["count"] == 4
    assert [item["index"] for item in summary["items"]] == [0, 1, 2, 3]
    board, unknown, controller, led = summary["items"]
    assert board["active"] is False
    assert board["positionLabel"] == "A"
    (output,) = board["childModules"]["items"]
    assert output["index"] == 1
    assert output["position"] == 0
    assert output["smartDevice"]["output_count"] == 2
    assert output["smartDevice"]["actions"] == ["switchOutput"]
    assert unknown["positionLabel_filtered"]
    assert unknown["type_filtered"]
    assert controller["supportsDynamicInstallation"]
    assert controller["midBusAddress"] == 1
    assert led["firmwareVersion"] == "1.2.3"
    assert led["firmware"] == {"current": "v1.2"}
    assert led["type"] == "AC_LED_CONTROLLER"
    assert led["identifier_fields_present"] == ["id", "serialNumber"]
    assert led["smartDevice"]["category"] == "LED"
    assert led["smartDevice"]["identifier_fields_present"] == ["id", "uuid"]
    assert "Private" not in json.dumps(summary)
    assert "987654" not in json.dumps(summary)


def test_module_inventory_distinguishes_empty_unavailable_and_nested_modules():
    assert module_inventory(None) == module_inventory({"modules": {}}) == {"available": False}
    assert module_inventory({"modules": []}) == {"available": True, "count": 0, "items": []}
    modules = [{}]
    for _ in range(5):
        modules = [{"childModules": modules}]
    level = module_inventory({"modules": modules})
    for _ in range(5):
        level = level["items"][0]["childModules"]
    assert level == {"count": 1, "truncated": True}


def test_phase_status_distinguishes_null_and_filtered_data():
    details = {
        "phaseType": None,
        "allowedPhaseTypes": ["3N400V", "L1,L2,L3", "PHASE_A"],
        "modules": [{"smartDevice": {"carCharger": {"phases": "private label"}}}],
    }
    assert phase_settings(details) == {"allowedPhaseTypes": details["allowedPhaseTypes"]}
    assert phase_field_status(details) == {
        "phaseType": "null",
        "modules[0].smartDevice.carCharger.phases": "filtered",
    }


def test_phase_settings_reject_unknown_data_and_preserve_module_index():
    assert phase_settings(None) == {}
    assert phase_settings(
        {
            "phaseType": "Private label",
            "allowedPhaseTypes": ["TRI", "12345678"],
            "userConfiguredChargingPhases": {"uuid": "secret", "value": 848484},
            "modules": [None, {"smartDevice": {"carCharger": {"phases": ["L1", "L2", "L3"]}}}],
        }
    ) == {"modules[1].smartDevice.carCharger.phases": ["L1", "L2", "L3"]}


@pytest.mark.asyncio
async def test_unrouted_led_update_retains_only_safe_fields(hass):
    with patch("custom_components.smappee_ev.mqtt_setup.SmappeeMqtt") as cls:
        mqtt = setup_mqtt(hass, "site-uuid", "station", 1, {}, "client", 60, start_clients=False)
        receive = cls.call_args.kwargs["on_properties"]
        topic = "servicelocation/site-uuid/etc/led/acledcontroller/v1/devices/updated"
        receive(topic, {"deviceId": "private"})
        receive(
            topic,
            {
                "deviceUUID": "private-device",
                "configurationPropertyValues": [
                    {"propertySpecName": "private", "value": "private"},
                    {"propertySpecName": BRIGHTNESS, "value": "0"},
                ],
            },
        )
    states = mqtt_routing_diagnostics(mqtt)
    info = _mqtt_routing_info(states, make_site_runtime())
    (route,) = info["setups"][0]["observed_routes"]
    assert route["topic"].endswith("/etc/led/acledcontroller/v1/devices/updated")
    assert route["messages_received"] == 2
    assert route["target_count"] == 0
    assert route["last_led_update"] == {
        "received_at": states[0].last_message_rx,
        "device_uuid_present": True,
        "device_id_present": False,
        "configuration_property_count": 2,
        "brightness_property_present": True,
        "brightness": 0,
    }
    assert "private" not in json.dumps(info)
    assert "site-uuid" not in json.dumps(info)


@pytest.mark.parametrize("value", [101, True, None, "secret", {"name": "private"}])
def test_led_update_omits_malformed_or_sensitive_values(value):
    info = _led_update_info(
        {"configurationPropertyValues": [{"propertySpecName": BRIGHTNESS, "value": value}]}, 1.0
    )
    assert info["brightness_property_present"]
    assert info["brightness"] is None


@pytest.mark.asyncio
async def test_location_inventory_joins_hardware_and_keeps_each_output_private(hass):
    """Two simulated outputs, shared hardware, duplicate CT types and empty child lists."""
    dashboard = MagicMock(spec=SmappeeDashboardClient)
    dashboard.monitoring_only = False
    dashboard.request_stats = DashboardRequestStats()
    dashboard.async_get_smart_devices = AsyncMock(
        side_effect=[
            [
                {
                    "type": "CARCHARGER",
                    "actions": [
                        {
                            "name": "setPercentageLimit",
                            "parameterSpecs": [{"name": "percentageLimit"}],
                        },
                        {"name": "Private action"},
                    ],
                }
            ],
            [],
            SmappeeError("private"),
        ]
    )
    hardware = [
        {
            "type": "ETHERNET_CONNECT",
            "serialNumber": "private-connect",
            "supportsMID": True,
            "firmware": {"current": "EC 3.98", "target": "EC 3.98"},
        },
        {"type": "CTHUB_CLOSED", "serialNumber": "private-first"},
        {"type": "CTHUB_CLOSED", "serialNumber": "private-second"},
        {
            "type": "OUTPUT_MODULE",
            "serialNumber": "private-module",
            "outputs": [{"name": "private"}, {}],
        },
    ]
    outputs = [
        {
            "id": 789012,
            "name": "Private boiler",
            "deviceSerialNumber": "private-module",
            "nodeType": "DIGITAL_OUTPUT",
            "state": "OFF",
            "outputIndex": 0,
            "connected": True,
            "actions": ["On", "Off", "private action"],
            "private-key": "private-value",
            "stateUpdateChannel": {"password": "private password", "topic": "private topic"},
        },
        {
            "uuid": "private-uuid",
            "name": "Private heat pump",
            "device": {"serialNumber": "private-module", "type": "OUTPUT_MODULE"},
            "outputIndex": 1,
            "availableActions": {"turnOn": {}, "turnOff": {}},
            "status": "private",
            "smartDevice": {"category": "RELAY", "name": "Private"},
        },
    ]
    dashboard.async_get_controllable_nodes = AsyncMock(side_effect=[outputs, [], TimeoutError()])
    dashboard.async_get_location_devices = AsyncMock(side_effect=[hardware, [hardware[0]], []])
    station = make_station_runtime()
    station.station_client.dashboard_device_id = "private-led"
    station.station_client.service_location_id = 234567
    station.station_coordinator.data.station.dashboard_charging_station_details = {
        "modules": [hardware[0], hardware[0]]
    }
    dashboard.request_stats.begin_write(234567, "private-led", BRIGHTNESS, {}).succeeded += 1
    dashboard.request_stats.begin_write(345678, "private-other", "stopCharging", []).succeeded += 1
    site = make_site_runtime(
        site_location_id=123456,
        control_location_ids=[234567, 345678],
        measurement_location_ids=[123456, 234567, 345678],
        stations={"first": station},
        gateway_type="GENIUS_FLEX",
    )
    runtime = make_runtime_data(dashboard=dashboard, sites={123456: site})
    with patch(
        "custom_components.smappee_ev.diagnostics.async_get_integration", new_callable=AsyncMock
    ):
        report = await async_get_config_entry_diagnostics(
            hass, make_config_entry(runtime_data=runtime)
        )
    for method in (
        dashboard.async_get_smart_devices,
        dashboard.async_get_controllable_nodes,
        dashboard.async_get_location_devices,
    ):
        assert method.await_args_list == [call(123456), call(234567), call(345678)]
    detail = report["sites_detail"][0]
    assert detail["gateway_type"] == "GENIUS_FLEX"
    parent, child, partial = detail["smart_devices"]
    (charger,) = parent["devices"]
    assert charger["actions_filtered_count"] == 1
    assert charger["action_parameters"] == {"setPercentageLimit": ["percentageLimit"]}
    connect, ct1, ct2, module = parent["hardware_devices"]["items"]
    assert connect["supportsMID"]
    assert connect["firmware"] == {"current": "EC 3.98", "target": "EC 3.98"}
    assert ct1["hardware_alias"] != ct2["hardware_alias"]
    assert child["hardware_devices"]["items"][0]["hardware_alias"] == connect["hardware_alias"]
    station_out = report["stations"][0]
    assert [row["hardware_alias"] for row in station_out["modules"]["items"]] == [
        connect["hardware_alias"]
    ] * 2
    assert station_out["smart_device_writes"]["by_operation"] == {"setBrightness": 1}
    assert report["dashboard"]["request_stats"]["smart_device_writes"]["total"] == 2
    assert parent["controllable_nodes"]["count"] == 2
    first, second = parent["controllable_nodes"]["items"]
    assert first["hardware_alias"] == second["hardware_alias"] == module["hardware_alias"]
    assert module["output_count"] == 2
    assert second["device"]["category"] == "OUTPUT_MODULE"
    assert first["nodeType"] == "DIGITAL_OUTPUT"
    assert first["state"] == "OFF"
    assert first["connected"] is True
    assert first["outputIndex"] == 0
    assert first["actions"] == ["Off", "On"]
    assert first["actions_filtered_count"] == 1
    assert "stateUpdateChannel" in first["fields_present"]
    assert second["smartDevice"]["category"] == "RELAY"
    assert "status" not in second
    assert second["actions"] == ["turnOff", "turnOn"]
    assert child["controllable_nodes"] == {"available": True, "count": 0, "items": []}
    assert partial["controllable_nodes"] == {"available": False}
    assert not partial["available"]
    assert partial["hardware_devices"]["available"]
    public = json.dumps(
        [detail["smart_devices"], station_out["modules"], report["dashboard"]]
    ).lower()
    for secret in ("private", "123456", "234567", "345678", "789012"):
        assert secret not in public


@pytest.mark.asyncio
async def test_node_failure_never_triggers_a_write_or_another_read_after_rate_limit():
    client = MagicMock(spec=SmappeeDashboardClient)
    client.monitoring_only = False
    client.async_get_smart_devices = AsyncMock(return_value=[])
    client.async_get_controllable_nodes = AsyncMock(side_effect=[[None], SmappeeRateLimitError(60)])
    client.async_get_location_devices = AsyncMock(return_value=[])
    site = make_site_runtime(site_location_id=1, control_location_ids=[2, 3])
    runtime = make_runtime_data(dashboard=client, sites={1: site})
    inventory = await async_device_inventory(runtime)
    assert list(inventory) == [1, 2]
    assert "controllable_nodes" not in inventory[1]
    client.async_get_location_devices.assert_awaited_once_with(1)
    client.async_execute_device_action.assert_not_awaited()


@pytest.mark.asyncio
async def test_monitoring_only_and_stopping_skip_inventory_mid_download():
    client = MagicMock(spec=SmappeeDashboardClient)
    client.monitoring_only = True
    runtime = make_runtime_data(dashboard=client, sites={1: make_site_runtime(site_location_id=1)})
    assert await async_device_inventory(runtime) == {}
    client.monitoring_only = False

    def stop_after_read(_location):
        runtime.stopping = True
        return []

    client.async_get_smart_devices = AsyncMock(side_effect=stop_after_read)
    assert (await async_device_inventory(runtime))[1]["available"]
    client.async_get_controllable_nodes.assert_not_awaited()
    client.async_get_location_devices.assert_not_awaited()


def test_connector_tracking_describes_conflicting_signals_and_schedule_privacy():
    connector = ConnectorState(
        connector_number=1,
        session_state="STARTED",
        session_cause="CHARGING_FINISHED",
        status_current="CHARGING_FINISHED",
        standard_schedules_enabled=True,
        standard_charging_schedules=[],
        smart_schedules_enabled=False,
        charging_schedules=[
            ChargingSchedule(
                schedule_id="private",
                active=True,
                upcoming=True,
                departure_hours=17,
                day_types=["SUNDAY"],
            ),
            ChargingSchedule(active=False),
        ],
    )
    coord = MagicMock(_session_active_loop_interval=300)
    out = _connector_tracking(connector, coord)
    assert out["session_tracking"] == {
        "effective_session_phase": "active",
        "conflicting_state_signals": True,
        "station_poll_interval_s": 300,
    }
    assert out["charging_schedules"]["smart"] == {
        "available": True,
        "enabled": False,
        "schedule_count": 2,
        "enabled_schedule_count": 1,
        "upcoming_schedule_present": True,
    }
    assert out["charging_schedules"]["standard"]["schedule_count"] == 0
    for secret in ("private", "17", "SUNDAY"):
        assert secret not in json.dumps(out)
    assert _connector_tracking(ConnectorState(connector_number=1), None)["charging_schedules"][
        "smart"
    ] == {"available": False, "enabled": None}
    assert _connector_tracking(None, None) == {}


def test_site_type_and_phase_formats_are_allowlisted():
    assert gateway_type("Genius Flex") == "Genius Flex"
    assert gateway_type("private gateway") is None
    assert gateway_type(None) is None
    details = {
        "phaseType": "THREE_PHASE_WITH_N",
        "allowedPhaseTypes": ["3X400V+N", "PHASEA_PHASEB_PHASEC"],
    }
    assert phase_settings(details) == details
