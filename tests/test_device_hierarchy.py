"""Connectors are native child devices of their charging station."""

from __future__ import annotations

from datetime import timedelta
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from homeassistant.const import ATTR_DEVICE_ID
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    label_registry as lr,
)
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.helpers.target import TargetSelection, async_extract_referenced_entity_ids
import pytest

from custom_components.smappee_ev import async_remove_config_entry_device
from custom_components.smappee_ev.const import DOMAIN
from custom_components.smappee_ev.coordinator import SmappeeCoordinator
from custom_components.smappee_ev.device_hierarchy import (
    ConnectorDevicePlan,
    blocked_connector_conversions,
    connector_parent_device_id,
)
from custom_components.smappee_ev.entity import SmappeeBaseEntity
from custom_components.smappee_ev.helpers import connector_device_identity, make_device_info
from custom_components.smappee_ev.models.runtime_data import RuntimeData
from custom_components.smappee_ev.registry import async_remove_config_entry_registry_entries
from custom_components.smappee_ev.runtime_devices import register_runtime_devices
from tests.factories import make_connector_runtime, make_site_runtime, make_station_runtime
from tests.ha_common import MockConfigEntry, device_info_fields

SITE = (DOMAIN, "site:100")


def _station_id(serial: str) -> tuple[str, str]:
    return (DOMAIN, f"station:100:200:{serial}")


def _connector_id(serial: str, key: str) -> tuple[str, str]:
    return (DOMAIN, f"connector:100:200:{serial}:{key}")


def _set_runtime(entry: MockConfigEntry, stations: dict[str, list[str]]) -> None:
    """Give the entry one site with charging stations (by serial) and connector UUIDs."""
    entry.runtime_data = RuntimeData(
        api=MagicMock(),
        mqtt={},
        sites={
            100: make_site_runtime(
                site_location_id=100,
                site_name="Home",
                stations={
                    f"uuid-{serial}": make_station_runtime(
                        site_location_id=100,
                        control_location_id=200,
                        station_uuid=f"uuid-{serial}",
                        serial=serial,
                        station_client=MagicMock(serial_id=serial),
                        station_name=f"Charger {serial}",
                        connectors={
                            key: make_connector_runtime(
                                connector_key=key,
                                connector_uuid=key,
                                connector_position=position,
                                connector_client=SimpleNamespace(connector_number=position),
                            )
                            for position, key in enumerate(keys, start=1)
                        },
                    )
                    for serial, keys in stations.items()
                },
            )
        },
    )


def _register_previous_release_devices(
    registry: dr.DeviceRegistry, entry: MockConfigEntry
) -> tuple[dr.DeviceEntry, dr.DeviceEntry, dr.DeviceEntry]:
    """Register the site, station and connector as the previous release left them."""
    site = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={SITE}, name="Home"
    )
    station = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={_station_id("S1")},
        name="Charger S1",
        via_device_id=site.id,
    )
    connector = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={_connector_id("S1", "conn-a")},
        name="Charger S1 | Connector 1",
        manufacturer="Smappee",
        model="Connector",
        via_device_id=station.id,
    )
    # The previous release registered them in an earlier setup session. Home
    # Assistant refuses to convert a device registered in the current session.
    registry.async_config_entry_unloaded(entry.entry_id)
    return site, station, connector


def _snapshot(registry: dr.DeviceRegistry, entry: MockConfigEntry) -> tuple[object, ...]:
    return (
        {device.id for device in dr.async_entries_for_config_entry(registry, entry.entry_id)},
        {
            child.id: (child.parent_device_id, child.name)
            for child in dr.async_child_entries_for_config_entry(registry, entry.entry_id)
        },
    )


def _connector_entity(serial: str = "S1", key: str = "conn-a") -> SmappeeBaseEntity:
    coordinator = MagicMock(spec=SmappeeCoordinator)
    coordinator.last_update_success = True
    coordinator.station_client = SimpleNamespace(
        service_location_id=200, charging_station_serial=serial, serial_id=serial
    )
    coordinator.site_name = "Home"
    coordinator.gateway_serial = None
    coordinator.gateway_type = None
    coordinator.station_name = f"Charger {serial}"
    coordinator.station_model = "EV Wall"
    coordinator.data = MagicMock()
    return SmappeeBaseEntity(
        coordinator,
        100,
        f"uuid-{serial}",
        "sensor:power",
        connector_uuid=key,
        connector_label="1",
        device_scope="connector",
    )


async def _add_entity(hass, entry: MockConfigEntry, entity: SmappeeBaseEntity) -> er.RegistryEntry:
    platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain="sensor",
        platform_name=DOMAIN,
        platform=None,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    platform.config_entry = entry
    await platform.async_add_entities([entity])
    registry_entry = er.async_get(hass).async_get(entity.entity_id)
    assert registry_entry is not None
    return registry_entry


@pytest.fixture
def entry(hass) -> MockConfigEntry:
    config_entry = MockConfigEntry(domain=DOMAIN)
    config_entry.add_to_hass(hass)
    return config_entry


async def test_fresh_install_registers_connectors_as_children(hass, entry):
    """Sites and stations stay regular devices; connectors are station children."""
    _set_runtime(entry, {"S1": ["conn-a", "conn-b"]})
    register_runtime_devices(hass, entry)

    registry = dr.async_get(hass)
    site = registry.async_get_device_by_identifier(SITE, entry.entry_id)
    station = registry.async_get_device_by_identifier(_station_id("S1"), entry.entry_id)
    assert site is not None
    assert station is not None
    assert station.via_device_id == site.id
    children = dr.async_entries_for_parent_device(registry, station.id)
    # The station name stays in the connector name: friendly names, which do not
    # include the parent, must not become ambiguous between charging stations.
    assert {child.name for child in children} == {
        "Charger S1 | Connector 1",
        "Charger S1 | Connector 2",
    }
    assert {identifier for child in children for identifier in child.identifiers} == {
        _connector_id("S1", "conn-a"),
        _connector_id("S1", "conn-b"),
    }
    assert {
        device.id for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
    } == {site.id, station.id}


async def test_upgrade_converts_connector_devices_in_place(hass, entry):
    """Device id, entities, user name, area and labels survive the conversion."""
    registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    area = ar.async_get(hass).async_create("Driveway")
    label = lr.async_get(hass).async_create("EV")
    _set_runtime(entry, {"S1": ["conn-a"]})
    _site, station, connector = _register_previous_release_devices(registry, entry)
    registry.async_update_device(
        connector.id, name_by_user="Front connector", area_id=area.id, labels={label.label_id}
    )
    unique_id = "100:S1:uuid-S1:conn-a:sensor:power"
    entity = entity_registry.async_get_or_create(
        "sensor", DOMAIN, unique_id, config_entry=entry, device_id=connector.id
    )

    register_runtime_devices(hass, entry)

    child = registry.async_get(connector.id)
    assert isinstance(child, dr.ChildDeviceEntry)
    assert child.parent_device_id == station.id
    assert child.name == "Charger S1 | Connector 1"
    assert child.name_by_user == "Front connector"
    assert child.area_id == area.id
    assert child.labels == {label.label_id}
    assert (
        registry.async_get_device_by_identifier(_connector_id("S1", "conn-a"), entry.entry_id)
        is None
    )
    converted = entity_registry.async_get(entity.entity_id)
    assert converted is not None
    assert converted.device_id == connector.id
    assert converted.unique_id == unique_id


async def test_upgrade_area_of_a_child_without_its_own_area_follows_the_station(hass, entry):
    """A connector without an area of its own inherits the station's area."""
    registry = dr.async_get(hass)
    area = ar.async_get(hass).async_create("Garage")
    _set_runtime(entry, {"S1": ["conn-a"]})
    _site, station, connector = _register_previous_release_devices(registry, entry)
    registry.async_update_device(station.id, area_id=area.id)

    register_runtime_devices(hass, entry)

    child = registry.async_get(connector.id)
    assert isinstance(child, dr.ChildDeviceEntry)
    assert child.area_id is None
    assert dr.async_get_effective_area_id(hass, child) == area.id


async def test_repeated_setup_with_several_stations_keeps_the_same_devices(hass, entry):
    """A reload neither duplicates nor reparents connectors."""
    _set_runtime(entry, {"S1": ["conn-a"], "S2": ["conn-b", "conn-c"]})
    registry = dr.async_get(hass)
    register_runtime_devices(hass, entry)
    first = _snapshot(registry, entry)

    register_runtime_devices(hass, entry)

    assert _snapshot(registry, entry) == first
    for serial, keys in {"S1": ["conn-a"], "S2": ["conn-b", "conn-c"]}.items():
        station = registry.async_get_device_by_identifier(_station_id(serial), entry.entry_id)
        assert station is not None
        assert {
            identifier
            for child in dr.async_entries_for_parent_device(registry, station.id)
            for identifier in child.identifiers
        } == {_connector_id(serial, key) for key in keys}


async def test_disabling_the_station_disables_its_connectors(hass, entry):
    _set_runtime(entry, {"S1": ["conn-a"]})
    register_runtime_devices(hass, entry)
    registry = dr.async_get(hass)
    station = registry.async_get_device_by_identifier(_station_id("S1"), entry.entry_id)
    child = registry.async_get_child_device_by_identifier(
        _connector_id("S1", "conn-a"), entry.entry_id
    )
    assert station is not None
    assert child is not None

    registry.async_update_device(station.id, disabled_by=dr.DeviceEntryDisabler.USER)
    assert registry.async_get(child.id).disabled_by is dr.DeviceEntryDisabler.DEVICE
    # Setup must not enable a connector of a disabled station.
    register_runtime_devices(hass, entry)
    assert registry.async_get(child.id).disabled_by is dr.DeviceEntryDisabler.DEVICE

    registry.async_update_device(station.id, disabled_by=None)
    assert registry.async_get(child.id).disabled_by is None


async def test_targeting_the_station_includes_its_connector_entities(hass, entry):
    """Changed semantics: an action on the station device also reaches connectors."""
    _set_runtime(entry, {"S1": ["conn-a"]})
    register_runtime_devices(hass, entry)
    registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    station = registry.async_get_device_by_identifier(_station_id("S1"), entry.entry_id)
    child = registry.async_get_child_device_by_identifier(
        _connector_id("S1", "conn-a"), entry.entry_id
    )
    assert station is not None
    assert child is not None
    station_switch = entity_registry.async_get_or_create(
        "switch", DOMAIN, "station-switch", config_entry=entry, device_id=station.id
    )
    connector_switch = entity_registry.async_get_or_create(
        "switch", DOMAIN, "connector-switch", config_entry=entry, device_id=child.id
    )

    selected = async_extract_referenced_entity_ids(
        hass, TargetSelection({ATTR_DEVICE_ID: station.id})
    )

    assert {station_switch.entity_id, connector_switch.entity_id} <= selected.indirectly_referenced


async def test_refused_conversion_keeps_a_regular_device_until_the_next_setup(hass, entry, caplog):
    """A failed conversion changes nothing and is retried at the next setup."""
    registry = dr.async_get(hass)
    _set_runtime(entry, {"S1": ["conn-a"]})
    _site, station, connector = _register_previous_release_devices(registry, entry)

    with patch.object(
        dr.DeviceRegistry,
        "async_get_or_create_child",
        side_effect=dr.DeviceInfoError(DOMAIN, {}, "simulated refusal"),
    ):
        register_runtime_devices(hass, entry)

    regular = registry.async_get(connector.id)
    assert isinstance(regular, dr.DeviceEntry)
    assert regular.via_device_id == station.id
    assert "stays a regular device: Home Assistant refused the conversion" in caplog.text
    # Home Assistant's message repeats the device info, serials included.
    assert "simulated refusal" not in caplog.text

    # A reload or restart starts the next setup session.
    registry.async_config_entry_unloaded(entry.entry_id)
    register_runtime_devices(hass, entry)

    child = registry.async_get(connector.id)
    assert isinstance(child, dr.ChildDeviceEntry)
    assert child.parent_device_id == station.id


async def test_partial_migration_completes_at_the_next_setup(hass, entry, caplog):
    """One connector converts, another is refused; the next setup finishes the job."""
    registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    _set_runtime(entry, {"S1": ["conn-a", "conn-b"]})
    _site, station, first = _register_previous_release_devices(registry, entry)
    second = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={_connector_id("S1", "conn-b")},
        name="Charger S1 | Connector 2",
        via_device_id=station.id,
    )
    registry.async_update_device(second.id, name_by_user="Back connector")
    registry.async_config_entry_unloaded(entry.entry_id)
    for key, device in (("conn-a", first), ("conn-b", second)):
        entity_registry.async_get_or_create(
            "sensor", DOMAIN, f"100:S1:uuid-S1:{key}:power", config_entry=entry, device_id=device.id
        )
    entities_before = {
        item.unique_id: (item.entity_id, item.device_id)
        for item in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    }
    convert = registry.async_get_or_create_child

    def refuse_second(**kwargs):
        if _connector_id("S1", "conn-b") in kwargs["identifiers"]:
            raise dr.DeviceInfoError(DOMAIN, {}, "simulated refusal")
        return convert(**kwargs)

    with patch.object(registry, "async_get_or_create_child", side_effect=refuse_second):
        register_runtime_devices(hass, entry)

    assert isinstance(registry.async_get(first.id), dr.ChildDeviceEntry)
    assert isinstance(registry.async_get(second.id), dr.DeviceEntry)
    assert registry.async_get(second.id).via_device_id == station.id
    assert caplog.text.count("stays a regular device") == 1

    # A reload or restart starts the next setup session.
    registry.async_config_entry_unloaded(entry.entry_id)
    register_runtime_devices(hass, entry)

    for device in (first, second):
        child = registry.async_get(device.id)
        assert isinstance(child, dr.ChildDeviceEntry)
        assert child.parent_device_id == station.id
    assert registry.async_get(second.id).name_by_user == "Back connector"
    assert {
        device.id for device in dr.async_entries_for_config_entry(registry, entry.entry_id)
    } == {_site.id, station.id}
    assert {
        item.unique_id: (item.entity_id, item.device_id)
        for item in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
    } == entities_before


async def test_connector_warnings_mask_serials_and_connector_uuids(hass, entry, caplog):
    """Users paste logs into issues: no full serial or connector UUID in warnings."""
    serial = "6230010364"
    connector_uuid = "7f3c9a2e-5b1d-4e8f-a6c4-0d9e8b7a1f23"
    registry = dr.async_get(hass)
    _set_runtime(entry, {serial: [connector_uuid]})
    registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={_connector_id(serial, connector_uuid)}
    )

    register_runtime_devices(hass, entry)

    warning = next(
        record.getMessage()
        for record in caplog.records
        if "stays a regular device" in record.message
    )
    assert warning == (
        "Connector device connector:100:200:6230****0364:7f3c****1f23 stays a regular device: "
        "Home Assistant refused the conversion"
    )
    assert serial not in caplog.text
    assert connector_uuid not in caplog.text


async def test_conversion_refused_by_home_assistant_keeps_the_regular_device(hass, entry, caplog):
    """Home Assistant refuses to convert a device registered in this setup session."""
    registry = dr.async_get(hass)
    _set_runtime(entry, {"S1": ["conn-a"]})
    connector = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={_connector_id("S1", "conn-a")}
    )

    register_runtime_devices(hass, entry)

    regular = registry.async_get(connector.id)
    assert isinstance(regular, dr.DeviceEntry)
    station = registry.async_get_device_by_identifier(_station_id("S1"), entry.entry_id)
    assert station is not None
    assert regular.via_device_id == station.id
    assert "stays a regular device" in caplog.text


async def test_child_of_another_device_is_left_unchanged(hass, entry, caplog):
    """Home Assistant does not reparent, so such a connector is not touched."""
    registry = dr.async_get(hass)
    other = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "station:100:999:OLD")}
    )
    child = registry.async_get_or_create_child(
        config_entry_id=entry.entry_id,
        identifiers={_connector_id("S1", "conn-a")},
        name="Old name",
        parent_device_id=other.id,
    )
    _set_runtime(entry, {"S1": ["conn-a"]})

    register_runtime_devices(hass, entry)

    unchanged = registry.async_get(child.id)
    assert isinstance(unchanged, dr.ChildDeviceEntry)
    assert unchanged.parent_device_id == other.id
    assert unchanged.name == "Old name"
    assert "is left unchanged" in caplog.text


def _station_metadata(registry: dr.DeviceRegistry, entry: MockConfigEntry) -> tuple[object, ...]:
    site = registry.async_get_device_by_identifier(SITE, entry.entry_id)
    station = registry.async_get_device_by_identifier(_station_id("S1"), entry.entry_id)
    assert site is not None
    assert station is not None
    return (station.id, station.name, station.model, station.serial_number, station.via_device_id)


async def test_connector_sharing_its_station_device_leaves_the_station_intact(hass, entry, caplog):
    """A blocked connector must not rename its station or link it to itself."""
    registry = dr.async_get(hass)
    _set_runtime(entry, {"S1": ["conn-a"]})
    site = registry.async_get_or_create(config_entry_id=entry.entry_id, identifiers={SITE})
    registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={_station_id("S1"), _connector_id("S1", "conn-a")},
        name="Charger S1",
        model="EV Wall",
        serial_number="S1",
        via_device_id=site.id,
    )
    registry.async_config_entry_unloaded(entry.entry_id)

    register_runtime_devices(hass, entry)

    station_id, name, model, serial, via = _station_metadata(registry, entry)
    assert (name, model, serial, via) == ("Charger S1", "EV Wall", "S1", site.id)
    assert dr.async_entries_for_parent_device(registry, station_id) == []
    assert "it shares a device with its charging station" in caplog.text


async def test_connector_identifier_of_a_station_leaves_the_station_intact(hass, entry, caplog):
    """A connector identifier that belongs to the station must not rewrite it."""
    registry = dr.async_get(hass)
    _set_runtime(entry, {"S1": ["conn-a"]})

    with patch(
        "custom_components.smappee_ev.runtime_devices.connector_device_identifier",
        return_value=_station_id("S1"),
    ):
        register_runtime_devices(hass, entry)

    station_id, name, model, serial, via = _station_metadata(registry, entry)
    site = registry.async_get_device_by_identifier(SITE, entry.entry_id)
    assert site is not None
    assert (name, model, serial, via) == ("Charger S1", "EV Wall", "S1", site.id)
    assert dr.async_entries_for_parent_device(registry, station_id) == []
    assert "a site or charging station uses its identifier" in caplog.text


async def test_validation_blocks_every_doubtful_conversion(hass, entry):
    registry = dr.async_get(hass)
    station = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={_station_id("S1")}
    )
    other = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={_station_id("S2")}
    )
    # A connector registered on the same device as its station.
    merged = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={_station_id("S3"), _connector_id("S3", "merged")},
    )
    # A connector device that is the parent of a child device itself.
    parent_connector = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={_connector_id("S1", "parent")}
    )
    registry.async_get_or_create_child(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "unrelated-child")},
        parent_device_id=parent_connector.id,
    )
    registry.async_get_or_create_child(
        config_entry_id=entry.entry_id,
        identifiers={_connector_id("S1", "own-child")},
        parent_device_id=station.id,
    )
    registry.async_get_or_create_child(
        config_entry_id=entry.entry_id,
        identifiers={_connector_id("S1", "other-child")},
        parent_device_id=other.id,
    )
    registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={_connector_id("S1", "regular")}
    )

    def plan(identifier: tuple[str, str], parent_id: str = station.id) -> ConnectorDevicePlan:
        return ConnectorDevicePlan(identifier=identifier, name="name", parent_device_id=parent_id)

    blocked = blocked_connector_conversions(
        registry,
        entry.entry_id,
        [
            plan(_connector_id("S1", "twice")),
            plan(_connector_id("S1", "twice")),
            plan(_station_id("S2")),
            plan(_connector_id("S1", "other-child")),
            plan(_connector_id("S3", "merged"), merged.id),
            plan(_connector_id("S1", "parent")),
            plan(_connector_id("S1", "own-child")),
            plan(_connector_id("S1", "regular")),
            plan(_connector_id("S1", "new")),
        ],
        {_station_id("S1"), _station_id("S2")},
    )

    reparent = "it is a child of another device and Home Assistant does not reparent"
    assert blocked == {
        _connector_id("S1", "twice"): "several connectors share its identifier",
        _station_id("S2"): "a site or charging station uses its identifier",
        _connector_id("S1", "other-child"): reparent,
        _connector_id("S3", "merged"): "it shares a device with its charging station",
        _connector_id("S1", "parent"): "its device has child devices",
    }


async def test_connector_parent_resolution(hass, entry):
    registry = dr.async_get(hass)
    station = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={_station_id("S1")}
    )
    other = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={_station_id("S2")}
    )
    registry.async_get_or_create_child(
        config_entry_id=entry.entry_id,
        identifiers={_connector_id("S1", "child")},
        parent_device_id=other.id,
    )
    registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={_connector_id("S1", "regular")}
    )

    def resolve(key: str, station_ids: set[tuple[str, str]]) -> str | None:
        return connector_parent_device_id(
            registry, entry.entry_id, {_connector_id("S1", key)}, station_ids
        )

    # An existing child keeps its parent, whatever the entity computes.
    assert resolve("child", {_station_id("S1")}) == other.id
    # A connector refused for conversion stays a regular device.
    assert resolve("regular", {_station_id("S1")}) is None
    assert resolve("new", {_station_id("S1")}) == station.id
    assert resolve("new", {_station_id("UNKNOWN")}) is None


async def test_connector_entity_joins_the_child_device_setup_registered(hass, entry):
    _set_runtime(entry, {"S1": ["conn-a"]})
    register_runtime_devices(hass, entry)
    registry = dr.async_get(hass)
    child = registry.async_get_child_device_by_identifier(
        _connector_id("S1", "conn-a"), entry.entry_id
    )
    assert child is not None
    before = _snapshot(registry, entry)

    registry_entry = await _add_entity(hass, entry, _connector_entity())

    assert registry_entry.device_id == child.id
    assert _snapshot(registry, entry) == before


async def test_connector_entity_registers_a_child_of_a_registered_station(hass, entry):
    registry = dr.async_get(hass)
    station = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={_station_id("S1")}
    )

    registry_entry = await _add_entity(hass, entry, _connector_entity())

    child = registry.async_get(registry_entry.device_id)
    assert isinstance(child, dr.ChildDeviceEntry)
    assert child.parent_device_id == station.id
    assert child.name == "Charger S1 | Connector 1"


async def test_connector_entity_keeps_a_regular_device_without_a_parent(hass, entry):
    """No station registered, or a refused conversion: a regular device as before."""
    registry = dr.async_get(hass)

    first = await _add_entity(hass, entry, _connector_entity(key="conn-a"))
    assert isinstance(registry.async_get(first.device_id), dr.DeviceEntry)

    registry.async_get_or_create(config_entry_id=entry.entry_id, identifiers={_station_id("S1")})
    regular = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={_connector_id("S1", "conn-b")}
    )
    second = await _add_entity(hass, entry, _connector_entity(key="conn-b"))
    assert second.device_id == regular.id
    assert isinstance(registry.async_get(regular.id), dr.DeviceEntry)


@pytest.mark.parametrize(
    "metadata",
    [
        {"control_sid": "200", "charging_station_serial": "S1", "station_name": "Charger S1"},
        {},
    ],
    ids=["full", "fallbacks"],
)
def test_connector_identity_matches_the_device_info(metadata):
    """Entities find their devices without reading a device info (HA 2026.12)."""
    identity = connector_device_identity(
        100, "S1", "uuid-S1", "1", connector_key="conn-a", **metadata
    )
    connector = make_device_info(
        100, "S1", "uuid-S1", "1", scope="connector", connector_key="conn-a", **metadata
    )
    station = make_device_info(100, "S1", "uuid-S1", scope="station", **metadata)

    assert identity.identifiers == connector["identifiers"]
    assert identity.name == connector["name"]
    assert identity.station_identifiers == station["identifiers"]


async def test_connector_entity_on_the_station_device_does_not_rename_it(hass, entry):
    """A connector registered on its station's device attaches as the station."""
    registry = dr.async_get(hass)
    station = registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={_station_id("S1"), _connector_id("S1", "conn-a")},
        name="Charger S1",
        model="EV Wall",
    )

    registry_entry = await _add_entity(hass, entry, _connector_entity())

    assert registry_entry.device_id == station.id
    shared = registry.async_get(station.id)
    assert isinstance(shared, dr.DeviceEntry)
    assert (shared.name, shared.model) == ("Charger S1", "EV Wall")


def test_connector_entity_outside_home_assistant_has_regular_metadata():
    """Without a platform there is no registry to find a parent in."""
    info = device_info_fields(_connector_entity().device_info)

    assert info["identifiers"] == {_connector_id("S1", "conn-a")}
    assert "parent_device_id" not in info


async def test_incomplete_topology_never_removes_a_connector(hass, entry):
    """A connector missing from one Dashboard answer stays; the user may remove it."""
    _set_runtime(entry, {"S1": ["conn-a", "conn-b"]})
    register_runtime_devices(hass, entry)
    registry = dr.async_get(hass)
    current = registry.async_get_child_device_by_identifier(
        _connector_id("S1", "conn-a"), entry.entry_id
    )
    missing = registry.async_get_child_device_by_identifier(
        _connector_id("S1", "conn-b"), entry.entry_id
    )
    assert current is not None
    assert missing is not None

    _set_runtime(entry, {"S1": ["conn-a"]})
    register_runtime_devices(hass, entry)

    assert registry.async_get(missing.id) is not None
    assert await async_remove_config_entry_device(hass, entry, current) is False
    assert await async_remove_config_entry_device(hass, entry, missing) is True


async def test_removing_registry_entries_counts_and_removes_connectors(hass, entry):
    _set_runtime(entry, {"S1": ["conn-a", "conn-b"]})
    register_runtime_devices(hass, entry)
    registry = dr.async_get(hass)

    _entities, devices = async_remove_config_entry_registry_entries(hass, entry)

    assert devices == 4
    assert dr.async_entries_for_config_entry(registry, entry.entry_id) == []
    assert dr.async_child_entries_for_config_entry(registry, entry.entry_id) == []


async def test_older_release_can_no_longer_register_a_converted_connector(hass, entry):
    """Why a downgrade breaks: Home Assistant refuses a regular device for a child."""
    _set_runtime(entry, {"S1": ["conn-a"]})
    register_runtime_devices(hass, entry)
    registry = dr.async_get(hass)
    station = registry.async_get_device_by_identifier(_station_id("S1"), entry.entry_id)
    assert station is not None

    with pytest.raises(dr.DeviceInfoError):
        registry.async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={_connector_id("S1", "conn-a")},
            via_device_id=station.id,
        )
