"""Set up and manage runtime data for the Smappee EV integration."""

import asyncio
import logging

from aiohttp import ClientSession
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .api.dashboard_client import SmappeeDashboardClient
from .api.discovery import SmappeeLocationTopology
from .api.errors import SmappeeMaintenanceError, SmappeeTransientError
from .const import (
    CONF_DASHBOARD_REFRESH_TOKEN,
    CONF_NEEDS_DASHBOARD_REAUTH,
    CONF_PASSWORD,
    CONF_STATION_SERIAL,
    CONF_USERNAME,
    DOMAIN,
    UPDATE_INTERVAL_DEFAULT,
)
from .coordinators.status import SmappeeStatusCoordinator
from .dashboard_discovery import (
    MAINTENANCE_STATES,
    create_dashboard_client,
    dashboard_client_configured,
    load_dashboard_topologies,
)
from .discovery import start_discovery
from .models.mqtt_diagnostics import MqttRoutingDiagnostics
from .models.runtime_data import (
    MqttRuntimeValue,
    RuntimeData,
    RuntimeMode,
    SmappeeEvConfigEntry,
    SmappeeSiteRuntime,
)
from .mqtt_bootstrap import (
    async_load_snapshot,
    async_save_snapshot,
    bootstrap_store,
    build_cached_runtime,
)
from .mqtt_recovery import start_recovery
from .mqtt_setup import mqtt_routing_diagnostics, start_mqtt_clients
from .registry import async_migrate_status_registry
from .runtime_assembly import log_stored_runtime_shape, prepare_site_topologies
from .runtime_devices import current_device_identifiers, register_runtime_devices
from .runtime_lifecycle import (
    async_shutdown_runtime_resources,
    ensure_runtime_shutdown,
    register_runtime_stop_cleanup,
)
from .services import async_setup_services

_LOGGER = logging.getLogger(__name__)
_SERVICE_REGISTRATION_SENTINEL = "start_charging"
_CONFIG_ENTRY_VERSION = 7
PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.LIGHT,
    Platform.LOCK,
    Platform.NUMBER,
    Platform.SELECT,
    Platform.SENSOR,
    Platform.SWITCH,
]

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_migrate_entry(hass: HomeAssistant, entry: SmappeeEvConfigEntry) -> None:
    """Migrate older config entry versions to the current format.

    Version history:
      - v5 removes user control of update interval and drops old OAuth/v3 fields.
      - v6 marks entries without Dashboard credentials for reauthentication.
      - v7 makes existing cable locks opt-in, matching newly created entities.
    """
    version = entry.version
    if version > _CONFIG_ENTRY_VERSION:
        # Created by a newer release; its data layout is unknown to this one.
        # Home Assistant normally refuses such an entry before calling this.
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="config_entry_version_too_new",
            translation_placeholders={
                "version": str(version),
                "supported_version": str(_CONFIG_ENTRY_VERSION),
            },
        )
    data = dict(entry.data)
    options = dict(entry.options)

    updated = False

    # v5 cleanup: remove legacy update interval key if present.
    if version < 5:
        if "update_interval" in data:
            data.pop("update_interval")
            updated = True
        if "update_interval" in options:
            options.pop("update_interval")
            updated = True
        version = 5

    # Remove old v3/OAuth credentials.
    for old_key in (
        "client_id",
        "client_secret",
        "access_token",
        "refresh_token",
        "token_expires_at",
    ):
        if old_key in data:
            data.pop(old_key)
            updated = True

    # v6: Dashboard v10/v11 requires Dashboard credentials.
    if version < 6:
        has_dashboard_credentials = bool(
            data.get(CONF_DASHBOARD_REFRESH_TOKEN)
            or (data.get(CONF_USERNAME) and data.get(CONF_PASSWORD))
        )

        if not has_dashboard_credentials:
            data[CONF_NEEDS_DASHBOARD_REAUTH] = True
            updated = True

        version = 6

    if version < 7:
        registry = er.async_get(hass)
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
            if (
                entity.domain == "lock"
                and entity.platform == DOMAIN
                and entity.unique_id.endswith(":lock:cable_lock")
                and entity.disabled_by is None
            ):
                registry.async_update_entity(
                    entity.entity_id, disabled_by=er.RegistryEntryDisabler.INTEGRATION
                )
        version = 7

    if updated or version != entry.version:
        hass.config_entries.async_update_entry(
            entry,
            data=data,
            options=options,
            version=version,
        )
        _LOGGER.info(
            "Config entry %s migrated to version %s",
            entry.entry_id,
            version,
        )
    else:
        _LOGGER.debug(
            "Config entry %s already at latest version %s",
            entry.entry_id,
            version,
        )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the Smappee EV component."""
    # Register services once domain-wide (multi-entry safe)
    if not hass.services.has_service(DOMAIN, _SERVICE_REGISTRATION_SENTINEL):
        async_setup_services(hass)
    return True


def _start_runtime_background_work(
    hass: HomeAssistant,
    sites: dict[int, SmappeeSiteRuntime],
    mqtt_clients: dict[int, MqttRuntimeValue],
) -> None:
    """Start periodic work after the complete topology has committed."""
    for site in sites.values():
        for bucket in site.stations.values():
            coordinator = bucket.station_coordinator
            if coordinator is not None and not coordinator.monitoring_only:
                coordinator.async_start_session_tracking()
    for mqtt in mqtt_clients.values():
        start_mqtt_clients(hass, mqtt)


async def async_setup_entry(hass: HomeAssistant, entry: SmappeeEvConfigEntry) -> None:
    """Expose maintenance as a translated setup retry, never reauthentication."""
    try:
        await _async_setup_entry(hass, entry)
    except SmappeeMaintenanceError as err:
        raise ConfigEntryNotReady(
            translation_domain=DOMAIN, translation_key="dashboard_maintenance"
        ) from err


async def _async_setup_entry(hass: HomeAssistant, entry: SmappeeEvConfigEntry) -> None:
    """Set up a Smappee EV account entry that discovers all service locations with a charger."""
    _LOGGER.debug("Setting up Smappee EV account entry %s", entry.entry_id)

    # Use HA's aiohttp session
    session: ClientSession = async_get_clientsession(hass)

    dashboard_client = create_dashboard_client(hass, entry, session)

    if entry.data.get(CONF_NEEDS_DASHBOARD_REAUTH) or not dashboard_client_configured(
        dashboard_client
    ):
        raise ConfigEntryAuthFailed(
            translation_domain=DOMAIN, translation_key="dashboard_credentials_required"
        )

    try:
        runtime = await _async_prepare_runtime(hass, entry, dashboard_client)
    except (SmappeeMaintenanceError, SmappeeTransientError) as err:
        snapshot = await async_load_snapshot(hass, entry)
        if snapshot is None:
            if isinstance(err, SmappeeMaintenanceError):
                raise
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN, translation_key="dashboard_unavailable_no_snapshot"
            ) from err
        runtime = build_cached_runtime(hass, entry, dashboard_client, snapshot)
        _LOGGER.warning("Dashboard unavailable; using saved MQTT configuration for monitoring only")

    status_coordinator = SmappeeStatusCoordinator(hass, runtime.sites, config_entry=entry)
    runtime.status_coordinator = status_coordinator

    entry.runtime_data = runtime
    register_runtime_stop_cleanup(hass, entry, runtime)
    log_stored_runtime_shape(runtime)
    forward_started = False
    try:
        register_runtime_devices(hass, entry)
        async_migrate_status_registry(hass, entry)
        # Forwarding can fail after some platforms were set up.
        forward_started = True
        await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
        _start_runtime_background_work(hass, runtime.sites, runtime.mqtt)
        status_task = hass.async_create_background_task(
            status_coordinator.async_refresh(), f"{entry.entry_id} Smappee service status"
        )
        runtime.background_tasks.add(status_task)
        status_task.add_done_callback(runtime.background_tasks.discard)
        if runtime.mode is RuntimeMode.NORMAL:
            await async_save_snapshot(hass, entry, runtime)
            start_discovery(hass, entry, dashboard_client)
        else:
            start_recovery(hass, entry, runtime, _async_prepare_runtime)
    except BaseException:
        # Home Assistant does not unload forwarded platforms of a failed setup;
        # their entities would keep referring to the stopped runtime. Unloading a
        # platform that was never set up is harmless.
        if forward_started:
            try:
                await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
            except Exception:
                # The setup failure is the error to report, not its rollback.
                _LOGGER.exception("Unloading platforms after a failed setup failed")
        try:
            await async_shutdown_runtime_resources(runtime)
        except Exception:
            _LOGGER.exception("Stopping the runtime after a failed setup failed")
        raise


async def _async_prepare_runtime(
    hass: HomeAssistant, entry: SmappeeEvConfigEntry, dashboard_client: SmappeeDashboardClient
) -> RuntimeData:
    """Prepare fresh discovery without starting MQTT, tracking or platforms."""
    update_interval = UPDATE_INTERVAL_DEFAULT

    # 1) Discover site-first topologies
    topologies = await load_dashboard_topologies(
        dashboard_client, entry.data.get(CONF_STATION_SERIAL)
    )

    sites: dict[int, SmappeeSiteRuntime] = {}
    mqtt_clients: dict[int, MqttRuntimeValue] = {}
    mqtt_diagnostics: dict[int, list[MqttRoutingDiagnostics]] = {}
    background_tasks: set[asyncio.Task] = set()

    # 2) Merge discovery records by physical site before creating runtime objects.
    topologies_by_site: dict[int, list[SmappeeLocationTopology]] = {}
    for topology in topologies:
        topologies_by_site.setdefault(topology.site_location_id, []).append(topology)

    # Prepare different physical sites in parallel. Controls belonging to one
    # site are prepared together so coordinators and MQTT capture the final map.
    client_id_prefix = f"ha-{entry.entry_id[-6:]}"
    # Recovery probes own their cleanup and reauth. Linking their temporary
    # coordinators to a loaded entry would retain unload callbacks on every retry.
    coordinator_entry = None if entry.state is ConfigEntryState.LOADED else entry
    prep_tasks = [
        asyncio.create_task(
            prepare_site_topologies(
                hass,
                site_topologies,
                update_interval,
                client_id_prefix,
                config_entry=coordinator_entry,
                dashboard_client=dashboard_client,
                background_tasks=background_tasks,
                start_runtime=False,
            )
        )
        for site_topologies in topologies_by_site.values()
    ]
    try:
        results = await asyncio.gather(*prep_tasks, return_exceptions=True)
        errors: list[BaseException] = []
        for (sid, _site_topologies), res in zip(topologies_by_site.items(), results, strict=True):
            if isinstance(res, BaseException):
                errors.append(res)
                continue
            site, mqtt = res
            mqtt_diagnostics.setdefault(sid, []).extend(mqtt_routing_diagnostics(mqtt))
            if mqtt:
                mqtt_clients[sid] = mqtt
            if site is None:
                errors.append(
                    ConfigEntryNotReady(
                        translation_domain=DOMAIN, translation_key="incomplete_site_discovery"
                    )
                )
                continue
            sites[sid] = site

        if errors:
            hard_error = min(errors, key=_bootstrap_error_priority)
            if isinstance(
                hard_error,
                asyncio.CancelledError
                | ConfigEntryAuthFailed
                | SmappeeMaintenanceError
                | SmappeeTransientError,
            ):
                raise hard_error
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN,
                translation_key="topology_preparation_failed",
                translation_placeholders={"error": str(hard_error)},
            ) from hard_error

        if not sites:
            _LOGGER.debug("Discovered service locations but no stations mapped yet (retry later)")
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN, translation_key="no_charging_stations"
            )

    except BaseException:
        # A sibling may already have prepared resources when setup/recovery is
        # cancelled. Gather those results as well before tearing everything down.
        for task in prep_tasks:
            if not task.done():
                task.cancel()
        rollback_results = await asyncio.gather(*prep_tasks, return_exceptions=True)
        for sid, result in zip(topologies_by_site, rollback_results, strict=True):
            if isinstance(result, tuple) and len(result) == 2:
                prepared_site, prepared_mqtt = result
                if prepared_site is not None:
                    sites[sid] = prepared_site
                if prepared_mqtt:
                    mqtt_clients[sid] = prepared_mqtt
        await async_shutdown_runtime_resources(
            RuntimeData(
                api=dashboard_client,
                sites=sites,
                mqtt=mqtt_clients,
                dashboard=dashboard_client,
                background_tasks=background_tasks,
                mqtt_diagnostics=mqtt_diagnostics,
            )
        )
        raise

    # Store runtime data only on the entry (preferred pattern); avoid duplicating in hass.data
    return RuntimeData(
        api=dashboard_client,
        sites=sites,
        mqtt=mqtt_clients,
        dashboard=dashboard_client,
        background_tasks=background_tasks,
        mqtt_diagnostics=mqtt_diagnostics,
    )


def _bootstrap_error_priority(error: BaseException) -> int:
    """Never let an outage mask cancellation, authentication or malformed discovery."""
    if isinstance(error, asyncio.CancelledError):
        return 0
    if isinstance(error, ConfigEntryAuthFailed):
        return 1
    if isinstance(error, SmappeeMaintenanceError):
        return 3
    if isinstance(error, SmappeeTransientError):
        return 4
    return 2


async def async_remove_entry(hass: HomeAssistant, entry: SmappeeEvConfigEntry) -> None:
    """Remove persisted MQTT credentials when the integration entry is deleted."""
    hass.data.get(MAINTENANCE_STATES, {}).pop(entry.entry_id, None)
    await bootstrap_store(hass, entry).async_remove()


async def async_unload_entry(hass: HomeAssistant, entry: SmappeeEvConfigEntry) -> None:
    """Unload a config entry."""
    _LOGGER.debug("Unloading config entry: %s", entry.entry_id)
    try:
        await hass.config_entries.async_unload_platforms_or_raise(entry, PLATFORMS)
    except ConfigEntryError as err:
        # The runtime keeps running for the platforms that are still loaded.
        raise ConfigEntryError(translation_domain=DOMAIN, translation_key="unload_failed") from err

    try:
        rd = entry.runtime_data
    except AttributeError:
        _LOGGER.debug(
            "Unload requested for %s but no runtime_data present (may have failed early)",
            entry.entry_id,
        )
    else:
        if isinstance(rd, RuntimeData):
            # The task is shared with the stop listener: cancelling this unload
            # must not cancel the shutdown itself.
            await asyncio.shield(ensure_runtime_shutdown(hass, rd))
        else:
            _LOGGER.debug(  # type: ignore[unreachable]
                "Unload requested for %s but runtime_data is invalid (may have failed early)",
                entry.entry_id,
            )


async def async_remove_config_entry_device(
    hass: HomeAssistant,
    entry: SmappeeEvConfigEntry,
    device_entry: dr.AnyDeviceEntry,
) -> bool:
    """Allow users to remove only devices that are no longer part of the topology.

    Connectors are child devices; removing a stale charging station also removes
    its connectors.

    Devices are never removed automatically: the unofficial Dashboard API can
    return an incomplete topology, which does not prove that a device is gone.
    """
    domain_identifiers = {
        identifier for domain, identifier in device_entry.identifiers if domain == DOMAIN
    }
    if not domain_identifiers:
        return True

    current_identifiers = current_device_identifiers(entry)
    if not current_identifiers:
        return False

    return domain_identifiers.isdisjoint(current_identifiers)
