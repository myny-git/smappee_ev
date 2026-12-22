"""Generic CT mapping and live site sensors, including the three-phase #366 layout."""

from copy import deepcopy
from datetime import timedelta
import json
from unittest.mock import AsyncMock, MagicMock

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
import pytest

from custom_components.smappee_ev import sensor
from custom_components.smappee_ev.api.discovery import (
    measurement_role,
    parse_mqtt_channel_specs_from_highlevel,
)
from custom_components.smappee_ev.api.submeters import meter_paths
from custom_components.smappee_ev.coordinators.submeters import build_submeters
from custom_components.smappee_ev.diagnostics import _mqtt_info
from custom_components.smappee_ev.mqtt_setup import _build_mqtt_routes
from custom_components.smappee_ev.mqtt_specs import split_highlevel_configs_by_scope
from tests.ha_common import device_info_fields
from tests.test_storage import TOPIC, channel, coordinator, entities


def heat_pump():
    """Only channel metadata from #366, with synthetic identifiers and name."""
    channels = {
        "activePower": channel(*[(f"$.channelData[{i}]", 1) for i in (9, 11, 13)]),
        "current": channel(*[(f"$.currentData[{i}]", 1) for i in (3, 4, 5)]),
        "reactivePower": channel(*[(f"$.reactivePowerData[{i}]", 1) for i in (3, 4, 5)]),
        "meterReadings": channel(
            *[(f"$.importActiveEnergyData[{i}]", 1) for i in (3, 4, 5)],
            *[(f"$.exportActiveEnergyData[{i}]", -1) for i in (3, 4, 5)],
        ),
    }
    for ch in channels.values():
        for i, aspect in enumerate(ch["aspectPaths"]):
            aspect["label"] = ("PHASEA", "PHASEB", "PHASEC")[i % 3]
    return {
        "type": "APPLIANCE",
        "id": 87,
        "name": "Heat pump",
        "appliance": {"type": "HEAT_PUMP"},
        "updateChannels": channels,
        "actuals": [
            {"updateChannels": {"activePower": channel((f"$.channelData[{i}]", 1))}}
            for i in (9, 11, 13)
        ],
    }


def sample():
    return {
        "channelData": [0] * 9 + [435, 486, 391, 428, 436, 539],
        "currentData": [0] * 3 + [2945, 2604, 3109],
        "reactivePowerData": [0] * 3 + [486, 428, 539],
        "importActiveEnergyData": [0] * 3 + [1000000, 2000000, 2400123],
        "exportActiveEnergyData": [0] * 3 + [0, 0, 1],
    }


async def meter_entities(hass, coord):
    return {
        e.translation_key: e
        for e in await entities(hass, coord)
        if isinstance(e, sensor.SubmeterEntity)
    }


async def test_three_phase_heat_pump(hass):
    cfg = {"measurements": [heat_pump()]}
    coord = coordinator(hass, cfg)
    specs = parse_mqtt_channel_specs_from_highlevel(1, cfg)
    assert len(specs) == 4
    assert split_highlevel_configs_by_scope({1: cfg}) == ({1: cfg}, {})
    assert _build_mqtt_routes(specs, coord, {}) == {TOPIC: [coord]}
    devices = await meter_entities(hass, coord)
    assert len(devices) == 13
    assert {k for k, v in devices.items() if v.entity_registry_enabled_default} == {
        "power",
        "energy_import",
    }
    assert all(not e.available for e in devices.values())
    assert len({e.unique_id for e in devices.values()}) == 13
    for e in devices.values():
        info = device_info_fields(e.device_info)
        assert info["name"] == "Heat pump"
        assert info["identifiers"] == {("smappee_ev", "submeter:1:1:87")}
    result = coord.apply_mqtt_properties(TOPIC, sample())
    assert len(result.site_fields) == 13
    assert all(e.available for e in devices.values())
    assert devices["power"].native_value == 1262
    assert devices["power"].device_class == SensorDeviceClass.POWER
    assert devices["reactive_power"].native_value == 1453
    assert devices["reactive_power"].device_class == SensorDeviceClass.REACTIVE_POWER
    assert devices["current_l1"].native_unit_of_measurement == "A"
    assert [devices[f"current_l{i}"].native_value for i in (1, 2, 3)] == [2.945, 2.604, 3.109]
    assert [devices[f"power_l{i}"].native_value for i in (1, 2, 3)] == [435, 391, 436]
    assert devices["energy_import"].native_value == pytest.approx(5400.123)
    assert devices["energy_export"].native_value == 0.001
    assert devices["energy_import"].state_class == SensorStateClass.TOTAL_INCREASING
    assert devices["energy_import"].native_unit_of_measurement == "kWh"
    assert devices["power_factor_l1"].native_value == pytest.approx(0.667, abs=0.001)
    assert devices["power_factor_l1"].device_class == SensorDeviceClass.POWER_FACTOR
    assert not coord.apply_mqtt_properties("unrelated", sample()).site_fields
    coord.apply_mqtt_properties(TOPIC, {"channelData": [0] * 14, "reactivePowerData": [0] * 6})
    assert devices["power"].native_value == 0
    assert devices["power_factor_l1"].native_value is None


async def test_independent_expiry_and_recovery(hass, monkeypatch):
    coord = coordinator(hass, {"measurements": [heat_pump()]})
    devices = await meter_entities(hass, coord)
    energy = devices["energy_import"]
    monkeypatch.setattr(sensor.SmappeeSiteEntity, "async_added_to_hass", AsyncMock())
    energy.async_get_last_sensor_data = AsyncMock(return_value=MagicMock(native_value=5000))
    await energy.async_added_to_hass()
    assert energy.native_value == 5000
    coord.apply_mqtt_properties(TOPIC, sample())
    assert energy.native_value == pytest.approx(5400.123)
    coord.apply_mqtt_properties(TOPIC, {"importActiveEnergyData": [0] * 6})
    assert energy.native_value == pytest.approx(5400.123)
    power = devices["power"]
    coord.measurement_freshness.received[None, power._mqtt_field] -= timedelta(hours=1)
    assert not power.available
    assert energy.available
    payload = sample()
    # Remove index 13 (phase C), not just its neighbouring reactive sample.
    del payload["channelData"][13:]
    coord.apply_mqtt_properties(TOPIC, payload)
    assert not power.available
    assert power.native_value == 1262
    listener = MagicMock()
    remove = coord.async_add_listener(listener)
    coord.apply_mqtt_properties(TOPIC, sample())
    assert power.available
    listener.assert_called_once()
    remove()


@pytest.mark.parametrize("bad", [True, float("nan"), float("inf"), None, "12", {}, []])
def test_bad_samples_do_not_refresh_or_zero_totals(bad):
    specs = parse_mqtt_channel_specs_from_highlevel(1, {"measurements": [heat_pump()]})
    meter = build_submeters(specs)["1:87"]
    accepted = set()
    reading = meter.readings["power"]
    payload = sample()
    payload["channelData"][9] = bad
    assert not reading.apply(payload, accepted)
    assert not meter.readings["energy_import"].apply({"importActiveEnergyData": [-1] * 6}, accepted)
    assert not accepted


async def test_distinct_renamable_devices_and_charger_exclusion(hass):
    pump = heat_pump()
    second = {
        "id": 88,
        "type": "APPLIANCE",
        "category": "OTHER",
        "name": "Heat pump",
        "updateChannels": {"activePower": channel(("$.activePowerData[1]", -1))},
    }
    charger = {**second, "id": 89, "category": "car-charger"}
    cfg = {"measurements": [pump, second, charger, deepcopy(pump)]}
    coord = coordinator(hass, cfg)
    assert len(coord.submeters) == 2
    before = {e.unique_id for e in await entities(hass, coord)}
    coord.apply_mqtt_properties(TOPIC, {**sample(), "activePowerData": [0, 100]})
    assert coord.submeters["1:88"].readings["power"].value == -100
    assert coord.submeters["1:87"].readings["power"].value == 1262
    second["name"] = "New name"
    cfg["measurements"].reverse()
    renamed = coordinator(hass, cfg)
    assert before == {e.unique_id for e in await entities(hass, renamed)}
    assert renamed.submeters["1:88"].name == "New name"
    assert measurement_role(charger) == "car_charger"


async def test_dedicated_single_phase_topic_does_not_replace_site_totals(hass):
    power = channel(("$.activePowerData[0]", 1), topic="boiler")
    power["aspectPaths"][0]["label"] = "PHASEB"
    cfg = {
        "measurements": [
            {
                "type": "GRID",
                "updateChannels": {"activePower": channel(("$.activePowerData[0]", 1))},
            },
            {
                "type": "APPLIANCE",
                "id": 0,
                "name": "Boiler",
                "updateChannels": {"activePower": power},
            },
        ]
    }
    coord = coordinator(hass, cfg)
    await coord._ensure_power_index_map()
    devices = await meter_entities(hass, coord)
    assert set(devices) == {"power", "power_l2"}
    coord.apply_mqtt_properties(TOPIC, {"activePowerData": [500], "consumptionPower": 700})
    coord.apply_mqtt_properties("boiler", {"activePowerData": [234], "consumptionPower": 0})
    assert devices["power"].native_value == 234
    assert devices["power_l2"].native_value == 234
    assert coord.data.site.grid_power_total == 500
    assert coord.data.site.house_consumption_power == 700


def test_actuals_only_mapping_without_identity_and_incomplete_groups():
    pump = heat_pump()
    del pump["updateChannels"], pump["name"], pump["id"]
    specs = parse_mqtt_channel_specs_from_highlevel(1, {"measurements": [pump]})
    (meter,) = build_submeters(specs).values()
    assert meter.name == "Heat pump"
    assert meter.readings["power"].apply(sample(), set())
    assert meter.readings["power"].value == 1262
    pump["actuals"][1]["updateChannels"]["activePower"]["name"] = "other"
    assert measurement_role(pump) is None
    pump["actuals"].append(None)
    assert measurement_role(pump) is None


def test_separate_topics_labels_and_private_fields():
    pump = heat_pump()
    channels = pump["updateChannels"]
    channels["reactivePower"]["name"] = "other"
    channels["current"]["aspectPaths"].reverse()
    channels["current"]["aspectPaths"][0]["private"] = "sensitive metadata"
    channels["current"]["aspectPaths"][0]["multiplier"] = 2
    specs = parse_mqtt_channel_specs_from_highlevel(1, {"measurements": [pump]})
    info = json.dumps(_mqtt_info(MagicMock(_mqtt_specs=specs, _slus=[])), default=str)
    assert "Heat pump" not in info
    assert "sensitive metadata" not in info
    (meter,) = build_submeters(specs).values()
    assert "power_factor_l1" not in meter.readings
    assert meter.readings["current_l3"].apply(sample(), set())
    assert meter.readings["current_l3"].value == 6.218


@pytest.mark.parametrize(
    "aspects",
    [
        None,
        [None],
        [{"path": "$.channelData[-1]"}],
        [{"path": "$.channelData[0]", "multiplier": False}],
        [{"path": "$.channelData[0]", "multiplier": 0}],
        [{"path": "$.channelData[0]", "multiplier": float("inf")}],
        [{"path": f"$.channelData[{i}]", "label": "PHASEA"} for i in range(2)],
    ],
)
def test_malformed_mapping(aspects):
    assert not meter_paths("activePower", aspects)


def test_duplicate_paths_and_default_energy_sign():
    path = {"path": "$.exportActiveEnergyData[2]"}
    assert meter_paths("meterReadings", [path, path]) == [{**path, "label": "L1", "multiplier": -1}]
