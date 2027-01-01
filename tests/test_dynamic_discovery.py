"""Exercise additions with the real topology parser, MQTT routes and entity factories."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest

from custom_components.smappee_ev import (
    binary_sensor,
    button,
    discovery,
    light,
    lock,
    number,
    select,
    sensor,
    switch,
)
from custom_components.smappee_ev.api.dashboard_client import SmappeeDashboardClient
from custom_components.smappee_ev.api.mqtt_gateway import SmappeeMqtt
from custom_components.smappee_ev.const import DISCOVERY_INTERVAL, DOMAIN, LED_BRIGHTNESS_PROPERTY
from custom_components.smappee_ev.coordinator import SmappeeStationCoordinator
from custom_components.smappee_ev.models.runtime_data import RuntimeData
from custom_components.smappee_ev.mqtt_setup import iter_mqtt_clients
from custom_components.smappee_ev.output_module import OUTPUT_REFRESH_INTERVAL
from custom_components.smappee_ev.runtime_lifecycle import async_shutdown_runtime_resources
from tests import test_mqtt_bootstrap as bootstrap
from tests.ha_common import MockConfigEntry
from tests.test_functional_flows import _FakeDashboard
from tests.test_output_module import module
from tests.test_submeters import heat_pump, sample

real_entry = bootstrap.entry


@pytest.fixture
def dashboard():
    client = MagicMock(spec=SmappeeDashboardClient)
    client.monitoring_only = False
    client.refresh_token = "test"  # noqa: S105
    fixture = _FakeDashboard()
    for name in vars(fixture):
        setattr(client, name, getattr(fixture, name))
    client.async_get_capacity_protection = AsyncMock(return_value={})
    client.async_get_overload_protection = AsyncMock(return_value={})
    client.async_get_load_management = AsyncMock(return_value={})
    client.async_get_location_devices = AsyncMock(return_value=[])
    return client


@pytest.fixture
async def account(hass, dashboard):
    client = dashboard
    entry = MockConfigEntry(domain=DOMAIN, data={})
    entry.add_to_hass(hass)
    runtime = entry.runtime_data = RuntimeData(api=client, dashboard=client, sites={}, mqtt={})
    entities = {}
    for platform in (binary_sensor, button, light, lock, number, select, sensor, switch):
        group = entities[platform] = []
        await platform.async_setup_entry(
            hass, entry, lambda items, _update=False, group=group: group.extend(items)
        )
    with (
        patch.object(SmappeeMqtt, "start", new_callable=AsyncMock),
        patch.object(SmappeeStationCoordinator, "async_start_session_tracking"),
        patch.object(discovery, "async_save_snapshot") as save,
    ):
        try:
            yield entry, client, entities, save
        finally:
            await async_shutdown_runtime_resources(runtime)


async def test_live_site_connector_meter_and_output_discovery(hass, account):
    entry, client, entities, save = account
    runtime = entry.runtime_data
    await discovery.async_discover(hass, entry, client)
    site = runtime.sites[317418]
    station = site.stations["station-uuid"]
    original = station.station_coordinator
    assert all(entities.values())
    save.assert_awaited_once()
    initial = {p: len(items) for p, items in entities.items()}
    old_clients = iter_mqtt_clients(site.mqtt_clients)
    await discovery.async_discover(hass, entry, client)
    assert iter_mqtt_clients(site.mqtt_clients) == old_clients
    save.assert_awaited_once()

    # Even an initially empty output inventory can acquire new controls.
    outputs = site.output_coordinator
    assert outputs.update_interval == DISCOVERY_INTERVAL
    client.async_get_location_devices.return_value = [module()]
    await outputs.async_refresh()
    assert outputs.update_interval == OUTPUT_REFRESH_INTERVAL
    assert len(entities[switch]) == initial[switch] + 2
    await outputs.async_refresh()
    assert len(entities[switch]) == initial[switch] + 2
    client.async_get_location_devices.return_value.append(module("unit_B"))
    await outputs.async_refresh()
    assert len(entities[switch]) == initial[switch] + 4

    get_config = client.async_get_highlevel_configuration.side_effect

    def with_meter(sid):
        cfg = get_config(sid)
        if sid == 317418:
            meter = heat_pump()
            grid = cfg["measurements"][0]["updateChannels"]["activePower"]
            for channel in meter["updateChannels"].values():
                channel.update({key: grid[key] for key in ("name", "userName", "password")})
            cfg["measurements"].append(meter)
        return cfg

    client.async_get_highlevel_configuration.side_effect = with_meter
    await discovery.async_discover(hass, entry, client)
    assert all(mqtt._stop.is_set() for mqtt in old_clients)
    meter = next(
        e
        for e in entities[sensor]
        if isinstance(e, sensor.SubmeterEntity) and e.translation_key == "power"
    )
    assert dr.async_get(hass).async_get_device_by_identifier(
        ("smappee_ev", "submeter:317418:317418:87"), entry.entry_id
    )
    conn = {"uuid": "connector-uuid-2", "id": "device-2", "type": {"category": "CARCHARGER"}}
    client.async_get_smart_devices.return_value.append({**conn, "position": 2})
    client.async_get_charging_station_details.return_value["modules"].append(
        {"position": 2, "smartDevice": conn}
    )
    started, resume = asyncio.Event(), asyncio.Event()
    fetch = original._fetch_connector_state

    async def delayed(*args, **kwargs):
        started.set()
        await resume.wait()
        return await fetch(*args, **kwargs)

    with patch.object(original, "_fetch_connector_state", side_effect=delayed):
        poll = hass.async_create_task(original._async_fetch_data())
        await started.wait()
        try:
            await discovery.async_discover(hass, entry, client)
        finally:
            resume.set()
        assert "connector-uuid-2" in (await poll).connectors
    assert station.station_coordinator is original
    assert "connector-uuid-2" in original.data.connectors
    assert len(entities[select]) == 2
    assert len(entities[switch]) == initial[switch] + 5
    assert len(entities[light]) == initial[light]
    assert len(entities[button]) == initial[button] + 4
    for group in entities.values():
        assert len({e.unique_id for e in group}) == len(group)
    # The existing entity still points to a live reading after a second addition.
    iter_mqtt_clients(site.mqtt_clients)[0]._on_properties(
        "servicelocation/site-uuid/power", sample()
    )
    assert meter.native_value == 1262
    assert save.await_count == 3

    # Incomplete lists leave the entire loaded topology in place.
    client.async_get_charging_station_details.return_value["modules"].pop()
    client.async_get_highlevel_configuration.side_effect = get_config
    await discovery.async_discover(hass, entry, client)
    assert "connector-uuid-2" in station.connectors
    assert save.await_count == 3


async def test_discovery_respects_disabled_polling(hass, account):
    entry, client, _, _ = account
    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    with patch.object(discovery, "async_track_time_interval") as timer:
        discovery.start_discovery(hass, entry, client)
        timer.assert_not_called()


async def test_discovery_lifecycle_and_retry(hass, account):
    entry, client, _, save = account
    runtime = entry.runtime_data
    with patch.object(discovery, "async_track_time_interval") as timer:
        discovery.start_discovery(hass, entry, client)
        _, scan, interval = timer.call_args.args
        assert interval == DISCOVERY_INTERVAL
        client.async_get_service_locations_full_details.side_effect = TimeoutError()
        scan(None)
        first = runtime.discovery_task
        scan(None)
        assert runtime.discovery_task is first
        await first
        save.assert_not_awaited()
        client.async_get_service_locations_full_details.side_effect = ConfigEntryAuthFailed()
        with patch.object(type(entry), "async_start_reauth_if_available") as reauth:
            scan(None)
            await runtime.discovery_task
            reauth.assert_called_once_with(hass)
        gate = asyncio.Event()

        async def block():
            await gate.wait()

        client.async_get_service_locations_full_details.side_effect = block
        scan(None)
        await asyncio.sleep(0)
        await async_shutdown_runtime_resources(runtime)
        timer.return_value.assert_called_once()
        assert runtime.discovery_task.cancelled()
        assert not runtime.site_listeners
        assert not runtime.background_tasks


async def test_incomplete_station_inventory(hass, account):
    entry, client, _, save = account
    with patch.object(discovery, "prepare_site_topologies", return_value=(None, None)):
        await discovery.async_discover(hass, entry, client)
    save.assert_not_awaited()
    await discovery.async_discover(hass, entry, client)
    with patch.object(discovery, "discover_site", return_value=(None, "")):
        await discovery.async_discover(hass, entry, client)
    save.assert_awaited_once()


async def test_new_led_routes_to_existing_light_and_keeps_output_subscription(hass, account):
    entry, client, entities, _ = account
    output = module()
    grid = client.async_get_highlevel_configuration.side_effect(317418)["measurements"][0]
    channel = grid["updateChannels"]["activePower"]
    for control in output["output"]["controls"]:
        control["updateChannel"].update({key: channel[key] for key in ("userName", "password")})
    client.async_get_location_devices.return_value = [output]
    await discovery.async_discover(hass, entry, client)
    site = entry.runtime_data.sites[317418]
    (old_light,) = entities[light]
    sub = site.output_coordinator.messages["unit_A"]
    assert sub.registered
    led = {"uuid": "led-uuid", "id": "led-id", "type": {"category": "LED"}}
    client.async_get_charging_station_details.return_value["modules"].append({"smartDevice": led})
    await discovery.async_discover(hass, entry, client)
    mqtt = iter_mqtt_clients(site.mqtt_clients)[0]
    assert mqtt._output_handlers["servicelocation/site-uuid/outputmodule/unit_A"] is sub
    mqtt._on_properties(
        "servicelocation/site-uuid/etc/led/acledcontroller/v1/devices/updated",
        {
            "deviceUUID": "led-uuid",
            "configurationPropertyValues": [
                {"propertySpecName": LED_BRIGHTNESS_PROPERTY, "value": 73}
            ],
        },
    )
    assert entities[light] == [old_light]
    assert old_light.coordinator.data.station.led_brightness == 73


def add_station(client):
    conn = {
        "uuid": "connector-b",
        "id": "device-b",
        "position": 1,
        "type": {"category": "CARCHARGER"},
    }
    client.async_get_smart_devices.return_value.extend(
        [
            {
                "uuid": "second",
                "id": "station-device-B",
                "serialNumber": "STATION456",
                "type": {"category": "CHARGINGSTATION"},
            },
            conn,
        ]
    )
    details = client.async_get_charging_station_details.return_value
    client.async_get_charging_station_details.side_effect = lambda serial: (
        details if serial == "STATION123" else {"modules": [{"position": 1, "smartDevice": conn}]}
    )


async def test_station_added_only_after_complete_measurements(hass, account):
    entry, client, entities, save = account
    await discovery.async_discover(hass, entry, client)
    site = entry.runtime_data.sites[317418]
    original = site.stations["station-uuid"]
    add_station(client)
    get_config = client.async_get_highlevel_configuration.side_effect
    client.async_get_highlevel_configuration.side_effect = lambda sid: {"measurements": []}
    await discovery.async_discover(hass, entry, client)
    assert site.stations == {"station-uuid": original}
    client.async_get_highlevel_configuration.side_effect = get_config
    await discovery.async_discover(hass, entry, client)
    assert site.stations["station-uuid"] is original
    assert site.stations["second"].station_coordinator.data.connectors.keys() == {"connector-b"}
    assert len(entities[select]) == 2
    del client.async_get_smart_devices.return_value[-2:]
    await discovery.async_discover(hass, entry, client)
    assert "second" in site.stations
    assert save.await_count == 2


@pytest.mark.parametrize("step", ["setup_mqtt", "register_runtime_devices"])
async def test_failed_addition_is_repeated_by_the_next_scan(hass, account, step):
    entry, client, entities, save = account
    await discovery.async_discover(hass, entry, client)
    site = entry.runtime_data.sites[317418]
    add_station(client)
    with patch.object(discovery, step, side_effect=RuntimeError("failed")):
        await discovery.async_discover(hass, entry, client)
    assert len(entities[select]) == 1
    save.assert_awaited_once()

    await discovery.async_discover(hass, entry, client)
    assert len(entities[select]) == 2
    assert entry.runtime_data.mqtt[317418] is site.mqtt_clients
    assert save.await_count == 2
    # Once repeated, later scans leave the MQTT connection alone.
    clients = site.mqtt_clients
    await discovery.async_discover(hass, entry, client)
    assert site.mqtt_clients is clients
    for group in entities.values():
        assert len({e.unique_id for e in group}) == len(group)


async def test_new_site_is_repeated_after_a_failed_addition(hass, account):
    entry, client, entities, save = account
    with patch.object(discovery, "register_runtime_devices", side_effect=RuntimeError("failed")):
        await discovery.async_discover(hass, entry, client)
    assert not entities[select]
    await discovery.async_discover(hass, entry, client)
    assert len(entities[select]) == 1
    assert entry.runtime_data.sites[317418].output_coordinator is not None
    save.assert_awaited_once()


async def test_replacement_mqtt_starts_when_the_old_client_fails_to_stop(hass, account):
    entry, client, entities, _ = account
    await discovery.async_discover(hass, entry, client)
    site = entry.runtime_data.sites[317418]
    add_station(client)
    with (
        patch.object(SmappeeMqtt, "stop", side_effect=RuntimeError("failed")),
        patch.object(discovery, "start_mqtt_clients") as start,
    ):
        await discovery.async_discover(hass, entry, client)
    start.assert_called_once_with(hass, site.mqtt_clients)
    assert len(entities[select]) == 2


async def test_renamed_meter_does_not_block_new_hardware(hass, account, caplog):
    entry, client, entities, _ = account
    get_config = client.async_get_highlevel_configuration.side_effect
    meter = heat_pump()
    grid = get_config(317418)["measurements"][0]["updateChannels"]["activePower"]
    for channel in meter["updateChannels"].values():
        channel.update({key: grid[key] for key in ("name", "userName", "password")})

    def with_meter(sid):
        cfg = get_config(sid)
        if sid == 317418:
            cfg["measurements"].append(meter)
        return cfg

    client.async_get_highlevel_configuration.side_effect = with_meter
    await discovery.async_discover(hass, entry, client)
    site = entry.runtime_data.sites[317418]
    meters = dict(site.site_coordinator.submeters)
    assert meters
    meter["name"] = "Renamed"
    add_station(client)
    await discovery.async_discover(hass, entry, client)
    assert "second" in site.stations
    assert site.site_coordinator.submeters == meters
    assert "missing or changed" not in caplog.text

    # A missing meter still blocks additions, but the log now says so.
    client.async_get_highlevel_configuration.side_effect = get_config
    caplog.set_level("INFO")
    await discovery.async_discover(hass, entry, client)
    assert "missing or changed" in caplog.text


async def test_stop_during_station_refresh_closes_new_coordinator(hass, account):
    entry, client, _, save = account
    await discovery.async_discover(hass, entry, client)
    add_station(client)
    create = discovery._create_coordinators
    new = []

    async def shutdown(hass, added, *args, **kwargs):
        await create(hass, added, *args, **kwargs)
        new.append(added["second"].station_coordinator)
        entry.runtime_data.stopping = True

    with patch.object(discovery, "_create_coordinators", side_effect=shutdown):
        await discovery.async_discover(hass, entry, client)
    assert new[0]._shutdown_requested
    assert "second" not in entry.runtime_data.sites[317418].stations
    save.assert_awaited_once()


async def test_ha_registry_additions_without_reload(
    hass, real_entry, dashboard, enable_custom_integrations
):
    entry = real_entry
    dashboard.async_get_recent_sessions = AsyncMock(return_value=[])
    with (
        patch("custom_components.smappee_ev.create_dashboard_client", return_value=dashboard),
        patch.object(SmappeeMqtt, "start", new_callable=AsyncMock),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        runtime = entry.runtime_data
        registry = er.async_get(hass)

        def charging_states():
            return {
                item.unique_id: item.entity_id
                for item in er.async_entries_for_config_entry(registry, entry.entry_id)
                if item.translation_key == "charging_state"
            }

        before = charging_states()
        assert len(before) == 1
        add_station(dashboard)
        dashboard.async_get_location_devices.return_value = [module()]
        await discovery.async_discover(hass, entry, dashboard)
        await hass.async_block_till_done()
        assert entry.runtime_data is runtime
        after = charging_states()
        assert before.items() <= after.items()
        assert len(after) == 2
        assert {
            item.unique_id
            for item in er.async_entries_for_config_entry(registry, entry.entry_id)
            if item.unique_id.startswith("output_module:")
        } == {"output_module:317418:unit_A:2", "output_module:317418:unit_A:3"}
        assert all(hass.states.get(entity_id) for entity_id in after.values())
        assert await hass.config_entries.async_unload(entry.entry_id)
        assert not runtime.site_listeners
