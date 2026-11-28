"""End-to-end upgrade of an installation whose connectors are regular devices."""

from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
    label_registry as lr,
)
import pytest

from custom_components.smappee_ev import PLATFORMS
from tests import test_mqtt_bootstrap as bootstrap, test_recovery_integration as recovery

entry = bootstrap.entry
recovery_dashboard = recovery.recovery_dashboard


def _is_connector(device: dr.AnyDeviceEntry) -> bool:
    return any(identifier.startswith("connector:") for _domain, identifier in device.identifiers)


def _entity_snapshot(hass, entry_id: str) -> dict[str, tuple[object, ...]]:
    """Every registry field a user or an automation can depend on."""
    return {
        item.unique_id: (
            item.entity_id,
            item.device_id,
            item.disabled_by,
            item.hidden_by,
            item.name,
            item.icon,
            item.area_id,
            frozenset(item.labels),
            item.original_name,
        )
        for item in er.async_entries_for_config_entry(er.async_get(hass), entry_id)
    }


async def _setup(hass, entry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED


async def _unload(hass, entry) -> None:
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


def _previous_release():
    """Register connectors as regular devices, as releases before child devices did."""
    return (
        patch(
            "custom_components.smappee_ev.runtime_devices.blocked_connector_conversions",
            side_effect=lambda _registry, _entry_id, plans, _reserved: {
                plan.identifier: "previous release" for plan in plans
            },
        ),
        patch("custom_components.smappee_ev.entity.connector_parent_device_id", return_value=None),
    )


async def test_upgrade_keeps_the_entity_registry_of_every_platform(
    hass, entry, recovery_dashboard, enable_custom_integrations
):
    recovery_dashboard.async_get_recent_sessions = AsyncMock(return_value=[])
    devices = dr.async_get(hass)
    entities = er.async_get(hass)
    with (
        patch(
            "custom_components.smappee_ev.create_dashboard_client", return_value=recovery_dashboard
        ),
        patch("custom_components.smappee_ev.api.mqtt_gateway.SmappeeMqtt.start", new=AsyncMock()),
    ):
        blocked, no_parent = _previous_release()
        with blocked, no_parent:
            await _setup(hass, entry)
        await _unload(hass, entry)

        connectors = [
            device
            for device in dr.async_entries_for_config_entry(devices, entry.entry_id)
            if _is_connector(device)
        ]
        assert connectors
        assert all(isinstance(device, dr.DeviceEntry) for device in connectors)
        station_ids = {device.via_device_id for device in connectors}
        connector_entities = [
            item
            for item in er.async_entries_for_config_entry(entities, entry.entry_id)
            if item.device_id in {device.id for device in connectors}
        ]
        assert len(connector_entities) >= 4

        # Customizations a user makes on the previous release.
        area = ar.async_get(hass).async_create("Driveway")
        label = lr.async_get(hass).async_create("EV")
        devices.async_update_device(
            connectors[0].id,
            name_by_user="Front connector",
            area_id=area.id,
            labels={label.label_id},
        )
        renamed, disabled, hidden, named = connector_entities[:4]
        entities.async_update_entity(
            renamed.entity_id, new_entity_id=f"{renamed.domain}.my_charger_custom"
        )
        entities.async_update_entity(disabled.entity_id, disabled_by=er.RegistryEntryDisabler.USER)
        entities.async_update_entity(hidden.entity_id, hidden_by=er.RegistryEntryHider.USER)
        entities.async_update_entity(
            named.entity_id, name="My connector", icon="mdi:ev-station", area_id=area.id
        )
        before = _entity_snapshot(hass, entry.entry_id)
        assert {entity_id.split(".")[0] for entity_id, *_ in before.values()} == {
            str(platform) for platform in PLATFORMS
        }

        # The upgrade.
        await _setup(hass, entry)

        assert _entity_snapshot(hass, entry.entry_id) == before
        for device in connectors:
            child = devices.async_get(device.id)
            assert isinstance(child, dr.ChildDeviceEntry)
            assert child.parent_device_id in station_ids
            assert child.parent_device_id == device.via_device_id
        customized = devices.async_get(connectors[0].id)
        assert customized.name_by_user == "Front connector"
        assert customized.area_id == area.id
        assert customized.labels == {label.label_id}
        assert dr.async_entries_for_config_entry(devices, entry.entry_id) == [
            device
            for device in dr.async_entries_for_config_entry(devices, entry.entry_id)
            if not _is_connector(device)
        ]
        assert hass.states.get(f"{renamed.domain}.my_charger_custom") is not None
        await _unload(hass, entry)


@pytest.fixture(autouse=True)
def _no_session_tracking():
    """Session refresh timers are not part of the device registry upgrade."""
    with patch(
        "custom_components.smappee_ev.coordinator.SmappeeCoordinator.async_start_session_tracking"
    ):
        yield
