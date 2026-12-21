"""Regression tests for the two logical controls on a Dashboard Output Module."""

import json
from unittest.mock import AsyncMock, MagicMock, call, patch

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
import pytest

from custom_components.smappee_ev.api.dashboard_client import (
    SmappeeDashboardClient,
    endpoint_template,
)
from custom_components.smappee_ev.api.errors import SmappeeProtocolError
from custom_components.smappee_ev.api.mqtt_gateway import SmappeeMqtt, redact_mqtt_topic
from custom_components.smappee_ev.const import DASHBOARD_REFRESH_INTERVAL, DOMAIN
from custom_components.smappee_ev.device_diagnostics import gateway_type, module_inventory
from custom_components.smappee_ev.diagnostics import (
    _diagnostic_topic,
    async_get_config_entry_diagnostics,
)
from custom_components.smappee_ev.helpers import site_device_identifier
from custom_components.smappee_ev.models.runtime_data import RuntimeMode
from custom_components.smappee_ev.runtime_devices import current_device_identifiers
from custom_components.smappee_ev.runtime_lifecycle import async_shutdown_runtime_resources
from custom_components.smappee_ev.switch import async_setup_entry
from tests.factories import (
    make_config_entry,
    make_runtime_data,
    make_site_runtime,
    make_station_runtime,
)
from tests.ha_common import MockConfigEntry


def module(serial="unit_A", first=False, second=False):
    """The second control maps to channel 1, which has type NONE."""
    return {
        "type": "OUTPUT_MODULE",
        "serialNumber": serial,
        "active": True,
        "firmware": {"current": "1.28"},
        "output": {
            "channels": [
                {"id": 1, "type": "NONE", "enabled": True},
                {"id": 2, "type": "OUTPUT", "enabled": True},
            ],
            "controls": [
                {
                    "id": cid,
                    "name": name,
                    "serialNumber": serial,
                    "active": True,
                    "channels": [channel],
                    "updateChannel": {
                        "protocol": "MQTT",
                        "name": f"servicelocation/site-uuid/outputmodule/{serial}",
                        "userName": "site-uuid",
                        "password": "site-uuid",
                    },
                    "configurations": [
                        {
                            "name": state,
                            "id": f"{cid}/{state}_{state}",
                            "current": on == (state == "ON"),
                            "channelStates": ["NOT_INCLUDED", state] if channel == 2 else [state],
                        }
                        for state in ("ON", "OFF")
                    ],
                }
                for cid, name, channel, on in [
                    (2, "Heat water", 2, first),
                    (3, "Block heating", 1, second),
                ]
            ],
        },
    }


@pytest.fixture
def entry():
    dashboard = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token=None,
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    dashboard._request = AsyncMock(return_value=[module()])
    site = make_site_runtime(
        site_location_id=42,
        control_location_ids=[81, 82],
        stations={
            key: make_station_runtime(station_uuid=key, serial=key, coordinator=None)
            for key in ("first", "second")
        },
    )
    return make_config_entry(runtime_data=make_runtime_data(dashboard=dashboard, sites={42: site}))


async def setup(hass, entry):
    add = MagicMock()
    await async_setup_entry(hass, entry, add)
    return add.call_args.args[0]


async def test_two_stations_share_modules(hass, entry):
    client = entry.runtime_data.dashboard
    client._request.return_value = [module(), module("unit_B", True), {"type": "POWERBOX"}]
    config = MockConfigEntry(domain=DOMAIN, data={})
    config.add_to_hass(hass)
    config.runtime_data = entry.runtime_data
    registry = dr.async_get(hass)
    parent = registry.async_get_or_create(
        config_entry_id=config.entry_id, identifiers={site_device_identifier(42)}
    )
    a, b, c, d = await setup(hass, config)
    client._request.assert_awaited_once_with(
        "GET", "v10/servicelocation/42/devices", return_json=True
    )
    assert a.coordinator.update_interval == DASHBOARD_REFRESH_INTERVAL
    assert a.name == "Heat water"
    assert b.name == "Block heating"
    assert a.device_info == b.device_info
    assert c.device_info == d.device_info
    assert a.device_info.via_device_id == parent.id
    devices = [
        registry.async_get_or_create(
            config_entry_id=config.entry_id, **entity.device_info.as_dict()
        )
        for entity in (a, b, c, d)
    ]
    assert len({device.id for device in devices}) == 2
    assert a.device_info.sw_version == "1.28"
    assert a.device_info.identifiers != c.device_info.identifiers
    assert len({x.unique_id for x in (a, b, c, d)}) == 4
    assert "output_module:42:unit_A" in current_device_identifiers(entry)
    assert [x.is_on for x in (a, b, c, d)] == [False, False, True, False]
    client._request.return_value = [module(second=True)]
    await a.coordinator.async_refresh()
    assert b.is_on
    assert not a.is_on
    assert not c.available
    await async_shutdown_runtime_resources(entry.runtime_data)
    assert not a.available
    assert not b.available


async def test_all_four_dashboard_commands(hass, entry):
    client = entry.runtime_data.dashboard
    a, b = await setup(hass, entry)
    for switch, cid in [(a, 2), (b, 3)]:
        for enabled, state in [(True, "ON"), (False, "OFF")]:
            client._request.reset_mock()
            client._request.side_effect = [
                True,
                [module(first=enabled and cid == 2, second=enabled and cid == 3)],
            ]
            if enabled:
                await switch.async_turn_on()
            else:
                await switch.async_turn_off()
            assert client._request.await_args_list == [
                call(
                    "PUT",
                    f"v10/servicelocation/42/homecontrol/output/unit_A/controls/{cid}/state",
                    json={"id": f"{cid}/{state}_{state}", "name": state},
                    expected=(200, 201, 204),
                ),
                call("GET", "v10/servicelocation/42/devices", return_json=True),
            ]
            assert switch.is_on is enabled
            assert (b if cid == 2 else a).is_on is False
    assert client.request_stats.write_summary()["by_operation"] == {"setOutputState": 4}


async def test_opaque_ids_and_no_optimistic_write(hass, entry):
    data = module()
    configs = data["output"]["controls"][0]["configurations"]
    configs[0]["id"] = "custom/config"
    configs.reverse()
    request = entry.runtime_data.dashboard._request
    request.return_value = [data]
    a, b = await setup(hass, entry)
    request.side_effect = [True, [data]]
    with pytest.raises(HomeAssistantError) as err:
        await a.async_turn_on()
    assert err.value.translation_key == "output_unconfirmed"
    assert request.await_args_list[1].kwargs["json"] == {"id": "custom/config", "name": "ON"}
    assert not a.is_on
    assert not b.is_on


async def test_failures_block_writes_until_read_recovers(hass, entry):
    client = entry.runtime_data.dashboard
    a, b = await setup(hass, entry)
    client._request.side_effect = [TimeoutError(), None, [module()], True, TimeoutError()]
    with pytest.raises(HomeAssistantError):
        await b.async_turn_on()
    assert client.request_stats.write_summary()["failed"] == 1
    assert not a.available
    with pytest.raises(HomeAssistantError) as err:
        await a.async_turn_on()
    assert err.value.translation_key == "output_unavailable"
    await a.coordinator.async_refresh()
    assert a.available
    with pytest.raises(HomeAssistantError):
        await b.async_turn_on()
    assert b.is_on is None
    entry.runtime_data.mode = RuntimeMode.MQTT_ONLY
    await a.coordinator.async_refresh()
    assert not a.available
    assert client._request.await_count == 6


async def test_skip_invalid_or_ambiguous_controls(hass, entry):
    data = module()
    rows = data["output"]["controls"]
    row = rows[0]
    rows.extend(
        [
            None,
            dict(row, id=4, active=False),
            dict(row, id=5, configurations=[]),
            dict(row, id=6, serialNumber="wrong"),
            dict(row, id="../4"),
            dict(row, id=7),
            dict(row, id=7),
            dict(row, id=8, configurations=[{"id": "a", "name": "ON"}, {"id": "a", "name": "OFF"}]),
        ]
    )
    rows[1]["configurations"][0]["current"] = True
    entry.runtime_data.dashboard._request.return_value = [
        None,
        module("bad/path"),
        module(True),
        dict(module("inactive"), active=False),
        module("dup"),
        module("dup"),
        data,
    ]
    a, b = await setup(hass, entry)
    assert a.available
    assert not b.available
    assert b.is_on is None
    with pytest.raises(HomeAssistantError):
        await b.async_turn_off()
    assert entry.runtime_data.dashboard._request.await_count == 1


@pytest.mark.parametrize("response", [[], None, TimeoutError()])
async def test_optional_inventory(hass, entry, response):
    client = entry.runtime_data.dashboard
    entry.runtime_data.mode = RuntimeMode.MQTT_ONLY
    assert await setup(hass, entry) == []
    client._request.assert_not_awaited()
    entry.runtime_data.mode = RuntimeMode.NORMAL
    client._request.side_effect = [response]
    assert await setup(hass, entry) == []
    assert client._request.await_count == 1


async def test_output_mqtt_diagnostics_only(hass, entry):
    client = entry.runtime_data.dashboard
    gw = SmappeeMqtt(
        service_location_uuid="site-uuid",
        service_location_id=42,
        serial_number="station",
        client_id="test",
        on_properties=MagicMock(),
    )
    entry.runtime_data.mqtt[42] = gw
    a, b = await setup(hass, entry)
    channel = module()["output"]["controls"][0]["updateChannel"]
    topic = channel["name"]
    assert not gw.register_output_topic("unit_A", dict(channel, userName="other"), MagicMock())
    assert not gw.register_output_topic(
        "unit_A", dict(channel, name="servicelocation/site-uuid/#"), MagicMock()
    )
    mqtt = AsyncMock()
    await gw._subscribe_all(mqtt)
    assert [c.args[0] for c in mqtt.subscribe.await_args_list].count(topic) == 1

    def deny_module(name, qos):
        if name == topic:
            raise TimeoutError

    mqtt.subscribe.side_effect = deny_module
    await gw._subscribe_all(mqtt)
    gw._dispatch_message(
        topic, {"state": "private", "controls": [{"name": "secret"}], "secret": 1}, ""
    )
    gw._on_properties.assert_not_called()
    assert "unit_A" not in redact_mqtt_topic(topic)
    assert "unit_A" not in _diagnostic_topic(topic)
    assert not a.is_on
    assert not b.is_on
    client.async_get_smart_devices = AsyncMock(return_value=[])
    client.async_get_controllable_nodes = AsyncMock(return_value=[])
    with patch(
        "custom_components.smappee_ev.diagnostics.async_get_integration", new_callable=AsyncMock
    ):
        report = await async_get_config_entry_diagnostics(hass, entry)
    detail = report["sites_detail"][0]
    assert detail["output_modules"]["mqtt"] == [
        {"registered": True, "received": 1, "last_fields": ["controls", "state"]}
    ]
    item = detail["smart_devices"][0]["hardware_devices"]["items"][0]
    assert item["output_count"] == 2
    assert item["output_controls"][1] == {
        "index": 1,
        "active": True,
        "binary": True,
        "is_on": False,
        "mqtt": True,
    }
    for secret in (
        "unit_A",
        "site-uuid",
        "Heat water",
        "Block heating",
        "secret",
        "private",
        "2/ON_ON",
    ):
        assert secret not in json.dumps([item, detail["output_modules"]])


async def test_reject_unsafe_paths(entry):
    client = entry.runtime_data.dashboard
    with pytest.raises(SmappeeProtocolError):
        await client.async_set_output_state(42, "../test", "2", "config", True)
    client._request.assert_not_awaited()
    assert (
        endpoint_template(
            "PUT", "v10/servicelocation/42/homecontrol/output/unit/controls/test/state"
        )
        == "PUT v10/servicelocation/{}/homecontrol/output/{}/controls/{}/state"
    )
    assert gateway_type("SMAPPEE2") == "SMAPPEE2"
    assert module_inventory({"modules": [{"type": "SMAPPEE2"}]})["items"][0]["type"] == "SMAPPEE2"
