"""Cross-platform writes and error reporting at the Dashboard boundary."""

import asyncio
import traceback
from unittest.mock import AsyncMock, MagicMock

from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.smappee_ev import number, switch
from custom_components.smappee_ev.api.dashboard_client import SmappeeDashboardClient
from custom_components.smappee_ev.api.device_handle import SmappeeDeviceHandle
from tests.factories import (
    make_config_entry,
    make_connector_runtime,
    make_runtime_data,
    make_site_runtime,
    make_station_coordinator,
    make_station_runtime,
)
from tests.test_capacity_protection import _only, _switch


def dashboard():
    return SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token="mock",  # noqa: S106 - synthetic Dashboard credentials
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )


async def test_switch_keeps_extra_precision_in_http_payload(hass):
    client = dashboard()
    client._request = AsyncMock(side_effect=[{"active": True, "capacityMaximumPower": 5.06}, True])
    toggle = await _switch(hass, client, active=True)
    await toggle.async_turn_off()
    assert client._request.call_args.args[0] == "PUT"
    payload = client._request.call_args.kwargs["json"]
    assert payload["capacityMaximumPower"] == 5.06
    assert payload["active"] is False
    assert toggle.coordinator.data.station.capacity_maximum_power_kw == 5.06


async def offline_controls(hass, client):
    api = SmappeeDeviceHandle("1234567890", "station", "id", 1, is_station=True)
    api.dashboard_client = client
    coord = make_station_coordinator(station_client=api)
    coord.dashboard_client = client
    bucket = make_station_runtime(
        station_client=api,
        coordinator=coord,
        connectors={"port": make_connector_runtime(connector_key="port")},
    )
    entry = make_config_entry(
        runtime_data=make_runtime_data(sites={1: make_site_runtime(stations={"station": bucket})})
    )
    entities = []
    for platform in (number, switch):
        await platform.async_setup_entry(hass, entry, lambda items, _: entities.extend(items))
    return _only(entities, switch.SmappeeOfflineChargingSwitch), _only(
        entities, number.SmappeeOfflineFailsafeCurrentNumber
    )


@pytest.mark.parametrize("number_first", [True, False])
async def test_concurrent_offline_writes(hass, number_first):
    settings = {"enabled": True, "failSafe": 6}

    async def request(method, path, **kwargs):
        if method == "GET":
            before = settings.copy()
            await asyncio.sleep(0)
            return {"offlineCharging": before}
        assert method == "PATCH"
        await asyncio.sleep(0)
        settings.update(kwargs["json"]["offlineCharging"])
        return True

    client = dashboard()
    client._request = request
    toggle, limit = await offline_controls(hass, client)
    actions = [limit.async_set_native_value(10), toggle.async_turn_off()]
    await asyncio.gather(*(actions if number_first else reversed(actions)))
    assert settings == {"enabled": False, "failSafe": 10}
    assert toggle.is_on is False
    assert limit.native_value == 10


async def test_station_serial_not_in_failure_logs_or_ui(hass, caplog):
    client = dashboard()
    client.async_get_charging_station_details = AsyncMock(
        return_value={"offlineCharging": {"enabled": True, "failSafe": 6}}
    )
    client._request = AsyncMock(side_effect=RuntimeError("Session is closed for 1234567890"))
    toggle, _ = await offline_controls(hass, client)
    with pytest.raises(HomeAssistantError) as caught:
        await toggle.async_turn_off()
    assert "offline charging failed" in caplog.text
    assert "1234567890" not in caplog.text
    assert "1234567890" not in "".join(traceback.format_exception(caught.value))
    assert "1234567890" not in str(caught.value.translation_placeholders)
    handle = toggle.api_client
    for action in (handle.set_available, handle.set_cable_locked, handle.restart_charging_station):
        with pytest.raises(RuntimeError, match="failed") as caught:
            await action()
        assert "1234567890" not in str(caught.value)
