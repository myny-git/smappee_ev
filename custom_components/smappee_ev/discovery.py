"""Add newly discovered hardware without unloading an account or its entities."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
import logging

from aiohttp import ClientError
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.event import async_track_time_interval

from .api.dashboard_client import SmappeeDashboardClient
from .api.discovery import MqttChannelSpec, SmappeeLocationTopology
from .api.errors import SmappeeError
from .const import CONF_STATION_SERIAL, DISCOVERY_INTERVAL, UPDATE_INTERVAL_DEFAULT
from .coordinators.submeters import build_submeters
from .dashboard_discovery import load_dashboard_topologies
from .models.runtime_data import RuntimeData, SmappeeEvConfigEntry, SmappeeSiteRuntime
from .mqtt_bootstrap import async_save_snapshot
from .mqtt_setup import iter_mqtt_clients, mqtt_routing_diagnostics, setup_mqtt, start_mqtt_clients
from .mqtt_specs import mqtt_specs_from_highlevel_configs, split_highlevel_configs_by_scope
from .runtime_assembly import _create_coordinators, discover_site, prepare_site_topologies
from .runtime_devices import register_runtime_devices
from .runtime_lifecycle import async_shutdown_coordinator

_LOGGER = logging.getLogger(__name__)


def start_discovery(
    hass: HomeAssistant, entry: SmappeeEvConfigEntry, dashboard: SmappeeDashboardClient
) -> None:
    """Schedule one scan per online account, respecting disabled polling."""
    runtime = entry.runtime_data
    if not runtime.site_listeners or entry.pref_disable_polling:
        return

    @callback
    def scan(_now: datetime) -> None:
        if runtime.stopping or (runtime.discovery_task and not runtime.discovery_task.done()):
            return
        task = hass.async_create_background_task(
            async_discover(hass, entry, dashboard), "Smappee hardware discovery", eager_start=False
        )
        runtime.discovery_task = task
        runtime.background_tasks.add(task)
        task.add_done_callback(runtime.background_tasks.discard)

    runtime.cleanup_callbacks.append(async_track_time_interval(hass, scan, DISCOVERY_INTERVAL))


async def async_discover(
    hass: HomeAssistant, entry: SmappeeEvConfigEntry, dashboard: SmappeeDashboardClient
) -> None:
    """Do not infer removals from the Dashboard's sometimes incomplete inventory."""
    runtime = entry.runtime_data
    try:
        by_site: dict[int, list[SmappeeLocationTopology]] = {}
        for topology in await load_dashboard_topologies(
            dashboard, entry.data.get(CONF_STATION_SERIAL)
        ):
            by_site.setdefault(topology.site_location_id, []).append(topology)
        changed = False
        for sid, locations in by_site.items():
            if runtime.stopping:
                return
            site = runtime.sites.get(sid)
            if site is None:
                site, _ = await prepare_site_topologies(
                    hass,
                    locations,
                    UPDATE_INTERVAL_DEFAULT,
                    f"ha-{entry.entry_id[-6:]}",
                    config_entry=entry,
                    dashboard_client=dashboard,
                    background_tasks=runtime.background_tasks,
                    start_runtime=False,
                )
                if site is None:
                    continue
                runtime.discovery_pending.add(sid)
            elif not await _expand_site(hass, entry, dashboard, site, locations):
                continue

            await _publish_site(hass, entry, runtime, site)
            runtime.discovery_pending.discard(sid)
            changed = True
        if changed and not runtime.stopping:
            await async_save_snapshot(hass, entry, runtime)
    except ConfigEntryAuthFailed:
        entry.async_start_reauth_if_available(hass)
    except (
        SmappeeError,
        ConfigEntryNotReady,
        ClientError,
        TimeoutError,
        ValueError,
        TypeError,
        RuntimeError,
    ) as err:
        _LOGGER.warning("Hardware discovery deferred (%s)", type(err).__name__)


def _extends_site(
    site: SmappeeSiteRuntime,
    candidate: SmappeeSiteRuntime,
    old_specs: list[MqttChannelSpec],
    specs: list[MqttChannelSpec],
) -> bool:
    """Accept only a consistent extension of the loaded topology and MQTT channels."""
    if (
        site.site_uuid != candidate.site_uuid
        or not set(site.control_location_ids).issubset(candidate.control_location_ids)
        or not set(site.measurement_location_ids).issubset(candidate.measurement_location_ids)
        or not site.stations.keys() <= candidate.stations.keys()
    ):
        return False
    if not all(
        old.charging_station_serial == candidate.stations[key].charging_station_serial
        and old.control_location_id == candidate.stations[key].control_location_id
        and old.connectors.keys() <= candidate.stations[key].connectors.keys()
        for key, old in site.stations.items()
    ):
        return False
    # A renamed meter is still the same hardware; its name is only read at setup.
    channels = [replace(spec, meter_name=None) for spec in specs]
    return all(replace(spec, meter_name=None) in channels for spec in old_specs)


def _has_additions(
    site: SmappeeSiteRuntime,
    candidate: SmappeeSiteRuntime,
    old_specs: list[MqttChannelSpec],
    specs: list[MqttChannelSpec],
) -> bool:
    """Return whether the scan found hardware that is not loaded yet."""
    return (
        len(candidate.stations) > len(site.stations)
        or any(
            old.connectors.keys() != candidate.stations[key].connectors.keys()
            or candidate.stations[key].led_devices.keys() - old.led_devices.keys()
            for key, old in site.stations.items()
        )
        or bool(build_submeters(specs).keys() - build_submeters(old_specs).keys())
    )


async def _expand_site(
    hass: HomeAssistant,
    entry: SmappeeEvConfigEntry,
    dashboard: SmappeeDashboardClient,
    site: SmappeeSiteRuntime,
    locations: list[SmappeeLocationTopology],
) -> bool:
    """Prepare new stations before changing an existing site's live routing."""
    runtime = entry.runtime_data
    candidate, serial = await discover_site(locations, dashboard)
    if candidate is None:
        return False
    specs = mqtt_specs_from_highlevel_configs(candidate.highlevel_configs, log=False)
    old_specs = mqtt_specs_from_highlevel_configs(site.highlevel_configs, log=False)
    sid = site.site_location_id
    if not _extends_site(site, candidate, old_specs, specs):
        _LOGGER.info(
            "Loaded hardware is missing or changed in the Dashboard inventory; "
            "nothing is added at this site until it matches again or the integration is reloaded"
        )
        return False
    if sid not in runtime.discovery_pending and not _has_additions(
        site, candidate, old_specs, specs
    ):
        return False

    station_configs = split_highlevel_configs_by_scope(candidate.highlevel_configs)[1]
    added = {k: v for k, v in candidate.stations.items() if k not in site.stations}
    await _create_coordinators(
        hass,
        added,
        UPDATE_INTERVAL_DEFAULT,
        config_entry=entry,
        dashboard_client=dashboard,
        highlevel_configs=station_configs,
        start_tracking=False,
    )
    if runtime.stopping:
        for bucket in added.values():
            await async_shutdown_coordinator(bucket.station_coordinator, "Station")
        return False

    # No await during the handover. Existing entities retain their coordinators,
    # command locks and restored values. Only the affected site's MQTT routes change.
    # The site counts as known from here on, so a failure must be repeated explicitly.
    runtime.discovery_pending.add(sid)
    for key, bucket in site.stations.items():
        incoming = candidate.stations[key]
        bucket.led_devices.update(incoming.led_devices)
        coord = bucket.station_coordinator
        if coord is None:
            continue
        new = {
            uuid: connector
            for uuid, connector in incoming.connectors.items()
            if uuid not in bucket.connectors
        }
        bucket.connectors.update(new)
        cfg = station_configs.get(bucket.control_location_id)
        coord.extend_inventory(
            {uuid: connector.connector_client for uuid, connector in new.items()},
            {bucket.control_location_id: cfg} if cfg else {},
        )
    site.stations.update(added)
    site.highlevel_configs = candidate.highlevel_configs
    site.tracking_serials = candidate.tracking_serials
    site.control_location_ids = candidate.control_location_ids
    site.measurement_location_ids = candidate.measurement_location_ids
    if site.site_coordinator is not None:
        site.site_coordinator.add_submeters(specs)
    site.mqtt_clients = setup_mqtt(
        hass,
        site.site_uuid or locations[0].control_location_uuid,
        serial,
        site.site_location_id,
        site.stations,
        f"ha-{entry.entry_id[-6:]}",
        UPDATE_INTERVAL_DEFAULT,
        mqtt_specs=specs,
        tracking_serials=site.tracking_serials,
        site_coordinator=site.site_coordinator,
        background_tasks=runtime.background_tasks,
        start_clients=False,
    )
    for bucket in site.stations.values():
        bucket.mqtt = site.mqtt_clients
        bucket.site_coordinator = site.site_coordinator
        own = station_configs.get(bucket.control_location_id)
        bucket.highlevel_configs = {bucket.control_location_id: own} if own else {}
    return True


async def _publish_site(
    hass: HomeAssistant, entry: SmappeeEvConfigEntry, runtime: RuntimeData, site: SmappeeSiteRuntime
) -> None:
    """Register devices before adding entities and restore output subscriptions."""
    sid = site.site_location_id
    previous = iter_mqtt_clients(runtime.mqtt.pop(sid, None))
    for client in previous:
        client.retire()
    runtime.sites[sid] = site
    if site.mqtt_clients:
        runtime.mqtt[sid] = site.mqtt_clients
    runtime.mqtt_diagnostics[sid] = mqtt_routing_diagnostics(site.mqtt_clients)
    for client in previous:
        try:
            await client.stop()
        except Exception as err:
            # The replacement must start regardless, or the site gets no live data.
            _LOGGER.warning("Stopping a replaced MQTT client failed (%s)", type(err).__name__)
    if runtime.stopping:
        return
    start_mqtt_clients(hass, site.mqtt_clients)
    register_runtime_devices(hass, entry, initial=False)
    for listener in runtime.site_listeners:
        listener(sid, site)
    for bucket in site.stations.values():
        if bucket.station_coordinator is not None:
            bucket.station_coordinator.async_start_session_tracking()
    if site.output_coordinator is not None:
        for subscription in site.output_coordinator.messages.values():
            subscription.registered = False
        await site.output_coordinator.async_refresh()
    elif runtime.setup_outputs:
        await runtime.setup_outputs(sid, site)
