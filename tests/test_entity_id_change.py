"""Entity ID changes on Home Assistant 2026.12 and later.

Home Assistant 2026.12 changes an entity ID in place for entities that opt in,
instead of removing and re-adding them. A class that runs code when it is added
must opt in itself; from Home Assistant 2027.11 the re-add fallback is gone.
"""

from __future__ import annotations

from datetime import timedelta
import importlib
import inspect
import logging
import pkgutil
from unittest.mock import MagicMock

from homeassistant.core import State
from homeassistant.helpers import entity as ha_entity, entity_registry as er
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import EntityPlatform
import pytest

import custom_components.smappee_ev as integration
from custom_components.smappee_ev.api.device_handle import SmappeeDeviceHandle
from custom_components.smappee_ev.const import DOMAIN
from custom_components.smappee_ev.coordinator import SmappeeCoordinator
from custom_components.smappee_ev.models.state import ConnectorState, IntegrationData, StationState
from custom_components.smappee_ev.switch import SmappeeChargingSwitch
from tests.ha_common import MockConfigEntry, mock_restore_cache

requires_readd = getattr(ha_entity, "_entity_class_requires_readd", None)
pytestmark = pytest.mark.skipif(
    requires_readd is None, reason="Home Assistant before 2026.12 always re-adds"
)


def _smappee_entity_classes() -> list[type[Entity]]:
    classes: dict[str, type[Entity]] = {}
    for module_info in pkgutil.walk_packages(integration.__path__, f"{integration.__name__}."):
        module = importlib.import_module(module_info.name)
        for _, cls in inspect.getmembers(module, inspect.isclass):
            if issubclass(cls, Entity) and cls.__module__.startswith(integration.__name__):
                classes[f"{cls.__module__}.{cls.__qualname__}"] = cls
    return list(classes.values())


def test_every_entity_class_changes_its_entity_id_in_place() -> None:
    """A class that runs code when added must opt in, or renames break from 2027.11."""
    assert requires_readd is not None

    class Unmigrated(SmappeeChargingSwitch):
        async def async_added_to_hass(self) -> None:
            await super().async_added_to_hass()

    # The check itself must still recognise a class that did not opt in.
    assert requires_readd(Unmigrated)

    classes = _smappee_entity_classes()
    assert SmappeeChargingSwitch in classes
    assert [cls.__qualname__ for cls in classes if requires_readd(cls)] == []


async def test_renamed_charging_switch_keeps_its_restored_intent(hass) -> None:
    """The EVCC intent restored at startup survives a rename, without re-adding."""
    entry = MockConfigEntry(domain=DOMAIN)
    entry.add_to_hass(hass)
    mock_restore_cache(hass, [State("switch.evcc_charging", "on")])

    coordinator = MagicMock(spec=SmappeeCoordinator)
    coordinator.last_update_success = True
    coordinator.monitoring_only = False
    coordinator.data = IntegrationData(
        station=StationState(), connectors={"connector-uuid": ConnectorState(connector_number=1)}
    )
    api = MagicMock(spec=SmappeeDeviceHandle)
    api.serial = "SERIAL123"
    api.connector_number = 1
    switch = SmappeeChargingSwitch(
        coordinator=coordinator,
        api_client=api,
        sid=12345,
        station_uuid="station-uuid",
        connector_uuid="connector-uuid",
    )
    switch.entity_id = "switch.evcc_charging"
    added = 0
    original_added = switch.async_added_to_hass

    async def counting_added() -> None:
        nonlocal added
        added += 1
        await original_added()

    switch.async_added_to_hass = counting_added  # type: ignore[method-assign]
    platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain="switch",
        platform_name=DOMAIN,
        platform=None,
        scan_interval=timedelta(seconds=30),
        entity_namespace=None,
    )
    platform.config_entry = entry
    await platform.async_add_entities([switch])
    assert hass.states.get("switch.evcc_charging").state == "on"

    er.async_get(hass).async_update_entity(
        "switch.evcc_charging", new_entity_id="switch.garage_evcc_charging"
    )
    await hass.async_block_till_done()

    assert added == 1
    assert switch.entity_id == "switch.garage_evcc_charging"
    assert hass.states.get("switch.evcc_charging") is None
    assert hass.states.get("switch.garage_evcc_charging").state == "on"

    # The coordinator listener still writes the state under the new entity ID.
    coordinator.monitoring_only = True
    switch._handle_coordinator_update()
    assert hass.states.get("switch.garage_evcc_charging").state == "unavailable"
