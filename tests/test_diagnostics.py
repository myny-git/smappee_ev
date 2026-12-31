"""Test the Smappee EV diagnostics."""

from datetime import UTC, datetime, timedelta
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from custom_components.smappee_ev.api.device_handle import SmappeeDeviceHandle
from custom_components.smappee_ev.coordinators.power import PowerMixin
from custom_components.smappee_ev.diagnostics import (
    REDACT_KEYS,
    _dashboard_info,
    _diagnostic_topic,
    _handle_info,
    _meter_diagnostics,
    _mqtt_client_count,
    _mqtt_info,
    _mqtt_routing_info,
    _obfuscate,
    _payload_schema_info,
    _power_mapping_info,
    _redact_nested_text_values,
    _redact_text_values,
    _safe_len,
    _safe_sorted,
    async_get_config_entry_diagnostics,
)
from custom_components.smappee_ev.models.mqtt_diagnostics import (
    MqttRouteDiagnosticTarget,
    MqttRoutingDiagnostics,
)
from custom_components.smappee_ev.models.state import ConnectorState, IntegrationData, StationState
from tests.factories import (
    make_config_entry,
    make_connector_runtime,
    make_runtime_data,
    make_site_runtime,
    make_station_runtime,
)


def test_diagnostics_small_helpers_are_stable_and_defensive():
    assert _obfuscate(None) is None
    assert _obfuscate("") is None
    assert _obfuscate("A") == "***"
    assert _obfuscate("AB") == "A***"
    assert _obfuscate(6220000001) == "622***01"
    assert _obfuscate(620000001) == "6200***"
    assert _obfuscate("CARCHARGER-0001") == "CARC***"
    assert _obfuscate("00000000-0000-4000-8000-0000000000ab") == "0000...00ab"
    assert _safe_len(123) == 0
    assert _safe_len([1, 2, 3]) == 3
    assert _safe_sorted({"b", "a"}) == ["a", "b"]
    assert _safe_sorted("not-a-container-list") == []

    assert _redact_text_values(123, ["secret"]) == 123
    assert _redact_nested_text_values(
        ("secret", {"nested": "keep secret"}),
        ["secret"],
    ) == ["**REDACTED**", {"nested": "keep **REDACTED**"}]

    assert _handle_info(None) == {}
    assert _mqtt_info(None) == {"configured": False}
    assert _mqtt_client_count(None) == 0
    assert _mqtt_client_count({1: [object(), object()], 2: object(), 3: None}) == 3


def test_diagnostics_mqtt_and_dashboard_helpers_cover_fallback_shapes():
    mqtt_one = SimpleNamespace(
        _slu="SITE_UUID_123456",
        _slu_id=123,
        _client_id="CLIENT_ID_123456",
        _serial="SERIAL_123456",
        _slus=("SITE_UUID_123456",),
        _mqtt_specs=(
            SimpleNamespace(
                service_location_id=123,
                role="grid",
                metric="activePower",
                topic="servicelocation/SITE_UUID_123456/power",
                username="user",
                password="pass",  # noqa: S106 - fake diagnostics password
                aspect_paths=("path/SITE_UUID_123456",),
            ),
        ),
    )
    mqtt_two = SimpleNamespace(_mqtt_specs=())

    info = _mqtt_info([mqtt_one, mqtt_two], ["SITE_UUID_123456"])

    assert info["configured"] is True
    assert info["client_count"] == 2
    assert info["clients"][0]["spec_count"] == 1
    assert info["clients"][0]["specs"][0]["aspect_paths"] == ["path/**REDACTED**"]

    assert _dashboard_info(None) == {"configured": False}
    assert _dashboard_info(SimpleNamespace(api=None)) == {"configured": False}
    dashboard = SimpleNamespace(
        username="user",
        password=None,
        refresh_token="refresh",  # noqa: S106 - fake diagnostics token
        _token="token",  # noqa: S106 - fake diagnostics token
        _token_expires_at_ms=123,
    )
    assert _dashboard_info(SimpleNamespace(dashboard=dashboard)) == {
        "configured": True,
        "client_type": "SimpleNamespace",
        "username_present": True,
        "password_present": False,
        "refresh_token_present": True,
        "access_token_present": True,
        "token_expires_at_present": True,
    }


@pytest.fixture
def mock_integration():
    """Create mock integration."""
    integration = MagicMock()
    integration.version = "1.0.0"
    return integration


@pytest.fixture
def mock_runtime_data():
    """Create mock runtime data with sites, mqtt, etc."""
    coordinator = MagicMock()
    runtime = make_runtime_data(
        api=None,
        sites={
            12345: make_site_runtime(
                site_location_id=12345,
                site_uuid="test-uuid",
                gateway_serial="SERIAL123",
                stations={
                    "station-uuid-1": make_station_runtime(
                        site_location_id=12345,
                        control_location_id=12345,
                        station_uuid="station-uuid-1",
                        coordinator=coordinator,
                        station_client=SmappeeDeviceHandle(
                            serial="STATION001",
                            smart_device_uuid="station-uuid-1",
                            smart_device_id="station-device-1",
                            service_location_id=12345,
                            is_station=True,
                        ),
                        connectors={
                            "connector-uuid-1": make_connector_runtime(
                                connector_key="connector-uuid-1",
                                connector_uuid="connector-uuid-1",
                                connector_position=1,
                                connector_client=SmappeeDeviceHandle(
                                    serial="STATION001",
                                    smart_device_uuid="connector-uuid-1",
                                    smart_device_id="connector-device-1",
                                    service_location_id=12345,
                                    connector_number=1,
                                ),
                            ),
                            "connector-uuid-2": make_connector_runtime(
                                connector_key="connector-uuid-2",
                                connector_uuid="connector-uuid-2",
                                connector_position=2,
                                connector_client=SmappeeDeviceHandle(
                                    serial="STATION001",
                                    smart_device_uuid="connector-uuid-2",
                                    smart_device_id="connector-device-2",
                                    service_location_id=12345,
                                    connector_number=2,
                                ),
                            ),
                        },
                    )
                },
            )
        },
        mqtt={12345: MagicMock()},
    )

    # Configure coordinator data
    coordinator.data = IntegrationData(
        station=StationState(
            mqtt_connected=True,
            available=False,
            led_brightness=50,
            capacity_protection_active=False,
            capacity_maximum_power_kw=5.1,
            grid_power_total=1000,
            pv_power_total=2000,
            house_consumption_power=500,
            last_mqtt_rx=1634567890,
        ),
        connectors={
            "connector-uuid-1": ConnectorState(
                connector_number=1,
                available=True,
                session_state="AVAILABLE",
                power_total=0,
            ),
            "connector-uuid-2": ConnectorState(
                connector_number=2,
                available=True,
                session_state="CHARGING",
                power_total=7200,
            ),
        },
    )

    return runtime


@pytest.fixture
def mock_config_entry(mock_runtime_data):
    """Create mock config entry with runtime data."""
    entry = make_config_entry(runtime_data=mock_runtime_data)
    entry.data = {
        "username": "test_user",
        "password": "test_password",
        "client_id": "client123",
        "client_secret": "secret456",
        "access_token": "token789",
        "refresh_token": "refresh123",
    }
    entry.options = {
        "client_id": "client123",
        "client_secret": "secret456",
    }
    entry.entry_id = "entry_id_123"
    entry.title = "Smappee EV — test_user"
    entry.domain = "smappee_ev"

    # Add state attribute
    state = MagicMock()
    state.name = "loaded"
    entry.state = state

    return entry


async def test_submeter_measurements_in_site_diagnostics(hass, mock_config_entry):
    """Include CT paths from a site without relying on the charger's filtered specs."""
    topic = "servicelocation/private-location/power"
    power = {
        "protocol": "MQTT",
        "name": topic,
        "userName": "private-user",
        "password": "private-password",
        "aspectPaths": [
            {"path": f"$.channelData[{index}]", "multiplier": 1, "label": phase}
            for index, phase in zip((9, 11, 13), ("PHASEA", "PHASEB", "PHASEC"), strict=True)
        ],
    }
    pump = {
        "type": "APPLIANCE",
        "category": "HEATING",
        "name": "private-name",
        "appliance": {"type": "HEAT_PUMP", "uuid": "private-appliance", "id": 98765},
        "id": "private-id",
        "uuid": "private-meter",
        "updateChannels": {
            "activePower": power,
            "meterReadings": {
                **power,
                "aspectPaths": [{"path": "$.exportActiveEnergyData[3]", "multiplier": -1}],
            },
        },
        "actuals": [
            {
                "updateChannels": {
                    "current": {**power, "aspectPaths": [{"path": "$.currentData[3]"}]}
                }
            }
        ],
    }
    site = mock_config_entry.runtime_data.sites[12345]
    site.highlevel_configs = {
        12345: {
            "measurements": [{"type": "GRID"}, pump, {"type": "STORAGE"}, {"type": "PRODUCTION"}]
        },
        98765: {"measurements": [{"type": "APPLIANCE", "category": "car charger"}]},
    }
    original = json.dumps(site.highlevel_configs)
    diagnostics = await async_get_config_entry_diagnostics(hass, mock_config_entry)
    assert diagnostics["sites_detail"][0]["unmapped_measurements"]["count"] == 0
    info = diagnostics["sites_detail"][0]["submeters"]
    assert info["available"] is True
    assert info["count"] == 1
    (meter,) = info["measurements"]
    assert meter["measurement_index"] == 2
    assert meter["type"] == "APPLIANCE"
    assert meter["appliance_type"] == "HEAT_PUMP"
    assert meter["category"] == "HEATING"
    assert meter["name_present"] is True
    assert meter["identifier_fields_present"] == ["uuid", "appliance_uuid", "id", "appliance_id"]
    assert meter["channels"]["activePower"] == {
        "topic": _diagnostic_topic(topic),
        "aspect_paths": power["aspectPaths"],
    }
    assert meter["channels"]["meterReadings"]["aspect_paths"][0]["multiplier"] == -1
    assert meter["actuals"][0]["channels"]["current"]["aspect_paths"] == [
        {"path": "$.currentData[3]"}
    ]
    assert "private-" not in json.dumps(diagnostics)
    assert "98765" not in json.dumps(info)
    assert json.dumps(site.highlevel_configs) == original


def test_unmapped_measurements_filter_untrusted_fields_and_handle_missing_config():
    """A missing Dashboard cache differs from a cache with no extra meters."""
    assert _meter_diagnostics({})["unmapped_measurements"] == {
        "available": False,
        "count": 0,
        "measurements": [],
    }
    assert (
        _meter_diagnostics({1: {"measurements": []}})["unmapped_measurements"]["available"] is True
    )
    row = {
        "type": "APPLIANCE",
        "category": "private location",
        "appliance": None,
        "actuals": [None, {"updateChannels": "private"}],
        "updateChannels": {
            "private": {},
            "current": {"protocol": "HTTP", "name": "private"},
            "activePower": {
                "protocol": "MQTT",
                "name": "servicelocation/abc/private",
                "aspectPaths": [
                    None,
                    {"path": "$.private[0]"},
                    {"path": "$.activePowerData[1]", "multiplier": "private", "label": "private"},
                ],
            },
            "meterReadings": {"protocol": "MQTT", "name": "private", "aspectPaths": None},
        },
    }
    info = _meter_diagnostics(
        {1: {"measurements": [None, row]}, 2: {"measurements": [{"type": "OTHER"}]}, 3: {}}
    )["unmapped_measurements"]
    assert info["count"] == 2
    first, second = info["measurements"]
    assert first["location_alias"] != second["location_alias"]
    assert first["category"] is None
    assert set(first["channels"]) == {"activePower", "meterReadings"}
    assert first["channels"]["activePower"]["aspect_paths"] == [{"path": "$.activePowerData[1]"}]
    assert first["channels"]["meterReadings"]["aspect_paths"] == []
    assert "private" not in json.dumps(info)


class TestDiagnostics:
    """Test the diagnostics functions."""

    @pytest.mark.asyncio
    async def test_async_get_config_entry_diagnostics(
        self, hass, mock_config_entry, mock_integration
    ):
        """Test diagnostics data is properly generated and sensitive data is redacted."""
        with patch("homeassistant.loader.async_get_integration", return_value=mock_integration):
            diagnostics = await async_get_config_entry_diagnostics(hass, mock_config_entry)

        # Verify structure
        assert "sites" in diagnostics
        assert "config_entry_data" in diagnostics
        assert "options" in diagnostics
        assert "meta" in diagnostics
        assert "sites_detail" in diagnostics
        assert "stations" in diagnostics
        assert "connectors" in diagnostics
        assert "summary" in diagnostics
        assert "dashboard" in diagnostics

        # Check sites list
        assert diagnostics["sites"] == ["site_1"]

        # Verify sensitive data is redacted
        for key in REDACT_KEYS:
            if key in mock_config_entry.data:
                assert diagnostics["config_entry_data"][key] != mock_config_entry.data[key]
                assert "**REDACTED**" in diagnostics["config_entry_data"][key]

            if key in mock_config_entry.options:
                assert diagnostics["options"][key] != mock_config_entry.options[key]
                assert "**REDACTED**" in diagnostics["options"][key]

        # Check meta
        assert diagnostics["meta"]["entry_id"] == "entry_id_123"
        assert diagnostics["meta"]["title"] == "Smappee EV — **REDACTED**"
        assert diagnostics["meta"]["state"] == "loaded"
        assert diagnostics["meta"]["domain"] == "smappee_ev"
        assert diagnostics["meta"]["service_locations_total"] == 1
        assert diagnostics["meta"]["stations_total"] == 1
        assert diagnostics["meta"]["connectors_total"] == 2
        assert diagnostics["meta"]["connector_states_total"] == 2
        # In the test, the version_manifest is None because we're mocking the loader.async_get_integration call
        # but not actually returning the version in the diagnostics test
        assert "version_manifest" in diagnostics["meta"]
        assert diagnostics["summary"]["service_location_ids_count"] == 1
        assert diagnostics["summary"]["carcharger_clients_count"] == 2
        assert diagnostics["dashboard"]["configured"] is False

        # Check site details
        assert len(diagnostics["sites_detail"]) == 1
        site_detail = diagnostics["sites_detail"][0]
        assert site_detail["site_alias"] == "site_1"
        # Raw numeric service-location id must never appear verbatim (#251 follow-up).
        assert site_detail["service_location_id"] == "1***"
        assert site_detail["name_present"] is True
        assert site_detail["uuid"] == "test***"
        assert site_detail["serial"] == "SERI***"
        assert site_detail["station_count"] == 1
        assert site_detail["connector_count"] == 2
        assert site_detail["mqtt_configured"] is True
        assert site_detail["mqtt_connected_any"] is True
        assert site_detail["mqtt"]["configured"] is True

        # Check stations
        assert len(diagnostics["stations"]) == 1
        station = diagnostics["stations"][0]
        assert station["station_uuid"] == "stat***"
        assert station["station_handle"]["serial_id"] == "STAT***"
        assert station["available"] is False
        assert station["led_brightness"] == 50
        assert station["capacity_protection_active"] is False
        assert station["capacity_maximum_power_kw"] == 5.1
        assert station["grid_power_total"] == 1000
        assert station["pv_power_total"] == 2000
        assert station["house_consumption_power"] == 500
        assert station["mqtt_connected"] is True
        assert station["connector_client_count"] == 2
        assert station["connector_state_count"] == 2
        # A plain MagicMock coordinator (no real _highlevel_configs/connector_clients)
        # must degrade to safe defaults instead of raising.
        assert station["power_mapping"]["available"] is True
        assert station["power_mapping"]["mapping_cache_state"] == "not_initialized"
        assert station["power_mapping"]["measurements"] == []

        # Check connectors
        assert len(diagnostics["connectors"]) == 2

        # At least one connector should be in charging state
        charging_connectors = [
            c for c in diagnostics["connectors"] if c["session_state"] == "CHARGING"
        ]
        assert len(charging_connectors) >= 1
        charging = charging_connectors[0]
        assert charging["connector_uuid"] == "conn***"
        assert charging["has_state"] is True
        assert charging["power_total"] == 7200

        # At least one connector should be available
        available_connectors = [
            c for c in diagnostics["connectors"] if c["session_state"] == "AVAILABLE"
        ]
        assert len(available_connectors) >= 1
        available = available_connectors[0]
        assert available["power_total"] == 0

        # Privacy: the raw numeric service-location id must never leak (#251 follow-up).
        serialized = json.dumps(diagnostics, sort_keys=True)
        assert "12345" not in serialized

    @pytest.mark.asyncio
    async def test_diagnostics_with_empty_runtime(self, hass):
        """Test diagnostics with empty or missing runtime data."""
        entry = make_config_entry(runtime_data=None)
        entry.data = {"username": "test_user"}
        entry.options = {}
        entry.entry_id = "entry_id_123"
        entry.title = "Smappee EV — test_user"
        entry.domain = "smappee_ev"

        # Add state attribute
        state = MagicMock()
        state.name = "loaded"
        entry.state = state

        with patch(
            "custom_components.smappee_ev.diagnostics.async_get_integration",
            side_effect=Exception("Test error"),
        ):
            diagnostics = await async_get_config_entry_diagnostics(hass, entry)

        # Verify it handles missing runtime data gracefully
        assert diagnostics["sites"] == []
        assert len(diagnostics["sites_detail"]) == 0
        assert len(diagnostics["stations"]) == 0
        assert len(diagnostics["connectors"]) == 0
        assert diagnostics["meta"]["stations_total"] == 0
        assert diagnostics["meta"]["connectors_total"] == 0
        assert diagnostics["summary"]["service_location_ids_count"] == 0
        assert diagnostics["meta"]["version_manifest"] is None

    @pytest.mark.asyncio
    async def test_diagnostics_with_partial_data(self, hass, mock_runtime_data):
        """Test diagnostics with partial station/connector data."""
        entry = make_config_entry()

        # Create runtime with incomplete data
        runtime = mock_runtime_data
        # Remove coordinator data
        station = runtime.sites[12345].stations["station-uuid-1"]
        station.station_coordinator.data = None

        entry.runtime_data = runtime
        entry.data = {"username": "test_user"}
        entry.options = {}
        entry.entry_id = "entry_id_123"
        entry.title = "Smappee EV — test_user"
        entry.domain = "smappee_ev"
        entry.state = None  # Test with missing state

        diagnostics = await async_get_config_entry_diagnostics(hass, entry)

        # Should keep topology details even when coordinator data is missing.
        assert len(diagnostics["stations"]) == 1
        assert len(diagnostics["connectors"]) == 2
        assert diagnostics["meta"]["stations_total"] == 1
        assert diagnostics["meta"]["connectors_total"] == 2
        assert diagnostics["meta"]["connector_states_total"] == 0
        assert diagnostics["meta"]["state"] is None

    @pytest.mark.asyncio
    async def test_diagnostics_never_leaks_sensitive_entry_or_runtime_values(self, hass):
        """Catch regressions where diagnostics expose credentials, serials, or UUIDs."""
        secrets = {
            "username": "USER_SECRET_ALPHA_1234",
            "password": "PASS_SECRET_BRAVO_5678",
            "dashboard_refresh_token": "REFRESH_SECRET_CHARLIE_9012",
            "site_serial_number": "SERIAL_SECRET_DELTA_3456",
            "serviceLocationUuid": "SITE_UUID_SECRET_ECHO_7890",
            "station_uuid": "STATION_UUID_SECRET_FOXTROT_2468",
            "connector_uuid": "CONNECTOR_UUID_SECRET_GOLF_1357",
        }

        station_client = SimpleNamespace(
            service_location_id=12345,
            serial=secrets["site_serial_number"],
            serial_id=secrets["site_serial_number"],
            charging_station_serial=secrets["site_serial_number"],
            smart_device_uuid=secrets["station_uuid"],
            smart_device_id=None,
            dashboard_device_id=None,
            connector_number=None,
            is_station=True,
        )
        connector_client = SimpleNamespace(
            service_location_id=12345,
            serial=secrets["site_serial_number"],
            serial_id=None,
            charging_station_serial=secrets["site_serial_number"],
            smart_device_uuid=secrets["connector_uuid"],
            smart_device_id=None,
            dashboard_device_id=None,
            connector_number=1,
            is_station=False,
        )
        coordinator = SimpleNamespace(
            data=IntegrationData(
                station=StationState(mqtt_connected=True),
                connectors={
                    secrets["connector_uuid"]: ConnectorState(
                        connector_number=1,
                        dashboard_device_uuid=secrets["connector_uuid"],
                    )
                },
            )
        )
        mqtt_client = SimpleNamespace(
            _slu=secrets["serviceLocationUuid"],
            _slu_id=12345,
            _client_id=secrets["username"],
            _serial=secrets["site_serial_number"],
            _slus=(secrets["serviceLocationUuid"],),
            _mqtt_specs=(
                SimpleNamespace(
                    service_location_id=12345,
                    role="grid",
                    metric="activePower",
                    topic=f"servicelocation/{secrets['serviceLocationUuid']}/power",
                    username=secrets["username"],
                    password=secrets["password"],
                    aspect_paths=[
                        f"station/{secrets['station_uuid']}",
                        {"connector": f"device/{secrets['connector_uuid']}"},
                    ],
                ),
            ),
        )
        runtime = make_runtime_data(
            api=SimpleNamespace(
                username=secrets["username"],
                password=secrets["password"],
                refresh_token=secrets["dashboard_refresh_token"],
                _token="ACCESS_SECRET_HOTEL_8642",  # noqa: S106 - fake diagnostics token
                _token_expires_at_ms=123,
            ),
            sites={
                12345: make_site_runtime(
                    site_location_id=12345,
                    site_name="Sensitive Site",
                    site_uuid=secrets["serviceLocationUuid"],
                    gateway_serial=secrets["site_serial_number"],
                    stations={
                        secrets["station_uuid"]: make_station_runtime(
                            site_location_id=12345,
                            control_location_id=12345,
                            station_uuid=secrets["station_uuid"],
                            serial=secrets["site_serial_number"],
                            coordinator=coordinator,
                            station_client=station_client,
                            connectors={
                                secrets["connector_uuid"]: make_connector_runtime(
                                    connector_key=secrets["connector_uuid"],
                                    connector_uuid=secrets["connector_uuid"],
                                    connector_position=1,
                                    connector_client=connector_client,
                                )
                            },
                        )
                    },
                )
            },
            mqtt={12345: mqtt_client},
        )
        entry = make_config_entry(runtime_data=runtime)
        entry.data = {
            "username": secrets["username"],
            "password": secrets["password"],
            "dashboard_refresh_token": secrets["dashboard_refresh_token"],
            "site_serial_number": secrets["site_serial_number"],
            "serviceLocationUuid": secrets["serviceLocationUuid"],
            "station_uuid": secrets["station_uuid"],
            "connector_uuid": secrets["connector_uuid"],
        }
        entry.options = {
            "refresh_token": "OPTIONS_REFRESH_SECRET_INDIA_9753",
            "smart_device_uuid": secrets["connector_uuid"],
        }
        entry.entry_id = "entry_id_123"
        entry.title = f"Smappee EV — {secrets['username']}"
        entry.domain = "smappee_ev"
        entry.state = None

        diagnostics = await async_get_config_entry_diagnostics(hass, entry)

        serialized = json.dumps(diagnostics, sort_keys=True)
        for secret in (*secrets.values(), "OPTIONS_REFRESH_SECRET_INDIA_9753"):
            assert secret not in serialized
        assert diagnostics["config_entry_data"]["username"] == "**REDACTED**"
        assert diagnostics["config_entry_data"]["site_serial_number"] == "**REDACTED**"
        assert diagnostics["options"]["smart_device_uuid"] == "**REDACTED**"
        assert diagnostics["meta"]["title"] == "Smappee EV — **REDACTED**"
        assert diagnostics["sites_detail"][0]["uuid"] == "SITE***"
        assert diagnostics["sites_detail"][0]["serial"] == "SERI***"
        assert diagnostics["stations"][0]["station_uuid"] == "STAT***"
        assert diagnostics["connectors"][0]["connector_uuid"] == "CONN***"
        spec = diagnostics["sites_detail"][0]["mqtt"]["specs"][0]
        assert spec["username_present"] is True
        assert spec["password_present"] is True
        assert spec["aspect_paths"] == [
            "station/**REDACTED**",
            {"connector": "device/**REDACTED**"},
        ]

    @pytest.mark.asyncio
    async def test_diagnostics_redacts_multi_site_runtime(self, hass):
        """Keep redaction intact for multi-site runtimes."""
        site_a_uuid = "SITE_A_UUID_SECRET_1111"
        site_b_uuid = "SITE_B_UUID_SECRET_2222"
        station_a_uuid = "STATION_A_UUID_SECRET_3333"
        station_b_uuid = "STATION_B_UUID_SECRET_4444"
        connector_a_uuid = "CONNECTOR_A_UUID_SECRET_5555"
        connector_b_uuid = "CONNECTOR_B_UUID_SECRET_6666"
        serial_a = "SERIAL_A_SECRET_7777"
        serial_b = "SERIAL_B_SECRET_8888"

        def _site_runtime(
            *,
            service_location_id: int,
            site_uuid: str,
            station_uuid: str,
            connector_uuid: str,
            serial: str,
        ):
            station_client = SimpleNamespace(
                service_location_id=service_location_id,
                serial=serial,
                serial_id=serial,
                charging_station_serial=serial,
                smart_device_uuid=station_uuid,
                smart_device_id=f"STATION_DEVICE_{service_location_id}",
                dashboard_device_id=f"STATION_DASH_{service_location_id}",
                connector_number=None,
                is_station=True,
            )
            connector_client = SimpleNamespace(
                service_location_id=service_location_id,
                serial=serial,
                serial_id=serial,
                charging_station_serial=serial,
                smart_device_uuid=connector_uuid,
                smart_device_id=f"CONNECTOR_DEVICE_{service_location_id}",
                dashboard_device_id=f"CONNECTOR_DASH_{service_location_id}",
                connector_number=1,
                is_station=False,
            )
            coordinator = SimpleNamespace(
                data=IntegrationData(
                    station=StationState(mqtt_connected=True),
                    connectors={
                        connector_uuid: ConnectorState(
                            connector_number=1,
                            dashboard_device_id=f"CONNECTOR_DASH_{service_location_id}",
                            dashboard_device_uuid=connector_uuid,
                        )
                    },
                )
            )
            return make_site_runtime(
                site_location_id=service_location_id,
                site_uuid=site_uuid,
                gateway_serial=serial,
                stations={
                    station_uuid: make_station_runtime(
                        site_location_id=service_location_id,
                        control_location_id=service_location_id,
                        station_uuid=station_uuid,
                        serial=serial,
                        coordinator=coordinator,
                        station_client=station_client,
                        connectors={
                            connector_uuid: make_connector_runtime(
                                connector_key=connector_uuid,
                                connector_uuid=connector_uuid,
                                connector_position=1,
                                connector_client=connector_client,
                            )
                        },
                    )
                },
            )

        mqtt_a = SimpleNamespace(
            _slu=site_a_uuid,
            _slu_id=11111,
            _client_id="CLIENT_A_SECRET_9999",
            _serial=serial_a,
            _slus=(site_a_uuid,),
            _mqtt_specs=(),
        )
        mqtt_b = SimpleNamespace(
            _slu=site_b_uuid,
            _slu_id=22222,
            _client_id="CLIENT_B_SECRET_0000",
            _serial=serial_b,
            _slus=(site_b_uuid,),
            _mqtt_specs=(),
        )
        runtime = make_runtime_data(
            sites={
                11111: _site_runtime(
                    service_location_id=11111,
                    site_uuid=site_a_uuid,
                    station_uuid=station_a_uuid,
                    connector_uuid=connector_a_uuid,
                    serial=serial_a,
                ),
                22222: _site_runtime(
                    service_location_id=22222,
                    site_uuid=site_b_uuid,
                    station_uuid=station_b_uuid,
                    connector_uuid=connector_b_uuid,
                    serial=serial_b,
                ),
            },
            mqtt={11111: mqtt_a, 22222: mqtt_b},
        )
        entry = make_config_entry(runtime_data=runtime)
        entry.data = {"username": "USER_MULTI_SECRET_1234"}
        entry.options = {}
        entry.title = "Smappee EV"

        diagnostics = await async_get_config_entry_diagnostics(hass, entry)

        assert diagnostics["summary"]["service_location_ids_count"] == 2
        assert diagnostics["meta"]["mqtt_clients_total"] == 2
        assert [site["mqtt_configured"] for site in diagnostics["sites_detail"]] == [True, True]
        serialized = json.dumps(diagnostics, sort_keys=True)
        for secret in (
            site_a_uuid,
            site_b_uuid,
            station_a_uuid,
            station_b_uuid,
            connector_a_uuid,
            connector_b_uuid,
            serial_a,
            serial_b,
            "CLIENT_A_SECRET_9999",
            "CLIENT_B_SECRET_0000",
        ):
            assert secret not in serialized

    @pytest.mark.asyncio
    async def test_diagnostics_redacts_dataclass_runtime(self, hass):
        """Diagnostics should read and redact typed runtime containers."""
        site_uuid = "SITE_DATACLASS_SECRET_1111"
        station_uuid = "STATION_DATACLASS_SECRET_2222"
        connector_uuid = "CONNECTOR_DATACLASS_SECRET_3333"
        serial = "SERIAL_DATACLASS_SECRET_4444"
        connector_client = SimpleNamespace(
            service_location_id=44444,
            serial=serial,
            serial_id=serial,
            charging_station_serial=serial,
            smart_device_uuid=connector_uuid,
            smart_device_id="CONNECTOR_DEVICE_DATACLASS_SECRET_5555",
            dashboard_device_id="CONNECTOR_DASH_DATACLASS_SECRET_6666",
            connector_number=1,
            is_station=False,
        )
        station_client = SimpleNamespace(
            service_location_id=44444,
            serial=serial,
            serial_id=serial,
            charging_station_serial=serial,
            smart_device_uuid=station_uuid,
            smart_device_id="STATION_DEVICE_DATACLASS_SECRET_7777",
            dashboard_device_id="STATION_DASH_DATACLASS_SECRET_8888",
            connector_number=None,
            is_station=True,
        )
        coordinator = SimpleNamespace(
            data=IntegrationData(
                station=StationState(mqtt_connected=True),
                connectors={
                    connector_uuid: ConnectorState(
                        connector_number=1,
                        dashboard_device_id="CONNECTOR_DASH_DATACLASS_SECRET_6666",
                        dashboard_device_uuid=connector_uuid,
                    )
                },
            )
        )
        mqtt_client = SimpleNamespace(
            _slu=site_uuid,
            _slu_id=44444,
            _client_id="CLIENT_DATACLASS_SECRET_9999",
            _serial=serial,
            _slus=(site_uuid,),
            _mqtt_specs=(),
        )
        runtime = make_runtime_data(
            api=None,
            mqtt={44444: mqtt_client},
            sites={
                44444: make_site_runtime(
                    site_location_id=44444,
                    site_name="Dataclass Site",
                    site_function_type="SERVICELOCATION",
                    site_uuid=site_uuid,
                    gateway_serial=serial,
                    gateway_type="Infinity",
                    measurement_location_ids=[44444],
                    mqtt_clients=mqtt_client,
                    stations={
                        station_uuid: make_station_runtime(
                            site_location_id=44444,
                            control_location_id=44445,
                            station_uuid=station_uuid,
                            serial=serial,
                            station_client=station_client,
                            coordinator=coordinator,
                            connectors={
                                connector_uuid: make_connector_runtime(
                                    connector_key=connector_uuid,
                                    connector_uuid=connector_uuid,
                                    connector_position=1,
                                    connector_client=connector_client,
                                )
                            },
                        )
                    },
                )
            },
        )
        entry = make_config_entry(runtime_data=runtime)
        entry.data = {}
        entry.options = {}
        entry.title = "Smappee EV"

        diagnostics = await async_get_config_entry_diagnostics(hass, entry)

        assert diagnostics["meta"]["service_locations_total"] == 1
        assert diagnostics["meta"]["stations_total"] == 1
        assert diagnostics["meta"]["connectors_total"] == 1
        assert diagnostics["sites_detail"][0]["uuid"] == "SITE***"
        assert diagnostics["sites_detail"][0]["serial"] == "SERI***"
        assert diagnostics["stations"][0]["station_uuid"] == "STAT***"
        assert diagnostics["connectors"][0]["connector_uuid"] == "CONN***"
        serialized = json.dumps(diagnostics, sort_keys=True)
        for secret in (
            site_uuid,
            station_uuid,
            connector_uuid,
            serial,
            "CLIENT_DATACLASS_SECRET_9999",
            "CONNECTOR_DASH_DATACLASS_SECRET_6666",
        ):
            assert secret not in serialized


class _FakePowerCoord:
    """Minimal double exposing the *real* PowerMixin resolver methods.

    Reusing the production ``_resolve_highlevel_measurement`` implementation
    (instead of re-mocking its behaviour) keeps this regression test honest:
    it fails if that resolver logic itself ever changes in a way that would
    affect diagnostics output.
    """

    _connector_position_from_measurement = staticmethod(
        PowerMixin._connector_position_from_measurement
    )
    _explicit_position_from_measurement = staticmethod(
        PowerMixin._explicit_position_from_measurement
    )
    _name_trailing_position_from_measurement = staticmethod(
        PowerMixin._name_trailing_position_from_measurement
    )
    _normalize_device_name = staticmethod(PowerMixin._normalize_device_name)
    _resolve_highlevel_measurement = PowerMixin._resolve_highlevel_measurement
    _connector_uuid_by_measurement_name = PowerMixin._connector_uuid_by_measurement_name

    def __init__(self, connector_clients, highlevel_configs, power_index_maps_by_topic, data=None):
        self.connector_clients = connector_clients
        self._highlevel_configs = highlevel_configs
        self._power_index_maps_by_topic = power_index_maps_by_topic
        self.data = data


def test_power_mapping_info_uses_shared_car_charger_classification():
    """Discovery, diagnostics and live power mapping must classify identically."""
    connector_clients = {"connector-uuid-1": SimpleNamespace(connector_number=1)}
    measurement = {
        "type": "APPLIANCE",
        "category": "ELECTRICITY",
        "name": "Wallbox",
        "appliance": {"type": "CAR_CHARGER", "uuid": "connector-uuid-1"},
    }
    coord = _FakePowerCoord(
        connector_clients=connector_clients,
        highlevel_configs={12345: {"measurements": [measurement]}},
        power_index_maps_by_topic=None,
    )

    info = _power_mapping_info(coord)

    assert info["available"] is True
    assert info["mapping_cache_state"] == "not_initialized"
    assert info["known_connector_count"] == 1
    assert info["known_connectors"] == [
        {"alias": "connector_1", "connector_number": 1, "connector_uuid": "conn***"}
    ]
    assert info["car_charger_measurement_count"] == 1

    (meas_out,) = info["measurements"]
    assert meas_out["discovery_classification"] == "car_charger"
    assert meas_out["power_classification"] == "car_charger"
    assert meas_out["would_enter_power_car_branch"] is True
    assert meas_out["resolved"] is True
    assert meas_out["resolved_connector"] == "connector_1"
    assert meas_out["resolution_method"] == "identifier"
    # Identifier match resolves before name-matching ever runs.
    assert meas_out["name_match_evaluated"] is False
    assert meas_out["name_present"] is True
    assert meas_out["measurement_keys"] == ["appliance", "category", "name", "type"]
    assert meas_out["appliance_keys"] == ["type", "uuid"]

    # Privacy: no raw name, uuid, or free-text identifier ever leaks.
    serialized = json.dumps(info, sort_keys=True)
    assert "Wallbox" not in serialized
    assert "connector-uuid-1" not in serialized


def test_power_mapping_info_mapping_cache_tri_state():
    """`mapping_cache_state` must distinguish not-yet-built from built-but-empty."""
    assert _power_mapping_info(None) == {"available": False}

    not_initialized = _FakePowerCoord({}, {}, None)
    assert _power_mapping_info(not_initialized)["mapping_cache_state"] == "not_initialized"

    empty = _FakePowerCoord({}, {}, {})
    empty_info = _power_mapping_info(empty)
    assert empty_info["mapping_cache_state"] == "empty"
    assert empty_info["car_mapping_count"] == 0

    mapped = _FakePowerCoord(
        connector_clients={"connector-uuid-1": SimpleNamespace(connector_number=1)},
        highlevel_configs={},
        power_index_maps_by_topic={
            "servicelocation/SITE_UUID_123456/power": {
                "grid": {"power": [0], "current": [], "cons": [], "energy": []},
                "pv": {"power": [], "current": [], "cons": [], "energy": []},
                "cars": {"connector-uuid-1": {"position": 1, "serial": None}},
            }
        },
    )
    mapped_info = _power_mapping_info(mapped)
    assert mapped_info["mapping_cache_state"] == "mapped"
    assert mapped_info["car_mapping_count"] == 1
    (topic,) = mapped_info["topics"]
    assert topic["grid_present"] is True
    assert topic["pv_present"] is False
    assert topic["car_mapping_count"] == 1
    assert topic["mapped_connectors"] == ["connector_1"]


def test_power_mapping_info_surfaces_real_251_unresolved_and_name_match_cases():
    """Regression test for the ACTUAL #251 bug reporter's multi-connector setup.

    No identifiers, no recognizable position, and (before any Dashboard
    device-name merge) no name match either -> diagnostics must show
    `resolution_method: "unresolved"` for both, matching the observed
    `car_mapping_count: 0` / `topics: []`. Once connector Dashboard device
    names are known, the same shared resolver (reused by both the live power
    map and diagnostics) surfaces `resolution_method: "unique_dashboard_name"`
    instead - never a diverging outcome.
    """
    connector_clients = {
        "connector-uuid-1": SimpleNamespace(connector_number=1),
        "connector-uuid-2": SimpleNamespace(connector_number=2),
    }
    measurements = [
        {"type": "APPLIANCE", "category": "CAR_CHARGER", "name": "Garage Charger"},
        {"type": "APPLIANCE", "category": "CAR_CHARGER", "name": "Driveway Charger"},
    ]

    unresolved_coord = _FakePowerCoord(
        connector_clients=connector_clients,
        highlevel_configs={129827: {"measurements": measurements}},
        power_index_maps_by_topic=None,
        data=SimpleNamespace(
            connectors={
                "connector-uuid-1": SimpleNamespace(dashboard_device_name=None),
                "connector-uuid-2": SimpleNamespace(dashboard_device_name=None),
            }
        ),
    )
    unresolved_info = _power_mapping_info(unresolved_coord)
    assert unresolved_info["car_charger_measurement_count"] == 2
    assert unresolved_info["mapping_cache_state"] == "not_initialized"
    for meas_out in unresolved_info["measurements"]:
        assert meas_out["resolved"] is False
        assert meas_out["resolution_method"] == "unresolved"
        assert meas_out["name_match_count"] == 0
        # Name-matching *did* run (and found zero matches) - distinguishes
        # this from a resolution method that never reaches name-matching.
        assert meas_out["name_match_evaluated"] is True

    resolved_coord = _FakePowerCoord(
        connector_clients=connector_clients,
        highlevel_configs={129827: {"measurements": measurements}},
        power_index_maps_by_topic=None,
        data=SimpleNamespace(
            connectors={
                "connector-uuid-1": SimpleNamespace(dashboard_device_name="Garage Charger"),
                "connector-uuid-2": SimpleNamespace(dashboard_device_name="Driveway Charger"),
            }
        ),
    )
    resolved_info = _power_mapping_info(resolved_coord)
    resolved_by_alias = {m["resolved_connector"]: m for m in resolved_info["measurements"]}
    assert resolved_by_alias["connector_1"]["resolution_method"] == "unique_dashboard_name"
    assert resolved_by_alias["connector_2"]["resolution_method"] == "unique_dashboard_name"
    assert resolved_by_alias["connector_1"]["name_match_evaluated"] is True
    assert resolved_by_alias["connector_2"]["name_match_evaluated"] is True

    # Privacy: raw device names never leak, only shape/keys/method metadata.
    serialized = json.dumps(resolved_info, sort_keys=True)
    assert "Garage Charger" not in serialized
    assert "Driveway Charger" not in serialized


def test_mqtt_routing_info_exposes_duplicate_partial_and_replaced_setups():
    """Routing diagnostics must make the multi-location coordinator split visible."""
    current_a = MagicMock()
    current_b = MagicMock()
    replaced_a = MagicMock()
    current_site = MagicMock()
    replaced_site = MagicMock()
    site = SimpleNamespace(
        site_coordinator=current_site,
        stations={
            "station-secret-a": SimpleNamespace(station_coordinator=current_a),
            "station-secret-b": SimpleNamespace(station_coordinator=current_b),
        },
    )
    topic = "servicelocation/PRIVATE-TOPIC-UUID/power"
    active_partial = MqttRoutingDiagnostics(
        site_location_id=12345,
        control_location_ids=(12345,),
        site_coordinator_id=id(current_site),
        station_coordinator_ids={"station-secret-a": id(current_a)},
        configured_routes={
            topic: [MqttRouteDiagnosticTarget("station", id(current_a), "station-secret-a")]
        },
        client_count=1,
        started=True,
        messages_received=12,
        routed_messages=10,
        heartbeat_messages=2,
        target_deliveries=10,
        messages_received_by_topic={topic: 10},
    )
    discarded_full = MqttRoutingDiagnostics(
        site_location_id=12345,
        control_location_ids=(12345, 12346),
        site_coordinator_id=id(replaced_site),
        station_coordinator_ids={
            "station-secret-a": id(replaced_a),
            "station-secret-b": id(current_b),
        },
        configured_routes={
            topic: [
                MqttRouteDiagnosticTarget("station", id(replaced_a), "station-secret-a"),
                MqttRouteDiagnosticTarget("station", id(current_b), "station-secret-b"),
            ]
        },
        client_count=2,
        started=False,
    )

    info = _mqtt_routing_info([active_partial, discarded_full], site)

    assert info["setup_count"] == 2
    assert info["started_setup_count"] == 1
    assert info["duplicate_setup_detected"] is True
    first, second = info["setups"]
    assert first["missing_runtime_station_count"] == 1
    assert first["runtime_stations"] == [
        {
            "station_alias": "station_1",
            "captured_by_setup": True,
            "coordinator_status": "current",
        },
        {
            "station_alias": "station_2",
            "captured_by_setup": False,
            "coordinator_status": "not_captured",
        },
    ]
    assert first["traffic"]["messages_received"] == 12
    assert first["configured_routes"][0]["messages_received"] == 10
    assert second["orphaned_station_target_count"] == 1
    assert second["site_coordinator_in_final_runtime"] is False
    targets = second["configured_routes"][0]["targets"]
    assert [target["runtime_status"] for target in targets] == ["replaced", "current"]

    serialized = json.dumps(info, sort_keys=True)
    assert "station-secret-a" not in serialized
    assert "station-secret-b" not in serialized
    assert "PRIVATE-TOPIC-UUID" not in serialized


@pytest.mark.asyncio
async def test_diagnostics_expose_station_connectivity_evidence_without_identifiers(
    hass, mock_config_entry, mock_runtime_data, mock_integration
):
    """#339: a diagnostics export must show what can tell an offline station apart.

    It needs per-connector connection status and telemetry age, the clocks that
    separate our MQTT link from charger telemetry, and the status-like fields
    Smappee sends in its Dashboard payloads, without leaking identifiers.
    """
    now = datetime.now(UTC)
    bucket = mock_runtime_data.sites[12345].stations["station-uuid-1"]
    coordinator = bucket.station_coordinator
    coordinator.mqtt_transport_connected = True
    coordinator.monitoring_only = False
    coordinator.last_valid_charger_telemetry_rx = now - timedelta(minutes=40)
    coordinator.last_heartbeat_rx = now - timedelta(seconds=30)
    coordinator._smartdevice_poll_interval = MagicMock(return_value=timedelta(minutes=5))
    coordinator.last_connector_rx = {"connector-uuid-1": now - timedelta(minutes=40)}
    coordinator.last_smartdevice_payloads = {
        "connector-uuid-1": {
            "id": "connector-device-1",
            "uuid": "connector-uuid-1",
            "name": "Parking spot of Jane",
            "properties": [
                {"spec": {"name": "chargingState"}, "value": "AVAILABLE"},
                {"spec": {"name": "percentageLimit"}, "value": 100},
            ],
        }
    }
    station = coordinator.data.station
    station.dashboard_charging_station_details = {
        "serialNumber": "STATION001",
        "available": True,
        "connectionState": "OFFLINE since reboot of STATION001",
        "phaseType": "THREE_PHASE",
        "allowedPhaseTypes": ["SINGLE_PHASE", "THREE_PHASE"],
        "userConfiguredChargingPhases": {"supported": False, "name": "Private phase label"},
        "modules": [
            {
                "smartDevice": {
                    "id": "connector-device-1",
                    "carCharger": {
                        "connectionStatus": "DISCONNECTED",
                        "phases": 3,
                        "status": {"current": "ERROR", "stoppedByCloud": False},
                        "chargingStateUpdateChannel": {
                            "password": "short-secret",
                            "name": "servicelocation/test-uuid/etc/carcharger/state",
                        },
                    },
                }
            }
        ],
    }
    connector = coordinator.data.connectors["connector-uuid-1"]
    connector.connection_status = "CONNECTED"
    connector.configuration_errors = ["ERROR3"]

    with patch("homeassistant.loader.async_get_integration", return_value=mock_integration):
        diagnostics = await async_get_config_entry_diagnostics(hass, mock_config_entry)

    (station_out,) = diagnostics["stations"]
    connectivity = station_out["connectivity"]
    assert connectivity["mqtt_transport_connected"] is True
    assert connectivity["heartbeat_age_s"] == pytest.approx(30, abs=5)
    assert connectivity["charger_telemetry_age_s"] == pytest.approx(2400, abs=5)
    assert connectivity["rest_poll_interval_s"] == 300
    assert connectivity["dashboard_refresh_interval_s"] == 1800
    assert connectivity["dashboard_refresh_after_write_delay_s"] == 120
    assert station_out["station_alias"] == "station_1"
    assert station_out["modules"]["items"][0]["smartDevice"]["identifier_fields_present"] == ["id"]
    assert station_out["led_routing"]["registered_led_count"] == len(bucket.led_devices)
    assert station_out["led_routing"]["led_uuid_count"] == sum(
        bool(led.led_device_uuid) for led in bucket.led_devices.values()
    )
    assert station_out["phase_fields_omitted"] == {}
    assert station_out["phase_settings"] == {
        "phaseType": "THREE_PHASE",
        "allowedPhaseTypes": ["SINGLE_PHASE", "THREE_PHASE"],
        "userConfiguredChargingPhases": {"supported": False},
        "modules[0].smartDevice.carCharger.phases": 3,
    }
    assert "short-secret" not in json.dumps(station_out)
    assert "Private phase label" not in json.dumps(station_out)

    details = station_out["dashboard_details"]
    status_fields = details["status_fields"]
    # The Dashboard and MQTT may disagree; both must be visible to compare them.
    assert status_fields["modules[0].smartDevice.carCharger.connectionStatus"] == "DISCONNECTED"
    assert status_fields["modules[0].smartDevice.carCharger.status.current"] == "ERROR"
    assert status_fields["connectionState"] == "OFFLINE since reboot of **REDACTED**"
    assert "modules[].smartDevice.id" in details["key_paths"]
    assert not any(path.endswith(("serialNumber", ".id", ".name")) for path in status_fields)

    connector_out = next(c for c in diagnostics["connectors"] if c["connector_number"] == 1)
    assert connector_out["connection_status"] == "CONNECTED"
    assert connector_out["configuration_errors"] == ["ERROR3"]
    assert connector_out["telemetry_age_s"] == pytest.approx(2400, abs=5)
    # Correlates the connector with its MQTT topics in mqtt_routing.
    assert connector_out["mqtt_device_alias"] in _diagnostic_topic(
        "servicelocation/test-uuid/etc/carcharger/acchargingcontroller/v1/devices/"
        "connector-uuid-1/state"
    )
    payload = connector_out["smartdevice_payload"]
    assert payload["status_fields"] == {"properties.chargingState": "AVAILABLE"}
    assert "properties.percentageLimit" in payload["key_paths"]

    serialized = json.dumps(diagnostics, default=str)
    for secret in ("STATION001", "connector-device-1", "Jane", "test-uuid/"):
        assert secret not in serialized


def test_payload_schema_masks_identifiers_the_redaction_does_not_know():
    """Unknown serials, card numbers, UUIDs and e-mail addresses never leave as schema."""
    details = {
        "6230000001": {"connectionState": "ONLINE"},
        "status": {
            "message": "Card 04512345 rejected for jane@example.com",
            "lastContact": "2026-11-28T10:15:00+00:00",
            "rfid": "AB12CD34",
            "badgeOwner": "Jane",
            "current": "CHARGING",
            "errorCode": 42,
        },
        "devices": {"00000000-0000-4000-8000-000000000002": {"state": "OK"}},
        "KNOWN-SECRET": {"available": True},
    }

    info = _payload_schema_info(details, ["KNOWN-SECRET"])

    assert info["status_fields"] == {
        "**REDACTED**.connectionState": "ONLINE",
        "status.message": "Card **REDACTED** rejected for **REDACTED**",
        "status.lastContact": "2026-11-28T10:15:00+00:00",
        "status.current": "CHARGING",
        "status.errorCode": 42,
        "devices.**REDACTED**.state": "OK",
        "**REDACTED**.available": True,
    }
    serialized = json.dumps(info)
    for secret in (
        "6230000001",
        "04512345",
        "jane@example.com",
        "AB12CD34",
        "Jane",
        "00000000-0000",
        "KNOWN-SECRET",
    ):
        assert secret not in serialized
    assert "status.rfid" in info["key_paths"]
