"""Device-registry helpers for Smappee EV runtime data."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

from .const import CONFIGURATION_URL, DOMAIN, MANUFACTURER
from .coordinator import SmappeeSiteCoordinator
from .device_hierarchy import (
    ConnectorDevicePlan,
    blocked_connector_conversions,
    find_child_device,
    find_device,
)
from .helpers import (
    anonymize_uuid,
    build_connector_id,
    connector_device_identifier,
    connector_device_name,
    site_device_identifier,
    site_device_model,
    site_device_name,
    station_device_identifier,
    station_device_model,
    station_device_name,
)
from .models.runtime_data import RuntimeData, SmappeeConnectorRuntime, SmappeeEvConfigEntry

_LOGGER = logging.getLogger(__name__)


def _connector_device_key(connector_uuid: str, info: SmappeeConnectorRuntime) -> tuple[str, str]:
    """Return the registry key and display label for a connector device."""
    position = info.connector_position or getattr(info.connector_client, "connector_number", None)
    key = connector_uuid or (f"position:{position}" if position else "unknown")
    return str(key), str(position) if position is not None else str(key)


def _masked_identifier(identifier: tuple[str, str]) -> str:
    """Return a connector identifier for logs, with its serial and connector key masked.

    Users paste logs into issues: like the discovery log lines, keep the location
    ids and mask the charging station serial and the connector UUID.
    """
    kind, site_sid, control_sid, serial, key = (identifier[1].split(":", 4) + [""] * 5)[:5]
    return ":".join((kind, site_sid, control_sid, anonymize_uuid(serial), anonymize_uuid(key)))


def _remove_legacy_led_controller_devices(
    registry: dr.DeviceRegistry,
    entry: SmappeeEvConfigEntry,
) -> None:
    """Remove old standalone LED Controller devices for this config entry."""
    for device in dr.async_entries_for_config_entry(registry, entry.entry_id):
        if not any(
            domain == DOMAIN and identifier.startswith("led:")
            for domain, identifier in device.identifiers
        ):
            continue
        registry.async_remove_device(device.id)


def register_runtime_devices(
    hass: HomeAssistant, entry: SmappeeEvConfigEntry, *, initial: bool = True
) -> None:
    """Ensure the registry contains the real Smappee hierarchy.

    Sites and charging stations are regular devices; connectors are child devices
    of their charging station. Converting an existing connector device to a child
    cannot be undone, so all connectors are validated after the regular devices
    exist and before the first connector is registered.
    """
    if hass.config_entries.async_get_entry(entry.entry_id) is None:
        return
    registry = dr.async_get(hass)
    if initial:
        _remove_legacy_led_controller_devices(registry, entry)
    plans, reserved_identifiers = _register_sites_and_stations(registry, entry)
    blocked = blocked_connector_conversions(registry, entry.entry_id, plans, reserved_identifiers)
    for plan in plans:
        _register_connector_device(
            registry, entry, plan, blocked.get(plan.identifier), reserved_identifiers
        )


def _register_sites_and_stations(
    registry: dr.DeviceRegistry, entry: SmappeeEvConfigEntry
) -> tuple[list[ConnectorDevicePlan], set[tuple[str, str]]]:
    """Register site and station devices; return the connectors to register."""
    plans: list[ConnectorDevicePlan] = []
    reserved_identifiers: set[tuple[str, str]] = set()
    for site_sid, site in (entry.runtime_data.sites or {}).items():
        site_identifier = site_device_identifier(site_sid)
        reserved_identifiers.add(site_identifier)
        gateway_serial = site.gateway_serial
        site_device = registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={site_identifier},
            manufacturer=MANUFACTURER,
            configuration_url=CONFIGURATION_URL,
            name=site_device_name(site_sid, site.site_name),
            model=site_device_model(site.gateway_type),
            serial_number=str(gateway_serial) if gateway_serial else None,
        )

        if isinstance(site.site_coordinator, SmappeeSiteCoordinator):
            for meter in site.site_coordinator.submeters.values():
                identifier = meter.identifier(site_sid)
                reserved_identifiers.add(identifier)
                registry.async_get_or_create(
                    config_entry_id=entry.entry_id,
                    identifiers={identifier},
                    manufacturer=MANUFACTURER,
                    model="CT submeter",
                    name=meter.name,
                    via_device_id=site_device.id,
                )

        for station_uuid, bucket in site.stations.items():
            station_serial = bucket.charging_station_serial
            if not station_serial:
                continue
            control_sid = bucket.control_location_id
            station_identifier = station_device_identifier(site_sid, control_sid, station_serial)
            station_identifiers = {station_identifier}
            station_client = bucket.station_client
            legacy_serial = getattr(station_client, "serial_id", None) or station_serial
            station_identifiers.add((DOMAIN, f"{site_sid}:{legacy_serial}:{station_uuid}"))
            reserved_identifiers.update(station_identifiers)
            station_device = registry.async_get_or_create(
                config_entry_id=entry.entry_id,
                identifiers=station_identifiers,
                manufacturer=MANUFACTURER,
                configuration_url=CONFIGURATION_URL,
                name=station_device_name(station_serial, bucket.station_name),
                model=station_device_model(bucket.charging_station_model),
                serial_number=str(station_serial),
                via_device_id=site_device.id,
            )

            for connector_uuid, info in bucket.connectors.items():
                connector_key, label = _connector_device_key(connector_uuid, info)
                if connector_uuid:
                    # Entities label a connector by its number, else its UUID tail.
                    label = build_connector_id(info.connector_client, connector_uuid)
                plans.append(
                    ConnectorDevicePlan(
                        identifier=connector_device_identifier(
                            site_sid, control_sid, station_serial, connector_key
                        ),
                        name=connector_device_name(station_serial, label, bucket.station_name),
                        parent_device_id=station_device.id,
                    )
                )
    return plans, reserved_identifiers


def _register_connector_device(
    registry: dr.DeviceRegistry,
    entry: SmappeeEvConfigEntry,
    plan: ConnectorDevicePlan,
    blocked_reason: str | None,
    reserved_identifiers: set[tuple[str, str]],
) -> None:
    """Register a connector as a child device, or keep it as it is when refused."""
    if blocked_reason is None:
        try:
            registry.async_get_or_create_child(
                config_entry_id=entry.entry_id,
                identifiers={plan.identifier},
                name=plan.name,
                parent_device_id=plan.parent_device_id,
            )
        except dr.DeviceInfoError:
            # Home Assistant validates before it changes the registry. Its message
            # repeats the device info, serial numbers included, so it is not logged.
            blocked_reason = "Home Assistant refused the conversion"
        else:
            return

    regular = find_device(registry, entry.entry_id, {plan.identifier})
    if find_child_device(registry, entry.entry_id, {plan.identifier}) is not None or (
        # Registering the connector would rewrite a site or station device.
        regular is not None
        and (regular.id == plan.parent_device_id or regular.identifiers & reserved_identifiers)
    ):
        _LOGGER.warning(
            "Connector device %s is left unchanged: %s",
            _masked_identifier(plan.identifier),
            blocked_reason,
        )
        return
    _LOGGER.warning(
        "Connector device %s stays a regular device: %s",
        _masked_identifier(plan.identifier),
        blocked_reason,
    )
    registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={plan.identifier},
        manufacturer=MANUFACTURER,
        configuration_url=CONFIGURATION_URL,
        name=plan.name,
        model="Connector",
        via_device_id=plan.parent_device_id,
    )


def _current_station_device_identifiers(entry: SmappeeEvConfigEntry) -> set[str]:
    """Return Smappee EV device identifiers currently known for this entry."""
    try:
        rd = entry.runtime_data
    except AttributeError:
        return set()
    if not isinstance(rd, RuntimeData):
        return set()  # type: ignore[unreachable]

    identifiers: set[str] = set()
    for sid, site in (rd.sites or {}).items():
        for station_uuid, bucket in site.stations.items():
            serial: Any = bucket.charging_station_serial
            if not serial:
                station_client = bucket.station_client
                serial = getattr(station_client, "serial_id", None) or getattr(
                    station_client, "serial", None
                )
            if serial:
                control_sid = bucket.control_location_id or sid
                identifiers.add(f"station:{sid}:{control_sid}:{serial}")
                legacy_serial = getattr(bucket.station_client, "serial_id", None)
                if not isinstance(legacy_serial, str) or not legacy_serial.strip():
                    legacy_serial = serial
                identifiers.add(f"{sid}:{legacy_serial}:{station_uuid}")
    return identifiers


def current_device_identifiers(entry: SmappeeEvConfigEntry) -> set[str]:
    """Return every device identifier in use: sites, stations, connectors and status."""
    identifiers = _current_station_device_identifiers(entry)
    if not identifiers:
        return identifiers
    rd = entry.runtime_data
    if rd.status_coordinator is not None:
        identifiers.add(rd.status_coordinator.unique_id_prefix)
    for sid, site in rd.sites.items():
        identifiers.add(site_device_identifier(sid)[1])
        if site.output_coordinator is not None:
            identifiers.update(site.output_coordinator.device_identifiers)
        if isinstance(site.site_coordinator, SmappeeSiteCoordinator):
            identifiers.update(
                meter.identifier(sid)[1] for meter in site.site_coordinator.submeters.values()
            )
        for bucket in site.stations.values():
            serial = bucket.charging_station_serial
            if not serial:
                continue
            control_sid = bucket.control_location_id or sid
            for connector_uuid, info in bucket.connectors.items():
                connector_key, _label = _connector_device_key(connector_uuid, info)
                identifiers.add(
                    connector_device_identifier(sid, control_sid, serial, connector_key)[1]
                )
    return identifiers
