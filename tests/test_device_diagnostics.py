"""Tests for the per-download smart-device inventory and LED observations."""

import json
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from custom_components.smappee_ev.api.dashboard_client import SmappeeDashboardClient
from custom_components.smappee_ev.api.errors import SmappeeError, SmappeeRateLimitError
from custom_components.smappee_ev.device_diagnostics import (
    async_device_inventory,
    module_inventory,
    phase_field_status,
    phase_settings,
)
from custom_components.smappee_ev.diagnostics import (
    _mqtt_routing_info,
    async_get_config_entry_diagnostics,
)
from custom_components.smappee_ev.models.runtime_data import RuntimeMode
from custom_components.smappee_ev.mqtt_setup import (
    _led_update_info,
    mqtt_routing_diagnostics,
    setup_mqtt,
)
from tests.factories import make_config_entry, make_runtime_data, make_site_runtime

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
