"""Connectors as native Home Assistant child devices.

A connector is a logical part of its charging station, so it is registered as a
child device of the station (supported since Home Assistant 2026.9). Service
locations, charging stations and the service-status device stay regular devices.

Home Assistant converts an existing connector device in place when it is first
registered as a child: the device id, its entities, the user's device name, area
and labels are kept. The conversion cannot be undone. An older Smappee EV release
registers connectors as regular devices, which Home Assistant refuses for a child
device, so its connector entities would not load.

Because of that, every planned conversion is validated before the first one is
made. A connector that fails validation keeps its current registration and is
retried at the next setup.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass

from homeassistant.helpers import device_registry as dr


@dataclass(frozen=True, slots=True)
class ConnectorDevicePlan:
    """A connector device to register as a child of its charging station."""

    identifier: tuple[str, str]
    name: str
    parent_device_id: str


def find_device(
    registry: dr.DeviceRegistry,
    config_entry_id: str,
    identifiers: Iterable[tuple[str, str]],
) -> dr.DeviceEntry | None:
    """Return the regular device of this entry registered with any of the identifiers."""
    for identifier in sorted(identifiers):
        if (
            device := registry.async_get_device_by_identifier(identifier, config_entry_id)
        ) is not None:
            return device
    return None


def find_child_device(
    registry: dr.DeviceRegistry,
    config_entry_id: str,
    identifiers: Iterable[tuple[str, str]],
) -> dr.ChildDeviceEntry | None:
    """Return the child device of this entry registered with any of the identifiers."""
    for identifier in sorted(identifiers):
        if (
            child := registry.async_get_child_device_by_identifier(identifier, config_entry_id)
        ) is not None:
            return child
    return None


def connector_parent_device_id(
    registry: dr.DeviceRegistry,
    config_entry_id: str,
    connector_identifiers: Iterable[tuple[str, str]],
    station_identifiers: Iterable[tuple[str, str]],
) -> str | None:
    """Return the parent device id of a connector, or None to keep a regular device.

    Entities ask this when they are added, after setup registered the devices:

    - An existing child keeps its parent; Home Assistant does not reparent.
    - A connector that is still a regular device was refused for conversion at
      setup, and must stay a regular device: Home Assistant would refuse an
      entity's child registration for the same reason.
    - Otherwise the connector becomes a child of its charging station, if that
      station is registered.
    """
    connector_identifiers = set(connector_identifiers)
    if (child := find_child_device(registry, config_entry_id, connector_identifiers)) is not None:
        return child.parent_device_id
    if find_device(registry, config_entry_id, connector_identifiers) is not None:
        return None
    station = find_device(registry, config_entry_id, station_identifiers)
    return station.id if station is not None else None


def connector_shares_station_device(
    registry: dr.DeviceRegistry,
    config_entry_id: str,
    connector_identifiers: Iterable[tuple[str, str]],
    station_identifiers: Iterable[tuple[str, str]],
) -> bool:
    """Return whether a connector is registered on the device of its station."""
    device = find_device(registry, config_entry_id, connector_identifiers)
    return device is not None and not device.identifiers.isdisjoint(station_identifiers)


def blocked_connector_conversions(
    registry: dr.DeviceRegistry,
    config_entry_id: str,
    plans: list[ConnectorDevicePlan],
    reserved_identifiers: set[tuple[str, str]],
) -> dict[tuple[str, str], str]:
    """Return the connectors that must not be registered as child devices, with why.

    Runs before any connector is registered, so a doubtful topology never starts
    an irreversible conversion. ``reserved_identifiers`` are the identifiers of
    the site and station devices.
    """
    blocked: dict[tuple[str, str], str] = {}
    counts = Counter(plan.identifier for plan in plans)
    for plan in plans:
        identifier = plan.identifier
        if counts[identifier] > 1:
            blocked[identifier] = "several connectors share its identifier"
        elif identifier in reserved_identifiers:
            blocked[identifier] = "a site or charging station uses its identifier"
        elif (child := find_child_device(registry, config_entry_id, {identifier})) is not None:
            if child.parent_device_id != plan.parent_device_id:
                blocked[identifier] = (
                    "it is a child of another device and Home Assistant does not reparent"
                )
        elif (device := find_device(registry, config_entry_id, {identifier})) is not None:
            if device.id == plan.parent_device_id:
                blocked[identifier] = "it shares a device with its charging station"
            elif dr.async_entries_for_parent_device(registry, device.id):
                blocked[identifier] = "its device has child devices"
    return blocked
