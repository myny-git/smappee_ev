"""Unit tests for `device_handle.SmappeeDeviceHandle` dashboard-only behavior."""

from __future__ import annotations

import asyncio
import logging
from typing import Any
from unittest.mock import AsyncMock

from aiohttp import ClientError
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
import pytest

from custom_components.smappee_ev.api.device_handle import SmappeeDeviceHandle
from custom_components.smappee_ev.api.errors import SmappeeAuthenticationError, SmappeeProtocolError


class RecordingDashboard:
    """Dashboard test double that records public API calls."""

    def __init__(self, *, success: bool = True) -> None:
        self.success = success
        self.calls: list[tuple[str, tuple[Any, ...]]] = []
        self.smart_devices: list[dict[str, Any]] = []
        self.recent_sessions: list[dict[str, Any]] = []

    async def _record(self, name: str, *args: Any) -> bool:
        self.calls.append((name, args))
        return self.success

    async def async_set_charging_mode(
        self, service_location_id: int, device_id: str, mode: str
    ) -> bool:
        return await self._record("async_set_charging_mode", service_location_id, device_id, mode)

    async def async_start_charging(
        self, service_location_id: int, device_id: str, percentage: int = 100
    ) -> bool:
        return await self._record(
            "async_start_charging", service_location_id, device_id, percentage
        )

    async def async_pause_charging(self, service_location_id: int, device_id: str) -> bool:
        return await self._record("async_pause_charging", service_location_id, device_id)

    async def async_stop_charging(self, service_location_id: int, device_id: str) -> bool:
        return await self._record("async_stop_charging", service_location_id, device_id)

    async def async_set_led_brightness(
        self, service_location_id: int, device_id: str, brightness: int
    ) -> bool:
        return await self._record(
            "async_set_led_brightness", service_location_id, device_id, brightness
        )

    async def async_set_min_surpluspct(
        self, service_location_id: int, device_id: str, min_surpluspct: int
    ) -> bool:
        return await self._record(
            "async_set_min_surpluspct", service_location_id, device_id, min_surpluspct
        )

    async def async_set_connector_max_current(
        self, service_location_id: int, device_id: str, max_current_a: int
    ) -> bool:
        return await self._record(
            "async_set_connector_max_current", service_location_id, device_id, max_current_a
        )

    async def async_set_percentage_limit(
        self, service_location_id: int, device_id: str, percentage: int
    ) -> bool:
        return await self._record(
            "async_set_percentage_limit", service_location_id, device_id, percentage
        )

    async def async_set_charger_availability(self, serial: str, available: bool) -> bool:
        return await self._record("async_set_charger_availability", serial, available)

    async def async_set_cable_lock(self, serial: str, locked: bool) -> bool:
        return await self._record("async_set_cable_lock", serial, locked)

    async def async_restart_charging_station(self, serial: str) -> bool:
        return await self._record("async_restart_charging_station", serial)

    async def async_set_offline_charging(
        self, serial: str, enabled: bool, failsafe_amps: int
    ) -> bool:
        return await self._record("async_set_offline_charging", serial, enabled, failsafe_amps)

    async def async_get_smart_devices(self, service_location_id: int) -> list[dict[str, Any]]:
        self.calls.append(("async_get_smart_devices", (service_location_id,)))
        return self.smart_devices

    async def async_get_recent_sessions(self, serial: str) -> list[dict[str, Any]]:
        self.calls.append(("async_get_recent_sessions", (serial,)))
        return self.recent_sessions


def make_client(
    *,
    serial: str = "SERIAL",
    station_serial: str | None = None,
    uuid: str = "DEVUUID",
    dev_id: str = "1",
    loc: int = 100,
    connector: int | None = 1,
    is_station: bool = False,
    dashboard: RecordingDashboard | None = None,
    dashboard_device_id: str | None = "DASHBOARD_DEVICE",
) -> SmappeeDeviceHandle:
    client = SmappeeDeviceHandle(
        serial=serial,
        smart_device_uuid=uuid,
        smart_device_id=dev_id,
        service_location_id=loc,
        connector_number=connector,
        is_station=is_station,
        charging_station_serial=station_serial,
    )
    client.dashboard_client = dashboard
    client.dashboard_device_id = dashboard_device_id if dashboard else None
    return client


def test_serial_id_and_dashboard_configured_variants():
    client = make_client(serial="SERIAL123")

    assert client.serial_id == "SERIAL123"
    assert client._dashboard_configured() is False

    client.dashboard_client = object()
    assert client._dashboard_configured() is True

    dashboard = RecordingDashboard()
    dashboard.refresh_token = None
    dashboard._token = None
    client.dashboard_client = dashboard
    assert client._dashboard_configured() is False

    dashboard._token = "access-token"  # noqa: S105 - fake test token
    assert client._dashboard_configured() is True


@pytest.mark.asyncio
async def test_recent_sessions_use_dashboard_station_serial():
    dashboard = RecordingDashboard()
    dashboard.recent_sessions = [{"energy": 7.2}]
    client = make_client(
        serial="CONNECTSERIAL",
        station_serial="STATIONSERIAL",
        dashboard=dashboard,
    )

    sessions = await client.async_get_recent_sessions()

    assert sessions == [{"energy": 7.2}]
    assert dashboard.calls == [("async_get_recent_sessions", ("STATIONSERIAL",))]


@pytest.mark.asyncio
async def test_recent_sessions_return_empty_without_dashboard():
    client = make_client(station_serial="STATIONSERIAL")

    assert await client.async_get_recent_sessions() == []


@pytest.mark.asyncio
async def test_recent_sessions_propagates_dashboard_errors_and_cancelled_error():
    dashboard = RecordingDashboard()
    client = make_client(serial="SERIAL", dashboard=dashboard)
    dashboard.async_get_recent_sessions = AsyncMock(side_effect=TimeoutError("slow"))

    with pytest.raises(RuntimeError, match="recent sessions fetch failed"):
        await client.async_get_recent_sessions()

    dashboard.async_get_recent_sessions = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await client.async_get_recent_sessions()


@pytest.mark.asyncio
async def test_smartdevices_use_dashboard_and_single_lookup():
    dashboard = RecordingDashboard()
    dashboard.smart_devices = [
        {"id": "OTHER", "uuid": "OTHER_UUID"},
        {"id": "DEVICE_ID", "uuid": "DEVICE_UUID"},
    ]
    client = make_client(loc=500, dashboard=dashboard)

    devices = await client.async_get_smartdevices()
    device = await client.async_get_smartdevice("DEVICE_UUID")

    assert devices == dashboard.smart_devices
    assert device == {"id": "DEVICE_ID", "uuid": "DEVICE_UUID"}
    assert dashboard.calls == [
        ("async_get_smart_devices", (500,)),
        ("async_get_smart_devices", (500,)),
    ]


@pytest.mark.asyncio
async def test_smartdevices_return_none_without_dashboard():
    client = make_client()

    assert await client.async_get_smartdevices() is None
    assert await client.async_get_smartdevice("DEVICE_ID") is None


@pytest.mark.asyncio
async def test_smartdevices_return_none_for_errors_and_bad_shapes():
    dashboard = RecordingDashboard()
    dashboard.async_get_smart_devices = AsyncMock(side_effect=[RuntimeError("down"), {"bad": True}])
    client = make_client(dashboard=dashboard)

    assert await client.async_get_smartdevices() is None
    assert await client.async_get_smartdevices() is None


@pytest.mark.asyncio
async def test_smartdevices_propagates_cancelled_error():
    dashboard = RecordingDashboard()
    dashboard.async_get_smart_devices = AsyncMock(side_effect=asyncio.CancelledError)
    client = make_client(dashboard=dashboard)

    with pytest.raises(asyncio.CancelledError):
        await client.async_get_smartdevices()


@pytest.mark.asyncio
async def test_dashboard_authentication_errors_are_never_wrapped_or_converted_to_none():
    dashboard = RecordingDashboard()
    client = make_client(dashboard=dashboard)
    auth_error = SmappeeAuthenticationError("reauth required")

    dashboard.async_get_smart_devices = AsyncMock(side_effect=auth_error)
    with pytest.raises(ConfigEntryAuthFailed, match="reauth required"):
        await client.async_get_smartdevices()

    dashboard.async_set_charging_mode = AsyncMock(side_effect=auth_error)
    with pytest.raises(ConfigEntryAuthFailed, match="reauth required"):
        await client.set_charging_mode("SMART")

    dashboard.async_set_charger_availability = AsyncMock(side_effect=auth_error)
    with pytest.raises(ConfigEntryAuthFailed, match="reauth required"):
        await client.set_available()

    dashboard.async_set_cable_lock = AsyncMock(side_effect=auth_error)
    with pytest.raises(ConfigEntryAuthFailed, match="reauth required"):
        await client.set_cable_locked()

    dashboard.async_restart_charging_station = AsyncMock(side_effect=auth_error)
    with pytest.raises(ConfigEntryAuthFailed, match="reauth required"):
        await client.restart_charging_station()

    dashboard.async_set_offline_charging = AsyncMock(side_effect=auth_error)
    with pytest.raises(ConfigEntryAuthFailed, match="reauth required"):
        await client.set_offline_charging_config(True, 6)

    dashboard.async_get_recent_sessions = AsyncMock(side_effect=auth_error)
    with pytest.raises(ConfigEntryAuthFailed, match="reauth required"):
        await client.async_get_recent_sessions()


@pytest.mark.asyncio
async def test_dashboard_action_error_paths_and_missing_methods():
    dashboard = RecordingDashboard()
    client = make_client(dashboard=dashboard)

    dashboard.async_set_charging_mode = None
    with pytest.raises(RuntimeError, match="is not available"):
        await client.set_charging_mode("SMART")

    dashboard.async_set_charging_mode = AsyncMock(side_effect=ClientError("offline"))
    with pytest.raises(RuntimeError, match="Dashboard device action .* failed"):
        await client.set_charging_mode("SMART")

    dashboard.async_set_charger_availability = AsyncMock(return_value=False)
    with pytest.raises(RuntimeError, match="returned no success"):
        await client.set_available()

    dashboard.async_restart_charging_station = AsyncMock(side_effect=ClientError("offline"))
    with pytest.raises(RuntimeError, match="restart failed"):
        await client.restart_charging_station()


@pytest.mark.asyncio
async def test_set_charging_mode_dashboard_only():
    dashboard = RecordingDashboard()
    client = make_client(loc=200001, dashboard=dashboard)

    assert await client.set_charging_mode("SMART") is True
    assert await client.set_charging_mode("STANDARD") is True
    assert await client.set_charging_mode("SOLAR") is True
    assert await client.set_charging_mode("NORMAL") is False

    assert dashboard.calls == [
        ("async_set_charging_mode", (200001, "DASHBOARD_DEVICE", "SMART")),
        ("async_set_charging_mode", (200001, "DASHBOARD_DEVICE", "STANDARD")),
        ("async_set_charging_mode", (200001, "DASHBOARD_DEVICE", "SOLAR")),
    ]


@pytest.mark.asyncio
async def test_set_charging_mode_requires_dashboard():
    client = make_client()

    with pytest.raises(RuntimeError, match="Dashboard API is not configured"):
        await client.set_charging_mode("SMART")


@pytest.mark.asyncio
async def test_dashboard_action_requires_device_id():
    client = make_client(dashboard=RecordingDashboard(), dashboard_device_id=None)

    with pytest.raises(RuntimeError, match="Dashboard device id not available"):
        await client.set_charging_mode("SMART")


@pytest.mark.asyncio
async def test_dashboard_action_false_result_raises():
    client = make_client(dashboard=RecordingDashboard(success=False))

    with pytest.raises(RuntimeError, match="returned no success"):
        await client.set_charging_mode("SMART")


@pytest.mark.asyncio
async def test_dashboard_action_propagates_cancelled_error():
    dashboard = RecordingDashboard()
    dashboard.async_set_charging_mode = AsyncMock(side_effect=asyncio.CancelledError)
    client = make_client(dashboard=dashboard)

    with pytest.raises(asyncio.CancelledError):
        await client.set_charging_mode("SMART")


@pytest.mark.asyncio
async def test_station_level_dashboard_action_error_paths():
    dashboard = RecordingDashboard()
    client = make_client(station_serial="STATION", dashboard=dashboard)

    dashboard.async_set_charger_availability = None
    with pytest.raises(RuntimeError, match="availability action is not available"):
        await client.set_available()

    dashboard.async_set_charger_availability = AsyncMock(side_effect=TimeoutError("timeout"))
    with pytest.raises(RuntimeError, match="availability failed"):
        await client.set_unavailable()

    dashboard.async_set_cable_lock = None
    with pytest.raises(RuntimeError, match="cable lock action is not available"):
        await client.set_cable_locked()

    dashboard.async_set_cable_lock = AsyncMock(side_effect=TimeoutError("timeout"))
    with pytest.raises(RuntimeError, match="cable lock failed"):
        await client.set_cable_unlocked()

    dashboard.async_restart_charging_station = None
    with pytest.raises(RuntimeError, match="restart action is not available"):
        await client.restart_charging_station()

    dashboard.async_restart_charging_station = AsyncMock(return_value=False)
    with pytest.raises(RuntimeError, match="restart returned no success"):
        await client.restart_charging_station()


@pytest.mark.asyncio
async def test_station_level_dashboard_actions_use_serial_fallback_and_propagate_cancelled():
    dashboard = RecordingDashboard()
    client = make_client(serial="CONNECTSERIAL", station_serial=None, dashboard=dashboard)

    await client.set_available()
    await client.restart_charging_station()

    assert dashboard.calls == [
        ("async_set_charger_availability", ("CONNECTSERIAL", True)),
        ("async_restart_charging_station", ("CONNECTSERIAL",)),
    ]

    dashboard.async_set_charger_availability = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await client.set_unavailable()

    dashboard.async_restart_charging_station = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await client.restart_charging_station()


@pytest.mark.asyncio
async def test_offline_charging_error_paths():
    client = make_client()
    with pytest.raises(RuntimeError, match="not configured"):
        await client.set_offline_charging_config(True, 6)

    dashboard = RecordingDashboard()
    client = make_client(station_serial="STATION", dashboard=dashboard)
    dashboard.async_set_offline_charging = None
    with pytest.raises(RuntimeError, match="offline charging action is not available"):
        await client.set_offline_charging_config(True, 6)

    dashboard.async_set_offline_charging = AsyncMock(side_effect=ValueError("bad"))
    with pytest.raises(RuntimeError, match="offline charging failed"):
        await client.set_offline_charging_config(True, 6)

    dashboard.async_set_offline_charging = AsyncMock(return_value=False)
    with pytest.raises(RuntimeError, match="offline charging returned no success"):
        await client.set_offline_charging_config(True, 6)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("details", "expected"),
    [
        ({"offlineCharging": {"enabled": False, "failSafe": 9}}, (False, 9)),
        ({"offlineCharging": {"enabled": True, "failSafe": 6.0}}, (True, 6)),
        (None, None),
        ({}, None),
        ({"offlineCharging": {"enabled": "yes", "failSafe": 9}}, None),
        ({"offlineCharging": {"enabled": True, "failSafe": True}}, None),
        ({"offlineCharging": {"enabled": True}}, None),
    ],
)
async def test_offline_charging_config_is_read_exactly_or_refused(details, expected):
    """A toggle sends both fields back, so a malformed answer must never become a guess."""
    dashboard = RecordingDashboard()
    dashboard.async_get_charging_station_details = AsyncMock(return_value=details)
    client = make_client(station_serial="STATION", dashboard=dashboard)

    if expected is None:
        with pytest.raises(SmappeeProtocolError, match="did not report the offline charging"):
            await client.get_offline_charging_config()
    else:
        assert await client.get_offline_charging_config() == expected
    dashboard.async_get_charging_station_details.assert_awaited_once_with("STATION")


@pytest.mark.asyncio
async def test_offline_charging_config_read_is_blocked_in_mqtt_only_mode():
    """The read only serves a write, so MQTT-only mode refuses it without a cloud call."""
    dashboard = RecordingDashboard()
    dashboard.monitoring_only = True
    dashboard.async_get_charging_station_details = AsyncMock()
    client = make_client(station_serial="STATION", dashboard=dashboard)

    with pytest.raises(HomeAssistantError):
        await client.get_offline_charging_config()
    dashboard.async_get_charging_station_details.assert_not_awaited()


@pytest.mark.asyncio
async def test_offline_charging_uses_serial_fallback_and_propagates_cancelled():
    dashboard = RecordingDashboard()
    client = make_client(serial="CONNECTSERIAL", station_serial=None, dashboard=dashboard)

    await client.set_offline_charging_config(True, 6)

    assert dashboard.calls == [
        ("async_set_offline_charging", ("CONNECTSERIAL", True, 6)),
    ]

    dashboard.async_set_offline_charging = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await client.set_offline_charging_config(True, 6)


@pytest.mark.asyncio
async def test_start_charging_sends_start_action():
    dashboard = RecordingDashboard()
    client = make_client(dashboard=dashboard)

    await client.start_charging()

    assert dashboard.calls == [("async_start_charging", (100, "DASHBOARD_DEVICE", 100))]


@pytest.mark.asyncio
async def test_start_charging_keeps_the_configured_percentage():
    """Starting must not raise the connector to its maximum current."""
    dashboard = RecordingDashboard()
    client = make_client(dashboard=dashboard)

    await client.start_charging(0)

    assert dashboard.calls == [("async_start_charging", (100, "DASHBOARD_DEVICE", 0))]


@pytest.mark.parametrize(
    ("percentage", "expected"),
    [(-5, 0), (0, 0), (42, 42), (100, 100), (140, 100)],
)
@pytest.mark.asyncio
async def test_start_charging_clamps_percentage(percentage, expected):
    dashboard = RecordingDashboard()
    client = make_client(dashboard=dashboard)

    await client.start_charging(percentage)

    assert dashboard.calls == [("async_start_charging", (100, "DASHBOARD_DEVICE", expected))]


@pytest.mark.asyncio
async def test_set_percentage_limit_and_current_use_dashboard():
    dashboard = RecordingDashboard()
    client = make_client(dashboard=dashboard)

    current, pct = await client.set_percentage_limit(50, min_current=6, max_current=32)
    current_from_amps, pct_from_amps = await client.set_current(16.5, min_current=6, max_current=32)

    assert (current, pct) == (19, 50)
    assert (current_from_amps, pct_from_amps) == (16.4, 40)
    assert dashboard.calls == [
        ("async_set_percentage_limit", (100, "DASHBOARD_DEVICE", 50)),
        ("async_set_percentage_limit", (100, "DASHBOARD_DEVICE", 40)),
    ]


@pytest.mark.asyncio
async def test_set_current_degenerate_range_uses_full_percentage():
    dashboard = RecordingDashboard()
    client = make_client(dashboard=dashboard)

    assert await client.set_current(12, min_current=10, max_current=10) == (10, 100)

    assert dashboard.calls == [
        ("async_set_percentage_limit", (100, "DASHBOARD_DEVICE", 100)),
    ]


@pytest.mark.asyncio
async def test_set_percentage_limit_bounds_and_degenerate_range():
    dashboard = RecordingDashboard()
    client = make_client(dashboard=dashboard)

    assert await client.set_percentage_limit(-10, min_current=6, max_current=32) == (6, 0)
    assert await client.set_percentage_limit(120, min_current=6, max_current=32) == (32, 100)
    assert await client.set_percentage_limit(80, min_current=16, max_current=10) == (16, 80)


@pytest.mark.asyncio
async def test_pause_stop_brightness_and_surplus_use_dashboard(caplog):
    caplog.set_level(logging.DEBUG, logger=SmappeeDeviceHandle.__module__)
    dashboard = RecordingDashboard()
    client = make_client(dashboard=dashboard)

    await client.pause_charging()
    await client.stop_charging()
    await client.set_brightness(42)
    await client.set_min_surpluspct(17)
    await client.set_connector_max_current(16)

    writes = [
        r
        for r in caplog.records
        if r.name == SmappeeDeviceHandle.__module__ and "set successfully" in r.message
    ]
    assert [r.levelno for r in writes] == [logging.DEBUG] * 3
    assert dashboard.calls == [
        ("async_pause_charging", (100, "DASHBOARD_DEVICE")),
        ("async_stop_charging", (100, "DASHBOARD_DEVICE")),
        ("async_set_led_brightness", (100, "DASHBOARD_DEVICE", 42)),
        ("async_set_min_surpluspct", (100, "DASHBOARD_DEVICE", 17)),
        ("async_set_connector_max_current", (100, "DASHBOARD_DEVICE", 16)),
    ]


@pytest.mark.asyncio
async def test_availability_uses_dashboard_v11_station_serial():
    dashboard = RecordingDashboard()
    client = make_client(
        serial="CONNECTSERIAL",
        station_serial="STATIONSERIAL",
        dashboard=dashboard,
    )

    await client.set_available()
    await client.set_unavailable()

    assert dashboard.calls == [
        ("async_set_charger_availability", ("STATIONSERIAL", True)),
        ("async_set_charger_availability", ("STATIONSERIAL", False)),
    ]


@pytest.mark.asyncio
async def test_availability_requires_dashboard():
    client = make_client()

    with pytest.raises(RuntimeError, match="charger availability"):
        await client.set_available()


@pytest.mark.asyncio
async def test_cable_lock_uses_dashboard_v11_station_serial():
    dashboard = RecordingDashboard()
    client = make_client(
        serial="CONNECTSERIAL",
        station_serial="STATIONSERIAL",
        dashboard=dashboard,
    )

    await client.set_cable_locked()
    await client.set_cable_unlocked()

    assert dashboard.calls == [
        ("async_set_cable_lock", ("STATIONSERIAL", True)),
        ("async_set_cable_lock", ("STATIONSERIAL", False)),
    ]


@pytest.mark.asyncio
async def test_cable_lock_requires_dashboard():
    client = make_client()

    with pytest.raises(RuntimeError, match="cable lock"):
        await client.set_cable_locked()


@pytest.mark.asyncio
async def test_restart_charging_station_uses_dashboard_v11_station_serial():
    dashboard = RecordingDashboard()
    client = make_client(
        serial="CONNECTSERIAL",
        station_serial="STATIONSERIAL",
        dashboard=dashboard,
    )

    await client.restart_charging_station()

    assert dashboard.calls == [
        ("async_restart_charging_station", ("STATIONSERIAL",)),
    ]


@pytest.mark.asyncio
async def test_restart_charging_station_requires_dashboard():
    client = make_client()

    with pytest.raises(RuntimeError, match="charging station restart"):
        await client.restart_charging_station()


@pytest.mark.asyncio
async def test_offline_charging_uses_dashboard_v11_station_serial():
    dashboard = RecordingDashboard()
    client = make_client(
        serial="CONNECTSERIAL",
        station_serial="STATIONSERIAL",
        dashboard=dashboard,
    )

    await client.set_offline_charging_config(True, 6)

    assert dashboard.calls == [
        ("async_set_offline_charging", ("STATIONSERIAL", True, 6)),
    ]


@pytest.mark.asyncio
async def test_offline_charging_requires_dashboard():
    client = make_client()

    with pytest.raises(RuntimeError, match="offline charging"):
        await client.set_offline_charging_config(True, 6)
