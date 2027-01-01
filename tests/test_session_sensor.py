from datetime import UTC, datetime
from unittest.mock import MagicMock

from homeassistant.components.sensor import SensorDeviceClass, SensorStateClass
from homeassistant.const import UnitOfEnergy
import pytest

from custom_components.smappee_ev.api.device_handle import SmappeeDeviceHandle
from custom_components.smappee_ev.coordinator import SmappeeCoordinator
from custom_components.smappee_ev.models.state import ConnectorState, IntegrationData, StationState
from custom_components.smappee_ev.sensor import (
    ConnectorSessionEnergySensor,
    ConnectorSessionRfidSensor,
)


def _make_sensor(connector_uuid: str = "conn-1") -> ConnectorSessionEnergySensor:
    coordinator = MagicMock(spec=SmappeeCoordinator)
    coordinator.data = IntegrationData(
        station=StationState(),
        connectors={
            "conn-1": ConnectorState(connector_number=1),
            "conn-2": ConnectorState(connector_number=2),
        },
        recent_sessions=[
            {"connectorUuid": "conn-2", "energy": 8.1},
            {
                "connectorUuid": "conn-1",
                "energy": 3.4,
                "from": 1_781_273_310_000,
                "to": 1_781_273_910_000,
            },
        ],
    )
    coordinator.connector_clients = {"conn-1": MagicMock(), "conn-2": MagicMock()}
    api_client = MagicMock(spec=SmappeeDeviceHandle)
    api_client.serial = "SERIAL123"
    api_client.charging_station_serial = "STATION123"
    api_client.smart_device_id = "device-1"
    api_client.connector_number = 1
    return ConnectorSessionEnergySensor(coordinator, api_client, 1, "station", connector_uuid)


def test_session_energy_sensor_filters_by_connector_uuid():
    sensor = _make_sensor("conn-1")

    assert sensor.native_value == 3.4
    attrs = sensor.extra_state_attributes
    assert attrs["connectorUuid"] == "conn-1"
    assert attrs["from"] == datetime.fromtimestamp(1_781_273_310, tz=UTC).isoformat()
    assert attrs["to"] == datetime.fromtimestamp(1_781_273_910, tz=UTC).isoformat()
    assert attrs["duration_minutes"] == 10.0


def test_session_energy_sensor_metadata():
    sensor = _make_sensor()

    assert sensor._attr_device_class == SensorDeviceClass.ENERGY
    assert sensor._attr_native_unit_of_measurement == UnitOfEnergy.KILO_WATT_HOUR
    assert sensor._attr_state_class == SensorStateClass.TOTAL


def test_session_energy_sensor_avoids_ambiguous_multi_connector_fallback():
    sensor = _make_sensor("unknown-connector")

    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {"session_queried_at": None}


@pytest.mark.parametrize("serial_key", ["serialNumber", "serial"])
@pytest.mark.parametrize("number_key", ["position", "label"])
@pytest.mark.parametrize("number", [1, "1"])
def test_session_energy_sensor_matches_nested_station_and_controller(
    serial_key, number_key, number
):
    sensor = _make_sensor()
    sensor.coordinator.data.recent_sessions = [
        {
            "station": {serial_key: "OTHER_STATION"},
            "controller": {number_key: number},
            "energy": 99,
        },
        {
            "station": {serial_key: "STATION123"},
            "controller": {number_key: 2},
            "energy": 88,
        },
        {
            "station": {serial_key: "STATION123"},
            "controller": {number_key: number},
            "energy": "3.456",
            "from": 1_781_273_310_000,
            "to": 1_781_273_910_000,
        },
    ]

    assert sensor.native_value == 3.46
    attrs = sensor.extra_state_attributes
    assert attrs["from"] == datetime.fromtimestamp(1_781_273_310, tz=UTC).isoformat()
    assert attrs["to"] == datetime.fromtimestamp(1_781_273_910, tz=UTC).isoformat()
    assert attrs["duration_minutes"] == 10.0
    assert attrs["duration_formatted"] == "00:10:00"
    assert "station" not in attrs
    assert "controller" not in attrs


@pytest.mark.parametrize(
    "session",
    [
        {
            "station": {"serialNumber": "OTHER_STATION"},
            "controller": {"position": 1},
            "energy": 99,
        },
        {
            "station": {"serialNumber": "STATION123"},
            "controller": {"position": 2},
            "energy": 88,
        },
        {"station": None, "controller": None, "energy": 99},
        {"station": {"serialNumber": "STATION123"}, "controller": {}, "energy": 99},
    ],
)
def test_session_energy_sensor_rejects_unmatched_nested_sessions(session):
    sensor = _make_sensor()
    sensor.coordinator.data.recent_sessions = [session]

    assert sensor.native_value is None
    assert sensor.extra_state_attributes == {"session_queried_at": None}


def _make_rfid_sensor(sessions, **state) -> ConnectorSessionRfidSensor:
    source = _make_sensor()
    source.coordinator.data.recent_sessions = sessions
    for key, value in state.items():
        setattr(source.coordinator.data.connectors["conn-1"], key, value)
    return ConnectorSessionRfidSensor(source.coordinator, source.api_client, 1, "station", "conn-1")


@pytest.mark.parametrize(
    ("session", "card"),
    [
        ({"rfid": " 04AB12 ", "status": "STARTED"}, "04AB12"),
        ({"rfid": 12345, "status": "SUSPENDED"}, "12345"),
        # An explicit running status wins over an interim end time.
        ({"rfid": "04AB12", "status": "CHARGING", "to": 2_000}, "04AB12"),
        ({"rfid": "04AB12"}, "04AB12"),
        ({"rfid": "04AB12", "to": 2_000}, None),
        ({"rfid": "04AB12", "status": "STOPPED"}, None),
        ({"rfid": "", "status": "STARTED"}, None),
        ({"rfid": {"id": "04AB12"}, "status": "STARTED"}, None),
        ({"status": "STARTED"}, None),
    ],
)
def test_rfid_sensor_shows_only_the_card_of_a_running_session(session, card):
    sensor = _make_rfid_sensor([{"connectorUuid": "conn-1", "from": 1_000, **session}])

    assert sensor.native_value == card


def test_rfid_sensor_never_shows_another_or_previous_card():
    other = {"connectorUuid": "conn-2", "from": 3_000, "rfid": "OTHER", "status": "STARTED"}
    previous = {"connectorUuid": "conn-1", "from": 1_000, "rfid": "OLD", "status": "STARTED"}
    current = {"connectorUuid": "conn-1", "from": 2_000, "status": "STARTED"}

    assert _make_rfid_sensor([other]).native_value is None
    # A session started without a card must not fall back to the previous one.
    assert _make_rfid_sensor([other, previous, current]).native_value is None


def test_rfid_sensor_clears_when_mqtt_reports_the_end_first():
    session = {"connectorUuid": "conn-1", "from": 1_000, "rfid": "04AB12", "status": "STARTED"}

    assert _make_rfid_sensor([session], session_state="CHARGING").native_value == "04AB12"
    assert _make_rfid_sensor([session], session_state="STOPPED").native_value is None


def test_rfid_sensor_is_disabled_by_default():
    assert _make_rfid_sensor([]).entity_registry_enabled_default is False
