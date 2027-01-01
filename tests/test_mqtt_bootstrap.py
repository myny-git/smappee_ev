"""Outage bootstrap, persistence, control isolation and Dashboard recovery."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import ServiceCall
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.storage import Store
import pytest

from custom_components.smappee_ev import (
    _async_prepare_runtime,
    _bootstrap_error_priority,
    async_remove_entry,
    async_setup_entry,
    async_unload_entry,
    button,
    light,
    number,
    select,
    sensor,
    services,
    switch,
)
from custom_components.smappee_ev.api.dashboard_client import SmappeeDashboardClient
from custom_components.smappee_ev.api.device_handle import SmappeeDeviceHandle
from custom_components.smappee_ev.api.errors import (
    SmappeeConnectionError,
    SmappeeMaintenanceError,
    SmappeeProtocolError,
    SmappeeServerError,
    SmappeeTransientError,
)
from custom_components.smappee_ev.const import CONF_DASHBOARD_REFRESH_TOKEN, DOMAIN
from custom_components.smappee_ev.coordinator import (
    SmappeeSiteCoordinator,
    SmappeeStationCoordinator,
)
from custom_components.smappee_ev.coordinators.storage import StorageMeasurements
from custom_components.smappee_ev.dashboard_discovery import create_dashboard_client
from custom_components.smappee_ev.models.runtime_data import (
    RuntimeData,
    RuntimeMode,
    SmappeeConnectorRuntime,
    SmappeeSiteRuntime,
    SmappeeStationRuntime,
)
from custom_components.smappee_ev.models.state import (
    ConnectorState,
    IntegrationData,
    SiteData,
    SiteState,
    StationState,
)
from custom_components.smappee_ev.mqtt_bootstrap import (
    async_load_snapshot,
    async_save_snapshot,
    bootstrap_store,
    build_cached_runtime,
    snapshot_from_runtime,
)
from custom_components.smappee_ev.mqtt_recovery import (
    _async_recover,
    _schedule_reload,
    start_recovery,
)
from custom_components.smappee_ev.runtime_devices import (
    current_device_identifiers,
    register_runtime_devices,
)
from custom_components.smappee_ev.runtime_lifecycle import async_shutdown_runtime_resources
from tests.ha_common import MockConfigEntry, async_fire_time_changed
from tests.test_dashboard_client import _Response, _Session
from tests.test_storage import storage_config

TOPIC = "servicelocation/site-uuid/power"


@pytest.mark.parametrize("gateway", ["gateway", None])
async def test_legacy_cache_migration_does_not_guess_child_gateway(hass, entry, online, gateway):
    snapshot = snapshot_from_runtime(online, entry)
    saved = snapshot["sites"][0]
    saved["metadata"].pop("tracking_serials")
    saved["metadata"]["gateway_serial"] = gateway
    saved["metadata"]["control_location_ids"] = [2]
    for station in saved["stations"].values():
        station["metadata"]["control_location_id"] = 2
        # This inherited value existed in the old format; it is not evidence
        # that location 2 really uses the site's physical gateway.
        station["metadata"]["gateway_serial"] = "gateway"
        station["client"]["service_location_id"] = 2
    original = deepcopy(snapshot)
    api = dashboard()
    api._request = AsyncMock()
    cached = build_cached_runtime(hass, entry, api, snapshot)
    assert snapshot == original
    expected = {"1": gateway} if gateway else {}
    assert cached.sites[1].tracking_serials == expected
    mqtt = cached.sites[1].mqtt_clients
    assert mqtt._tracking_serials == expected
    mqtt._client = type("Client", (), {"publish": AsyncMock()})()
    await mqtt._publish_tracking_once()
    assert mqtt._client.publish.await_count == (1 if gateway else 0)
    mqtt._on_properties(TOPIC, {"activePowerData": [3200, 1600]})
    assert cached.sites[1].site_coordinator.data.site.grid_power_total == 3200
    coord = cached.sites[1].stations["station-1"].station_coordinator
    assert coord.data.connectors["connector-1"].power_total == 1600
    api._request.assert_not_awaited()
    assert cached.mode is RuntimeMode.MQTT_ONLY
    assert coord.monitoring_only
    await async_shutdown_runtime_resources(cached)


async def test_storage_survives_cached_bootstrap_without_changing_existing_entities(
    hass, entry, online
):
    site = online.sites[1]
    storage = storage_config()
    site.highlevel_configs[1]["measurements"].extend(storage["measurements"])
    site.site_coordinator.storage_measurements = StorageMeasurements(site.highlevel_configs)
    before = MagicMock()
    entry.runtime_data = online
    await sensor.async_setup_entry(hass, entry, before)
    snapshot = snapshot_from_runtime(online, entry)
    cached = build_cached_runtime(hass, entry, dashboard(), snapshot)
    entry.runtime_data = cached
    after = MagicMock()
    await sensor.async_setup_entry(hass, entry, after)
    assert {entity.unique_id for entity in before.call_args.args[0]} == {
        entity.unique_id for entity in after.call_args.args[0]
    }
    coord = cached.sites[1].site_coordinator
    assert coord.data.site.storage_power_total is None
    assert coord._handle_power("servicelocation/test/power", {"channelData": [0] * 9 + [-318]})
    assert coord.data.site.storage_power_total == -318
    assert (
        len(
            [
                entity
                for entity in after.call_args.args[0]
                if isinstance(entity, sensor.SiteBatteryEnergy)
            ]
        )
        == 2
    )


@pytest.fixture
def entry(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=6,
        unique_id="smappee_ev:user",
        data={"username": "user", "password": "password", "dashboard_refresh_token": "refresh"},
    )
    entry.add_to_hass(hass)
    return entry


def dashboard(session=None):
    return SmappeeDashboardClient(
        username="user",
        password="password",  # noqa: S106 - synthetic credential
        refresh_token="refresh",  # noqa: S106
        session=session or MagicMock(),
        token_update_callback=MagicMock(),
    )


@pytest.fixture
async def online(hass, entry):
    """Real coordinators with representative normalized discovery, no remote I/O."""
    api = dashboard()
    site = SmappeeSiteRuntime(
        site_location_id=1,
        site_name="Home",
        site_function_type="LOCATION",
        site_uuid="site-uuid",
        gateway_serial="gateway",
        gateway_type="GENIUS",
        control_location_ids=[1],
        measurement_location_ids=[1],
    )
    site_coord = SmappeeSiteCoordinator(
        hass,
        site_location_id=1,
        site_name="Home",
        site_uuid="site-uuid",
        gateway_serial="gateway",
        gateway_type="GENIUS",
        update_interval=30,
        config_entry=entry,
    )
    site_coord.async_set_updated_data(SiteData(site=SiteState()))
    site.site_coordinator = site_coord
    channel = {
        "protocol": "MQTT",
        "name": TOPIC,
        "userName": "mqtt-user",
        "password": "mqtt-secret",
        "aspectPaths": [{"path": "$.activePowerData[0]"}],
    }
    site.highlevel_configs = {
        1: {
            "measurements": [
                {"type": "GRID", "updateChannels": {"activePower": channel}},
                {
                    "type": "APPLIANCE",
                    "appliance": {"type": "CAR_CHARGER"},
                    "updateChannels": {"activePower": channel},
                },
            ]
        }
    }
    for index in (1, 2):
        key = f"station-{index}"
        ckey = f"connector-{index}"
        client = SmappeeDeviceHandle(
            "gateway", key, key, 1, is_station=True, charging_station_serial=key, site_location_id=1
        )
        connector_client = SmappeeDeviceHandle(
            "gateway",
            ckey,
            ckey,
            1,
            connector_number=1,
            charging_station_serial=key,
            site_location_id=1,
        )
        coord = SmappeeStationCoordinator(
            hass,
            client,
            {ckey: connector_client},
            30,
            config_entry=entry,
            dashboard_client=api,
            site_name="Home",
            gateway_serial="gateway",
        )
        coord.async_set_updated_data(
            IntegrationData(
                station=StationState(), connectors={ckey: ConnectorState(connector_number=1)}
            )
        )
        coord._power_index_maps_by_topic = {
            TOPIC: {
                "grid": {},
                "pv": {},
                "cars": {
                    ckey: {
                        "position": 1,
                        "serial": None,
                        "power": [index],
                        "power_field": "activePowerData",
                    }
                },
            }
        }
        bucket = SmappeeStationRuntime(
            site_location_id=1,
            control_location_id=1,
            site_name="Home",
            gateway_serial="gateway",
            gateway_type="GENIUS",
            control_name="Home",
            control_uuid="site-uuid",
            control_function_type="LOCATION",
            station_name=key,
            charging_station_serial=key,
            charging_station_model="EV Wall",
            station_client=client,
            station_coordinator=coord,
            site_coordinator=site_coord,
            connectors={ckey: SmappeeConnectorRuntime(ckey, ckey, 1, connector_client)},
        )
        site.stations[key] = bucket
    site_coord._power_index_maps_by_topic = {
        TOPIC: {"grid": {"power": [0], "power_field": "activePowerData"}, "pv": {}, "cars": {}}
    }
    runtime = RuntimeData(api=api, dashboard=api, sites={1: site}, mqtt={})
    yield runtime
    await async_shutdown_runtime_resources(runtime)


@pytest.fixture
def snapshot(online, entry):
    return snapshot_from_runtime(online, entry)


async def test_private_store_roundtrip_and_entry_removal(
    hass, entry, online, snapshot, hass_storage
):
    await async_save_snapshot(hass, entry, online)
    loaded = await async_load_snapshot(hass, entry)
    assert loaded["sites"] == snapshot["sites"]
    # The snapshot holds MQTT credentials: owner-only file, never half-written.
    with patch("custom_components.smappee_ev.mqtt_bootstrap.Store", wraps=Store) as store_class:
        bootstrap_store(hass, entry)
    assert store_class.call_args.kwargs == {"private": True, "atomic_writes": True}
    assert "mqtt-secret" in json.dumps(loaded)
    assert '"recent_sessions"' not in json.dumps(loaded)
    assert '"password": "password"' not in json.dumps(loaded)
    await async_remove_entry(hass, entry)
    assert await async_load_snapshot(hass, entry) is None


@pytest.mark.parametrize(
    "change",
    [
        lambda s: s.update(schema_version=2),
        lambda s: s.update(entry_id="other"),
        lambda s: s.update(account="other"),
        lambda s: s.update(fetched_at="not-a-date"),
        lambda s: s.update(sites=[]),
        lambda s: s["sites"][0]["metadata"].update(tracking_serials=None),
        lambda s: s["sites"][0]["metadata"].update(tracking_serials={"1": 42}),
        lambda s: s["sites"].append(deepcopy(s["sites"][0])),
        lambda s: s["sites"][0].update(specs=[]),
        lambda s: s["sites"][0].update(stations={}),
        lambda s: s["sites"][0].update(power_maps={TOPIC: {"cars": {"unknown": {}}}}),
        lambda s: s["sites"][0]["power_maps"][TOPIC]["grid"].update(power=[-1]),
        lambda s: s["sites"][0]["stations"]["station-1"]["metadata"].update(site_location_id=9),
        lambda s: s["sites"][0]["stations"]["station-1"]["connectors"]["connector-1"][
            "metadata"
        ].update(connector_key="wrong"),
    ],
)
async def test_invalid_snapshot_is_ignored(hass, entry, snapshot, change, hass_storage, caplog):
    change(snapshot)
    await bootstrap_store(hass, entry).async_save(snapshot)
    assert await async_load_snapshot(hass, entry) is None
    assert all(
        "mqtt-secret" not in record.getMessage()
        for record in caplog.records
        if record.name.startswith("custom_components.smappee_ev")
    )


async def test_incomplete_bootstrap_keeps_previous_snapshot(hass, entry, online, hass_storage):
    await async_save_snapshot(hass, entry, online)
    before = await async_load_snapshot(hass, entry)
    online.sites[1].measurement_location_ids.append(2)
    await async_save_snapshot(hass, entry, online)
    assert await async_load_snapshot(hass, entry) == before


async def test_cached_submeter_routes_and_registry(hass, entry, online):
    """Keep device identity and independent MQTT freshness in monitoring mode."""
    measurements = online.sites[1].highlevel_configs[1]["measurements"]
    channel = deepcopy(measurements[0]["updateChannels"]["activePower"])
    channel["aspectPaths"] = [{"path": "$.activePowerData[3]"}]
    measurements.append(
        {
            "type": "APPLIANCE",
            "id": 42,
            "name": "Boiler",
            "updateChannels": {"activePower": channel},
        }
    )
    snapshot = snapshot_from_runtime(online, entry)
    for spec in snapshot["sites"][0]["specs"]:
        if spec["role"] != "submeter":
            # Existing installations may have a pre-beta snapshot.
            del spec["meter_id"], spec["meter_name"]
    cached = build_cached_runtime(hass, entry, dashboard(), snapshot)
    entry.runtime_data = cached
    try:
        register_runtime_devices(hass, entry)
        registry = dr.async_get(hass)
        identifier = "submeter:1:1:42"
        assert identifier in current_device_identifiers(entry)
        device = registry.async_get_device_by_identifier((DOMAIN, identifier), entry.entry_id)
        assert device.name == "Boiler"
        assert (
            device.via_device_id
            == registry.async_get_device_by_identifier((DOMAIN, "site:1"), entry.entry_id).id
        )
        added = MagicMock()
        await sensor.async_setup_entry(hass, entry, added)
        power = next(
            e
            for e in added.call_args.args[0]
            if isinstance(e, sensor.SubmeterSensor) and e.translation_key == "power"
        )
        mqtt = cached.mqtt[1]
        mqtt._on_conn(True)
        mqtt._on_properties(TOPIC, {"activePowerData": [11, 12, 13]})
        assert power.available is False
        mqtt._on_properties(TOPIC, {"activePowerData": [11, 12, 13, 14]})
        assert power.available is True
        assert power.native_value == 14
        assert cached.sites[1].site_coordinator.data.site.grid_power_total == 11
        mqtt._on_conn(False)
        assert power.available is False
    finally:
        await async_shutdown_runtime_resources(cached)


async def test_cached_runtime_routes_live_data_and_preserves_ids(hass, entry, snapshot, online):
    api = dashboard()
    cached = build_cached_runtime(hass, entry, api, snapshot)
    entry.runtime_data = cached
    try:
        mqtt = cached.mqtt[1]
        assert len(mqtt._mqtt_specs) == 2
        site = cached.sites[1]
        for key, bucket in site.stations.items():
            ckey, connector = next(iter(bucket.connectors.items()))
            entity = sensor.ConnectorPowerSensor(
                bucket.station_coordinator, connector.connector_client, 1, key, ckey
            )
            old = online.sites[1].stations[key]
            old_entity = sensor.ConnectorPowerSensor(
                old.station_coordinator, old.connectors[ckey].connector_client, 1, key, ckey
            )
            assert entity.unique_id == old_entity.unique_id
            assert entity.available is False
            assert bucket.station_coordinator.update_interval is None
            assert not bucket.station_coordinator._session_tracking_started
        mqtt._on_conn(True)
        assert entity.available is False  # Broker connection alone is insufficient.
        mqtt._on_properties(TOPIC, {"activePowerData": [100, 200, 300]})
        assert site.site_coordinator.data.site.grid_power_total == 100
        assert (
            site.stations["station-1"]
            .station_coordinator.data.connectors["connector-1"]
            .power_total
            == 200
        )
        assert entity.available is True
        assert entity.native_value == 300
        with patch(
            "custom_components.smappee_ev.coordinators.freshness.datetime",
        ) as clock:
            clock.now.return_value = datetime.now(UTC) + timedelta(minutes=6)
            assert entity.available is False
        mqtt._on_conn(False)
        assert entity.available is False
        assert bucket.station_coordinator.update_interval is None
        api._session.request.assert_not_called()
    finally:
        await async_shutdown_runtime_resources(cached)


@pytest.mark.parametrize("platform", [button, light, number, select, switch])
async def test_all_controls_unavailable_in_cached_runtime(hass, entry, snapshot, platform):
    cached = build_cached_runtime(hass, entry, dashboard(), snapshot)
    entry.runtime_data = cached
    try:
        add = MagicMock()
        await platform.async_setup_entry(hass, entry, add)
        entities = add.call_args.args[0]
        assert entities
        assert all(not entity.available for entity in entities)
    finally:
        await async_shutdown_runtime_resources(cached)


@pytest.mark.parametrize(
    ("method", "args"),
    [
        ("set_charging_mode", ("STANDARD",)),
        ("pause_charging", ()),
        ("stop_charging", ()),
        ("set_brightness", (10,)),
        ("set_available", ()),
        ("set_unavailable", ()),
        ("restart_charging_station", ()),
        ("set_offline_charging_config", (True, 6)),
    ],
)
async def test_direct_handle_commands_blocked_before_io(hass, entry, snapshot, method, args):
    api = dashboard()
    cached = build_cached_runtime(hass, entry, api, snapshot)
    try:
        client = cached.sites[1].stations["station-1"].station_client
        with pytest.raises(HomeAssistantError) as err:
            await getattr(client, method)(*args)
        assert err.value.translation_key == "mqtt_only"
        api._session.request.assert_not_called()
        api._session.post.assert_not_called()
    finally:
        await async_shutdown_runtime_resources(cached)


async def test_domain_service_and_site_number_blocked(hass, entry, snapshot):
    api = dashboard()
    cached = build_cached_runtime(hass, entry, api, snapshot)
    entry.runtime_data = cached
    entry.mock_state(hass, ConfigEntryState.LOADED)
    try:
        call = ServiceCall(
            domain=DOMAIN, service="start_charging", data={"connector_id": 1}, hass=hass
        )
        with pytest.raises(HomeAssistantError) as err:
            await services.handle_start_charging(call)
        assert err.value.translation_key == "mqtt_only"
        for cls in (
            number.SmappeeCapacityMaximumPowerNumber,
            number.SmappeeOverloadMaximumLoadNumber,
        ):
            entity = cls(
                coordinator=cached.sites[1].stations["station-1"].station_coordinator, sid=1
            )
            with pytest.raises(HomeAssistantError):
                await entity.async_set_native_value(5)
        toggle = switch.SmappeeCapacityProtectionSwitch(
            coordinator=cached.sites[1].stations["station-1"].station_coordinator,
            sid=1,
            write_lock=cached.sites[1].capacity_protection_lock,
        )
        with pytest.raises(HomeAssistantError) as err:
            await toggle.async_turn_off()
        assert err.value.translation_key == "mqtt_only"
        api._session.request.assert_not_called()
    finally:
        await async_shutdown_runtime_resources(cached)


@pytest.mark.parametrize(
    "error",
    [SmappeeMaintenanceError, SmappeeConnectionError, SmappeeServerError, SmappeeTransientError],
)
async def test_setup_outage_uses_saved_snapshot(hass, entry, online, error, hass_storage):
    await async_save_snapshot(hass, entry, online)
    with (
        patch("custom_components.smappee_ev._async_prepare_runtime", side_effect=error("outage")),
        patch("custom_components.smappee_ev.start_mqtt_clients") as start,
        patch("custom_components.smappee_ev.start_recovery") as recover,
        patch.object(hass.config_entries, "async_forward_entry_setups", new=AsyncMock()),
        patch.object(hass.config_entries, "async_unload_platforms_or_raise", return_value=None),
    ):
        assert await async_setup_entry(hass, entry) is None
        assert entry.runtime_data.mode is RuntimeMode.MQTT_ONLY
        start.assert_called_once()
        recover.assert_called_once()
        assert await async_unload_entry(hass, entry) is None
        assert entry.runtime_data.stopping


@pytest.mark.parametrize(
    "error",
    [
        SmappeeMaintenanceError,
        SmappeeConnectionError,
        SmappeeServerError,
        SmappeeTransientError,
        ConfigEntryAuthFailed,
        SmappeeProtocolError,
    ],
)
async def test_no_snapshot_or_disallowed_error_never_starts_mqtt(hass, entry, error):
    with (
        patch("custom_components.smappee_ev._async_prepare_runtime", side_effect=error("failed")),
        patch("custom_components.smappee_ev.start_mqtt_clients") as start,
    ):
        with pytest.raises((ConfigEntryNotReady, ConfigEntryAuthFailed, SmappeeProtocolError)):
            await async_setup_entry(hass, entry)
        start.assert_not_called()


async def test_normal_setup_saves_bootstrap(hass, entry, online, hass_storage):
    with (
        patch("custom_components.smappee_ev._async_prepare_runtime", return_value=online),
        patch("custom_components.smappee_ev._start_runtime_background_work"),
        patch.object(hass.config_entries, "async_forward_entry_setups", new=AsyncMock()),
    ):
        assert await async_setup_entry(hass, entry) is None
    assert entry.runtime_data.mode is RuntimeMode.NORMAL
    assert await async_load_snapshot(hass, entry) is not None


@pytest.mark.parametrize("extra_stale_connector", [False, True])
async def test_recovery_requires_full_discovery_then_schedules_one_reload(
    hass, entry, snapshot, online, extra_stale_connector
):
    if extra_stale_connector:
        coord = online.sites[1].stations["station-1"].station_coordinator
        coord.data.connectors["old-connector"] = ConnectorState(
            connector_number=99, api_available=False
        )
    cached = build_cached_runtime(hass, entry, dashboard(), snapshot)
    entry.runtime_data = cached
    prepare = AsyncMock(side_effect=[SmappeeServerError("offline"), online])
    try:
        with patch.object(hass.config_entries, "async_reload", return_value=True) as reload:
            with patch(
                "custom_components.smappee_ev.mqtt_recovery.asyncio.sleep", new=AsyncMock()
            ) as sleep:
                await _async_recover(hass, entry, cached, prepare)
                assert prepare.await_count == 2
                assert sleep.await_args_list[0].args == (30.0,)
            await asyncio.sleep(0)
            await hass.async_block_till_done()
            reload.assert_awaited_once_with(entry.entry_id)
            assert online.stopping  # Probe resources closed before reload.
    finally:
        await async_shutdown_runtime_resources(cached)


@pytest.mark.parametrize("has_token", [True, False], ids=["expired", "missing"])
async def test_mqtt_recovery_restores_existing_entry_and_rotates_on_restart(
    hass, entry, snapshot, online, has_token
):
    """Recovery can repair saved credentials before reloading the same entry."""
    if not has_token:
        data = dict(entry.data)
        del data[CONF_DASHBOARD_REFRESH_TOKEN]
        hass.config_entries.async_update_entry(entry, data=data)
    original = dict(entry.data)
    cached = build_cached_runtime(hass, entry, dashboard(), snapshot)
    entry.runtime_data = cached
    expires = int(time.time() * 1000) + 300_000
    session = _Session(
        posts=[
            *([_Response(401)] if has_token else []),
            _Response(
                200,
                {
                    "token": "access",
                    "refreshToken": "restored",
                    "tokenExpirationTimestamp": expires,
                },
            ),
            _Response(
                200,
                {"token": "next", "refreshToken": "rotated", "tokenExpirationTimestamp": expires},
            ),
        ]
    )

    async def prepare(_hass, _entry, client):
        assert await client.async_ensure_auth()
        assert await client.async_ensure_auth()
        return online

    try:
        with (
            patch(
                "custom_components.smappee_ev.mqtt_recovery.async_get_clientsession",
                return_value=session,
            ),
            patch.object(hass.config_entries, "async_schedule_reload") as reload,
            patch.object(entry, "async_start_reauth_if_available") as reauth,
        ):
            with patch(
                "custom_components.smappee_ev.mqtt_recovery.asyncio.sleep",
                side_effect=[None, asyncio.CancelledError()],
            ):
                await _async_recover(hass, entry, cached, prepare)
            await hass.async_block_till_done()
            reload.assert_called_once_with(entry.entry_id)
            reauth.assert_not_called()
        assert entry.data == {**original, CONF_DASHBOARD_REFRESH_TOKEN: "restored"}
        assert cached.mode is RuntimeMode.MQTT_ONLY
        assert not cached.stopping
        restarted = create_dashboard_client(hass, entry, session)
        assert await restarted.async_ensure_auth()
        assert session.post_calls[-1][1]["json"] == {"refreshToken": "restored", "language": "nl"}
        assert entry.data == {**original, CONF_DASHBOARD_REFRESH_TOKEN: "rotated"}
        assert len(session.post_calls) == (3 if has_token else 2)
    finally:
        await async_shutdown_runtime_resources(cached)


async def test_recovery_auth_failure_starts_reauth_and_keeps_monitoring(hass, entry, snapshot):
    cached = build_cached_runtime(hass, entry, dashboard(), snapshot)
    entry.runtime_data = cached
    try:
        with (
            patch("custom_components.smappee_ev.mqtt_recovery.asyncio.sleep", new=AsyncMock()),
            patch.object(entry, "async_start_reauth_if_available") as reauth,
            patch.object(hass.config_entries, "async_reload", new=AsyncMock()) as reload,
        ):
            await _async_recover(
                hass, entry, cached, AsyncMock(side_effect=ConfigEntryAuthFailed())
            )
            reauth.assert_called_once_with(hass)
            reload.assert_not_awaited()
            assert not cached.stopping
    finally:
        await async_shutdown_runtime_resources(cached)


async def test_unload_cancels_recovery_and_freshness_callbacks(hass, entry, snapshot):
    cached = build_cached_runtime(hass, entry, dashboard(), snapshot)
    entry.runtime_data = cached
    probe = AsyncMock()
    start_recovery(hass, entry, cached, probe)
    tasks = list(cached.background_tasks)
    assert len(tasks) == 1
    await async_shutdown_runtime_resources(cached)
    assert all(task.done() for task in tasks)
    assert not cached.cleanup_callbacks
    probe.assert_not_awaited()
    with patch.object(hass.config_entries, "async_reload", new=AsyncMock()) as reload:
        _schedule_reload(hass, entry, cached)
        reload.assert_not_awaited()


async def test_recovery_reload_is_skipped_for_a_replaced_runtime(hass, entry, snapshot):
    """A reload queued by an old runtime must not reload the runtime that replaced it."""
    cached = build_cached_runtime(hass, entry, dashboard(), snapshot)
    replacement = build_cached_runtime(hass, entry, dashboard(), snapshot)
    try:
        with patch.object(hass.config_entries, "async_schedule_reload") as schedule:
            entry.runtime_data = cached
            _schedule_reload(hass, entry, cached)
            schedule.assert_called_once_with(entry.entry_id)

            schedule.reset_mock()
            entry.runtime_data = replacement
            _schedule_reload(hass, entry, cached)
            schedule.assert_not_called()
    finally:
        await async_shutdown_runtime_resources(cached)
        await async_shutdown_runtime_resources(replacement)


@pytest.mark.parametrize("failure", [aiohttp.ClientConnectionError, TimeoutError])
@pytest.mark.parametrize("method", ["login", "refresh", "request"])
async def test_transport_failure_entering_response_propagates(failure, method):
    context = MagicMock()
    context.__aenter__ = AsyncMock(side_effect=failure("private-network-details"))
    session = MagicMock()
    session.post.return_value = session.request.return_value = context
    api = dashboard(session)
    api.async_ensure_auth = AsyncMock(return_value=True)
    request = api._request if method == "request" else getattr(api, f"async_{method}")
    args = ("GET", "example") if method == "request" else ()
    with pytest.raises(SmappeeConnectionError) as err:
        await request(*args)
    assert "private-network-details" not in str(err.value)


@pytest.mark.parametrize("status", [500, 502, 503, 504])
async def test_http_outage_does_not_report_setting_success(status):
    api = dashboard(_Session(posts=[_Response(status, text="private-server-body")]))
    with pytest.raises(SmappeeServerError) as err:
        await api.async_set_capacity_protection(1, True, 5)
    assert "private-server-body" not in str(err.value)


async def test_invalid_login_content_type_is_not_a_connection_outage():
    response = _Response(200, text="unexpected HTML")
    response.json = AsyncMock(side_effect=aiohttp.ContentTypeError(MagicMock(), ()))
    api = dashboard(_Session(posts=[response]))
    with pytest.raises(SmappeeProtocolError):
        await api.async_login()


@pytest.mark.parametrize("reverse", [False, True])
async def test_bootstrap_auth_wins_over_outage_and_success_is_cleaned_up(
    hass, entry, online, reverse
):
    topology_a, topology_b = MagicMock(site_location_id=1), MagicMock(site_location_id=2)
    outcomes = [SmappeeMaintenanceError("maintenance"), ConfigEntryAuthFailed("reauth")]
    if reverse:
        outcomes.reverse()
    with (
        patch(
            "custom_components.smappee_ev.load_dashboard_topologies",
            return_value=[topology_a, topology_b],
        ),
        patch("custom_components.smappee_ev.prepare_site_topologies", side_effect=outcomes),
        pytest.raises(ConfigEntryAuthFailed),
    ):
        await _async_prepare_runtime(hass, entry, dashboard())
    assert _bootstrap_error_priority(asyncio.CancelledError()) < _bootstrap_error_priority(
        ConfigEntryAuthFailed()
    )
    assert _bootstrap_error_priority(SmappeeTransientError()) == 4
    assert _bootstrap_error_priority(ValueError()) < _bootstrap_error_priority(SmappeeServerError())


@pytest.mark.parametrize("legacy_snapshot", [False, True])
async def test_entry_loaded_through_outage_reload_and_normal_recovery(
    hass, entry, online, hass_storage, enable_custom_integrations, legacy_snapshot
):
    """Exercise real HA platform setup/unload and stable registry identities."""
    from homeassistant.helpers import entity_registry as er

    await async_save_snapshot(hass, entry, online)
    if legacy_snapshot:
        store = bootstrap_store(hass, entry)
        saved = await store.async_load()
        for site in saved["sites"]:
            site["metadata"].pop("tracking_serials")
        await store.async_save(saved)
    with (
        patch(
            "custom_components.smappee_ev._async_prepare_runtime",
            side_effect=SmappeeMaintenanceError("maintenance"),
        ) as prepare,
        patch("custom_components.smappee_ev.api.mqtt_gateway.SmappeeMqtt.start", new=AsyncMock()),
        patch("custom_components.smappee_ev.start_recovery"),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.mode is RuntimeMode.MQTT_ONLY
        if legacy_snapshot:
            assert entry.runtime_data.sites[1].tracking_serials == {"1": "gateway"}
        registry = er.async_get(hass)
        before = {
            e.unique_id: e.entity_id
            for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        }
        assert len(before) > 20
        assert all(
            state.state == "unavailable"
            for state in hass.states.async_all()
            if state.domain in {"button", "light", "number", "select", "switch"}
        )
        old = entry.runtime_data
        assert await hass.config_entries.async_reload(entry.entry_id)
        assert old.stopping
        assert entry.runtime_data.mode is RuntimeMode.MQTT_ONLY
        # Dashboard recovery commits the normal runtime through the same reload path.
        prepare.side_effect = None
        prepare.return_value = online
        online.dashboard.async_get_location_devices = AsyncMock(return_value=[])
        for station in online.sites[1].stations.values():
            station.station_coordinator.async_start_session_tracking = MagicMock()
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        online.dashboard.async_get_location_devices.assert_awaited_once_with(1)
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.mode is RuntimeMode.NORMAL
        after = {
            e.unique_id: e.entity_id
            for e in er.async_entries_for_config_entry(registry, entry.entry_id)
        }
        assert before == after
        assert any(
            state.state != "unavailable"
            for state in hass.states.async_all()
            if state.domain == "number"
        )
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_cached_multi_credential_connections_require_all_transports(hass, entry, snapshot):
    snapshot["sites"][0]["specs"][1]["username"] = "second-user"
    snapshot["sites"][0]["specs"][1]["password"] = "second-secret"  # noqa: S105 - synthetic credential
    cached = build_cached_runtime(hass, entry, dashboard(), snapshot)
    try:
        clients = cached.mqtt[1]
        assert len(clients) == 2
        clients[0]._on_conn(True)
        coord = cached.sites[1].site_coordinator
        assert not coord.mqtt_transport_connected
        clients[1]._on_conn(True)
        assert coord.mqtt_transport_connected
        clients[0]._on_conn(False)
        assert not coord.mqtt_transport_connected
    finally:
        await async_shutdown_runtime_resources(cached)


async def test_cached_diagnostics_redact_mqtt_credentials(hass, entry, snapshot):
    from custom_components.smappee_ev.diagnostics import async_get_config_entry_diagnostics

    cached = build_cached_runtime(hass, entry, dashboard(), snapshot)
    entry.runtime_data = cached
    try:
        data = await async_get_config_entry_diagnostics(hass, entry)
        assert data["runtime_mode"] == "mqtt_only"
        text = json.dumps(data)
        assert "mqtt-secret" not in text
        assert "mqtt-user" not in text
        assert TOPIC not in text
    finally:
        await async_shutdown_runtime_resources(cached)


async def test_live_mqtt_updates_preserve_scheduled_rest_poll(hass, online):
    """Frequent push updates must not postpone the poll that detects REST recovery."""
    coord = online.sites[1].stations["station-1"].station_coordinator
    with patch.object(coord, "_async_update_data", new=AsyncMock(return_value=coord.data)) as poll:
        remove_listener = coord.async_add_listener(MagicMock())
        try:
            scheduled_poll = coord._unsub_refresh
            assert scheduled_poll is not None
            for power in (200, 201, 202):
                coord.apply_mqtt_properties(TOPIC, {"activePowerData": [100, power, 300]})
                assert coord._unsub_refresh is scheduled_poll
            async_fire_time_changed(hass, datetime.now(UTC) + timedelta(seconds=31))
            await hass.async_block_till_done()
            poll.assert_awaited_once()
        finally:
            remove_listener()


async def test_running_coordinator_keeps_mqtt_during_outage_and_recovers(hass, online):
    """Real REST merge and entity availability across an outage without a reload."""
    bucket = online.sites[1].stations["station-1"]
    coord = bucket.station_coordinator
    connector = bucket.connectors["connector-1"]
    power = sensor.ConnectorPowerSensor(
        coord, connector.connector_client, 1, "station-1", "connector-1"
    )
    control = button.SmappeeStationActionButton(
        coordinator=coord,
        api_client=bucket.station_client,
        sid=1,
        station_uuid="station-1",
        action="restart_charging_station",
    )
    coord.apply_mqtt_connection_change(True)
    with patch.object(
        online.dashboard, "_request", new=AsyncMock(side_effect=SmappeeServerError("outage"))
    ) as request:
        await coord.async_refresh()
        assert not control.available
        coord.apply_mqtt_properties(TOPIC, {"activePowerData": [100, 200, 300]})
        assert power.available
        assert power.native_value == 200
        assert not coord.data.connectors["connector-1"].api_available
        request.side_effect = lambda _method, path, **_kwargs: (
            [{"id": "connector-1"}] if path.endswith("/smart/devices") else {}
        )
        coord._last_smartdevice_refresh -= 300
        await coord.async_refresh()
        assert control.available
        assert coord.data.connectors["connector-1"].api_available
        assert power.available
        assert power.native_value == 200


async def test_cancelled_discovery_cleans_up_already_prepared_site(hass, entry, online):
    """Cancel recovery while one site is ready and another still awaits Dashboard."""
    pending_started = asyncio.Event()

    async def prepare_site(_hass, topologies, *_args, **_kwargs):
        if topologies[0].site_location_id == 1:
            return online.sites[1], None
        pending_started.set()
        await asyncio.Event().wait()
        return None

    with (
        patch(
            "custom_components.smappee_ev.load_dashboard_topologies",
            return_value=[MagicMock(site_location_id=1), MagicMock(site_location_id=2)],
        ),
        patch("custom_components.smappee_ev.prepare_site_topologies", side_effect=prepare_site),
    ):
        task = asyncio.create_task(_async_prepare_runtime(hass, entry, dashboard()))
        await pending_started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.gather(task)
    for station in online.sites[1].stations.values():
        assert station.station_coordinator._shutting_down
        assert station.station_coordinator._shutdown_requested


@pytest.mark.parametrize("unreachable", ["station", "connector"])
async def test_first_cache_survives_rest_state_failure_and_next_outage(
    hass, entry, online, hass_storage, unreachable
):
    coord = online.sites[1].stations["station-1"].station_coordinator
    state = coord.data.station if unreachable == "station" else coord.data.connectors["connector-1"]
    state.api_available = False
    assert await async_load_snapshot(hass, entry) is None
    with (
        patch(
            "custom_components.smappee_ev._async_prepare_runtime",
            side_effect=[online, SmappeeServerError("outage")],
        ),
        patch("custom_components.smappee_ev._start_runtime_background_work"),
        patch("custom_components.smappee_ev.start_recovery"),
        patch.object(hass.config_entries, "async_forward_entry_setups", new=AsyncMock()),
        patch.object(hass.config_entries, "async_unload_platforms_or_raise", return_value=None),
    ):
        assert await async_setup_entry(hass, entry) is None
        assert await async_load_snapshot(hass, entry) is not None
        assert await async_unload_entry(hass, entry) is None
        assert await async_setup_entry(hass, entry) is None
        assert entry.runtime_data.mode is RuntimeMode.MQTT_ONLY
        mqtt = entry.runtime_data.mqtt[1]
        mqtt._on_conn(True)
        mqtt._on_properties(TOPIC, {"activePowerData": [100, 200, 300]})
        assert entry.runtime_data.sites[1].site_coordinator.data.site.grid_power_total == 100
        assert await async_unload_entry(hass, entry) is None


@pytest.mark.parametrize("bad_config", [None, {}, SmappeeProtocolError("invalid response")])
async def test_missing_measurement_configuration_cannot_replace_cache(
    hass, entry, online, hass_storage, bad_config
):
    from custom_components.smappee_ev.dashboard_discovery import dashboard_fetch_highlevel_configs

    await async_save_snapshot(hass, entry, online)
    before = await async_load_snapshot(hass, entry)
    site = online.sites[1]
    good = site.highlevel_configs[1]
    site.measurement_location_ids = [1, 2]
    with patch.object(
        online.dashboard,
        "async_get_highlevel_configuration",
        new=AsyncMock(side_effect=[good, bad_config]),
    ):
        site.highlevel_configs = await dashboard_fetch_highlevel_configs(online.dashboard, [1, 2])
    await async_save_snapshot(hass, entry, online)
    assert await async_load_snapshot(hass, entry) == before
    await bootstrap_store(hass, entry).async_remove()
    await async_save_snapshot(hass, entry, online)
    assert await async_load_snapshot(hass, entry) is None


@pytest.mark.parametrize("unreachable", ["station", "connector", "missing_connector"])
async def test_usable_cache_does_not_mean_rest_recovered(
    hass, entry, online, snapshot, unreachable
):
    coord = online.sites[1].stations["station-1"].station_coordinator
    if unreachable == "station":
        coord.data.station.api_available = False
    elif unreachable == "connector":
        coord.data.connectors["connector-1"].api_available = False
    else:
        coord.data.connectors.clear()
    snapshot_from_runtime(online, entry)
    cached = build_cached_runtime(hass, entry, dashboard(), snapshot)
    entry.runtime_data = cached
    prepare = AsyncMock(side_effect=[online, asyncio.CancelledError()])
    try:
        with (
            patch("custom_components.smappee_ev.mqtt_recovery.asyncio.sleep", new=AsyncMock()),
            patch.object(hass.config_entries, "async_reload", new=AsyncMock()) as reload,
        ):
            with pytest.raises(asyncio.CancelledError):
                await _async_recover(hass, entry, cached, prepare)
            assert prepare.await_count == 2
            reload.assert_not_called()
            assert online.stopping
            assert not cached.stopping
    finally:
        await async_shutdown_runtime_resources(cached)


@pytest.mark.parametrize("refresh", [False, True])
@pytest.mark.parametrize(
    "response",
    [
        _Response(200, payload=[]),
        _Response(200, payload={}),
        _Response(200, payload={"token": ""}),
        _Response(200, json_exc=ValueError("private response")),
    ],
)
async def test_invalid_authentication_response_stays_protocol_error(refresh, response):
    api = dashboard(_Session(posts=[response]))
    if not refresh:
        api.refresh_token = None
    with pytest.raises(SmappeeProtocolError) as err:
        await api.async_ensure_auth()
    assert "private response" not in str(err.value)
    assert len(api._session.post_calls) == 1


@pytest.mark.parametrize("refresh", [False, True])
async def test_unexpected_authentication_status_stays_protocol_error(refresh):
    """A refused refresh is retried with the password once; neither starts reauth."""
    api = dashboard(_Session(posts=[_Response(400)] * (2 if refresh else 1)))
    if not refresh:
        api.refresh_token = None
    with pytest.raises(SmappeeProtocolError, match="Dashboard login failed 400"):
        await api.async_ensure_auth()
    assert [url.rsplit("/", 1)[-1] for url, _ in api._session.post_calls] == (
        ["refresh", "login"] if refresh else ["login"]
    )


async def test_complete_discovery_can_include_location_without_mqtt_channels(online, entry):
    site = online.sites[1]
    site.measurement_location_ids.append(2)
    site.highlevel_configs[2] = {"measurements": []}
    saved = snapshot_from_runtime(online, entry)
    assert saved["sites"][0]["metadata"]["measurement_location_ids"] == [1, 2]
    assert {spec["service_location_id"] for spec in saved["sites"][0]["specs"]} == {1}


@pytest.mark.parametrize("scope", ["site", "station"])
@pytest.mark.parametrize("failure", [None, SmappeeServerError, ConfigEntryAuthFailed])
async def test_loaded_entry_probe_uses_real_coordinator_refresh(
    hass, entry, online, scope, failure
):
    """Recovery refreshes a loaded entry and preserves transient/auth failures."""
    from custom_components.smappee_ev.runtime_assembly import _async_initial_refresh

    entry._async_set_state(hass, ConfigEntryState.LOADED, None)
    site = online.sites[1]
    coord = (
        site.site_coordinator
        if scope == "site"
        else next(iter(site.stations.values())).station_coordinator
    )
    update = AsyncMock(return_value=coord.data)
    if failure is not None:
        update.side_effect = failure("probe failed")
    try:
        with (
            patch.object(coord, "_async_update_data", update),
            patch.object(entry, "async_start_reauth"),
        ):
            if failure is None:
                await _async_initial_refresh(coord)
                assert coord.last_update_success
            else:
                expected = (
                    ConfigEntryAuthFailed
                    if failure is ConfigEntryAuthFailed
                    else ConfigEntryNotReady
                )
                with pytest.raises(expected):
                    await _async_initial_refresh(coord)
            update.assert_awaited_once()
    finally:
        await coord.async_shutdown()
