"""Tests for the #287 smart-charging schedule set/clear actions.

Payload shapes mirror the Smappee app 1.86.0 decompile
(LoadManagementModel / LoadManagementScheduleModel): the app PUTs the whole
model back, so writes must read-modify-write and preserve unknown fields.
"""

from __future__ import annotations

import copy
from datetime import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from homeassistant.exceptions import ServiceValidationError
import probatio as vol
import pytest

from custom_components.smappee_ev import services
from custom_components.smappee_ev.api.dashboard_client import SmappeeDashboardClient
from custom_components.smappee_ev.api.device_handle import (
    SmappeeDeviceHandle,
    SmappeeScheduleError,
    apply_smart_charging_schedule,
    disable_smart_charging_schedule,
    normalize_schedule_days,
)


def _payload() -> dict:
    return {
        "active": False,
        "optimizationStrategy": "SCHEDULES_FIRST_THEN_EXCESS",
        "minimumProductionPercentage": 25,
        "schedulesForOptimizationStrategy": [{"strategy": "EXCESS_ONLY", "future": [1]}],
        "unknownTopLevel": {"keep": True},
        "schedules": [
            {
                "id": "sched-1",
                "active": True,
                "upcoming": True,
                "dayTypes": ["MONDAY"],
                "hours": 6,
                "minutes": 45,
                "operatingWindow": {
                    "from": {"hours": 22, "minutes": 0},
                    "to": {"hours": 6, "minutes": 45},
                },
                "optimisationTarget": "RANGE",
                "minimumDrivingRange": 200.0,
                "maximumAdditionalRange": 350.0,
                "minimumAdditionalKwh": None,
                "minimumTargetSoC": None,
                "unknownScheduleField": "keep-me",
            },
            {"id": "sched-2", "active": False, "dayTypes": ["SATURDAY"], "hours": 9, "minutes": 0},
            "not-a-schedule",
        ],
    }


def test_apply_updates_targeted_schedule_and_preserves_everything_else():
    payload = _payload()
    original = copy.deepcopy(payload)

    result = apply_smart_charging_schedule(
        payload,
        departure_hours=7,
        departure_minutes=30,
        days=["WEEKDAY"],
        target_type="SOC",
        target_value=80,
        schedule_id="sched-1",
    )

    assert payload == original  # input untouched
    assert result["active"] is True
    assert result["unknownTopLevel"] == {"keep": True}
    assert (
        result["schedulesForOptimizationStrategy"] == original["schedulesForOptimizationStrategy"]
    )
    entry = result["schedules"][0]
    assert entry["dayTypes"] == ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY"]
    assert (entry["hours"], entry["minutes"]) == (7, 30)
    assert entry["optimisationTarget"] == "SOC"
    assert entry["minimumTargetSoC"] == 80
    # Stale target cleared; untargeted fields preserved exactly.
    assert entry["minimumDrivingRange"] is None
    assert entry["minimumAdditionalKwh"] is None
    assert entry["maximumAdditionalRange"] == 350.0
    assert entry["operatingWindow"] == original["schedules"][0]["operatingWindow"]
    assert entry["upcoming"] is True
    assert entry["unknownScheduleField"] == "keep-me"
    # Other schedules round-trip untouched, including non-dict entries.
    assert result["schedules"][1] == original["schedules"][1]
    assert result["schedules"][2] == "not-a-schedule"


def test_apply_creates_schedule_when_none_exists():
    result = apply_smart_charging_schedule(
        {"active": False, "schedules": []},
        departure_hours=8,
        departure_minutes=0,
        days=["saturday", "WEEKEND"],
        target_type="KWH",
        target_value=20.5,
    )
    assert result["active"] is True
    (entry,) = result["schedules"]
    assert entry["id"] is None
    assert entry["active"] is True
    assert entry["dayTypes"] == ["SATURDAY", "SUNDAY"]
    assert entry["optimisationTarget"] == "KWH"
    assert entry["minimumAdditionalKwh"] == 20.5
    assert entry["minimumTargetSoC"] is None
    assert entry["minimumDrivingRange"] is None


def test_apply_updates_only_schedule_without_id():
    payload = _payload()
    payload["schedules"] = payload["schedules"][:1]
    result = apply_smart_charging_schedule(
        payload, departure_hours=7, departure_minutes=0, days=["MONDAY"]
    )
    assert result["schedules"][0]["id"] == "sched-1"
    assert result["schedules"][0]["optimisationTarget"] == "NONE"


def test_apply_refuses_ambiguous_or_unknown_schedule():
    with pytest.raises(SmappeeScheduleError) as err:
        apply_smart_charging_schedule(
            _payload(), departure_hours=7, departure_minutes=0, days=["MONDAY"]
        )
    assert err.value.translation_key == "ambiguous_schedule"

    with pytest.raises(SmappeeScheduleError) as err:
        apply_smart_charging_schedule(
            _payload(),
            departure_hours=7,
            departure_minutes=0,
            days=["MONDAY"],
            schedule_id="missing",
        )
    assert err.value.translation_key == "schedule_not_found"


@pytest.mark.parametrize("payload", [None, [], {}, {"schedules": None}, {"schedules": "nope"}])
def test_apply_refuses_unreadable_current_state(payload):
    with pytest.raises(SmappeeScheduleError) as err:
        apply_smart_charging_schedule(
            payload, departure_hours=7, departure_minutes=0, days=["MONDAY"]
        )
    assert err.value.translation_key == "load_management_unavailable"


@pytest.mark.parametrize(
    ("kwargs", "key"),
    [
        ({"days": []}, "schedule_days_required"),
        ({"days": "MONDAY"}, "schedule_days_required"),
        ({"days": ["FUNDAY"]}, "schedule_day_invalid"),
        ({"departure_hours": 24}, "schedule_departure_invalid"),
        ({"departure_minutes": 60}, "schedule_departure_invalid"),
        ({"target_type": "MINIMUM_COST"}, "schedule_target_invalid"),
        ({"target_type": "SOC"}, "schedule_target_value_required"),
        ({"target_type": "NONE", "target_value": 80}, "schedule_target_value_not_allowed"),
        ({"target_type": "SOC", "target_value": 0}, "schedule_target_value_invalid"),
        ({"target_type": "SOC", "target_value": 101}, "schedule_target_value_invalid"),
        ({"target_type": "SOC", "target_value": 80.5}, "schedule_target_value_invalid"),
        ({"target_type": "RANGE", "target_value": -5}, "schedule_target_value_invalid"),
        ({"target_type": "KWH", "target_value": float("nan")}, "schedule_target_value_invalid"),
        ({"target_type": "KWH", "target_value": True}, "schedule_target_value_required"),
    ],
)
def test_apply_validation_errors(kwargs, key):
    call = {"departure_hours": 7, "departure_minutes": 30, "days": ["MONDAY"]}
    call.update(kwargs)
    with pytest.raises(SmappeeScheduleError) as err:
        apply_smart_charging_schedule(_payload(), **call)
    assert err.value.translation_key == key


def test_normalize_schedule_days_dedupes_and_expands():
    assert normalize_schedule_days(["weekend", "MONDAY", "sunday"]) == [
        "SATURDAY",
        "SUNDAY",
        "MONDAY",
    ]


def test_disable_targets_schedule_and_preserves_rest():
    payload = _payload()
    result = disable_smart_charging_schedule(payload, schedule_id="sched-1")
    assert result["schedules"][0]["active"] is False
    assert result["schedules"][0]["unknownScheduleField"] == "keep-me"
    assert result["schedules"][1] == payload["schedules"][1]
    assert result["active"] is False  # top-level flag untouched
    assert payload["schedules"][0]["active"] is True


def test_disable_validation_errors():
    with pytest.raises(SmappeeScheduleError) as err:
        disable_smart_charging_schedule(_payload())
    assert err.value.translation_key == "ambiguous_schedule"
    with pytest.raises(SmappeeScheduleError) as err:
        disable_smart_charging_schedule({"schedules": []})
    assert err.value.translation_key == "schedule_not_found"
    with pytest.raises(SmappeeScheduleError) as err:
        disable_smart_charging_schedule(None)
    assert err.value.translation_key == "load_management_unavailable"


def _handle(dashboard) -> SmappeeDeviceHandle:
    handle = SmappeeDeviceHandle(
        "SERIAL",
        "uuid-1",
        "device-1",
        12345,
        connector_number=1,
        charging_station_serial="SERIAL",
    )
    handle.dashboard_client = dashboard
    handle.dashboard_device_id = "device-1"
    return handle


@pytest.mark.asyncio
async def test_device_handle_read_modify_write_round_trip():
    dashboard = SimpleNamespace(
        async_get_load_management=AsyncMock(return_value=_payload()),
        async_set_load_management=AsyncMock(return_value=None),
    )
    handle = _handle(dashboard)

    await handle.set_smart_charging_schedule(
        departure_hours=7,
        departure_minutes=30,
        days=["WEEKDAY"],
        target_type="RANGE",
        target_value=300,
        schedule_id="sched-2",
    )

    dashboard.async_get_load_management.assert_awaited_once_with(12345, "device-1")
    dashboard.async_set_load_management.assert_awaited_once()
    sid, device_id, sent = dashboard.async_set_load_management.await_args.args
    assert (sid, device_id) == (12345, "device-1")
    assert sent["schedules"][1]["minimumDrivingRange"] == 300.0
    assert sent["schedules"][0]["unknownScheduleField"] == "keep-me"
    assert sent["unknownTopLevel"] == {"keep": True}


@pytest.mark.asyncio
async def test_device_handle_clear_and_api_failure():
    dashboard = SimpleNamespace(
        async_get_load_management=AsyncMock(return_value=_payload()),
        async_set_load_management=AsyncMock(side_effect=RuntimeError("boom")),
    )
    handle = _handle(dashboard)
    with pytest.raises(RuntimeError, match="load management update failed"):
        await handle.clear_smart_charging_schedule(schedule_id="sched-1")

    dashboard.async_set_load_management = AsyncMock(return_value=None)
    await handle.clear_smart_charging_schedule(schedule_id="sched-1")
    sent = dashboard.async_set_load_management.await_args.args[2]
    assert sent["schedules"][0]["active"] is False


@pytest.mark.asyncio
async def test_device_handle_refuses_without_dashboard_or_device_id():
    handle = _handle(None)
    with pytest.raises(RuntimeError, match="not configured"):
        await handle.set_smart_charging_schedule(
            departure_hours=7, departure_minutes=0, days=["MONDAY"]
        )
    dashboard = SimpleNamespace(
        async_get_load_management=AsyncMock(return_value=_payload()),
        async_set_load_management=AsyncMock(),
    )
    handle = _handle(dashboard)
    handle.dashboard_device_id = None
    with pytest.raises(RuntimeError, match="device id not available"):
        await handle.clear_smart_charging_schedule()


@pytest.mark.asyncio
async def test_dashboard_client_puts_full_load_management_model():
    client = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token="synthetic-refresh-token",  # noqa: S106 - synthetic credential
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    client._request = AsyncMock(return_value={"active": True})
    payload = _payload()

    result = await client.async_set_load_management(12345, "device-1", payload)

    assert result == {"active": True}
    client._request.assert_awaited_once_with(
        "PUT",
        "v10/servicelocation/12345/homecontrol/smart/devices/device-1/loadmanagement",
        json=payload,
        expected=(200, 204),
        return_json=True,
    )


def test_set_schedule_schema():
    data = services.SET_SCHEDULE_SCHEMA(
        {
            "departure_time": "07:30:00",
            "days": ["monday", "WEEKEND"],
            "target_type": "soc",
            "target_value": 80,
        }
    )
    assert data["departure_time"] == time(7, 30)
    assert data["days"] == ["MONDAY", "WEEKEND"]
    assert data["target_type"] == "SOC"
    assert data["active"] is True
    with pytest.raises(vol.Invalid):
        services.SET_SCHEDULE_SCHEMA({"departure_time": "07:30:00", "days": ["FUNDAY"]})
    with pytest.raises(vol.Invalid):
        services.SET_SCHEDULE_SCHEMA({"days": ["MONDAY"]})


def test_clear_schedule_schema():
    assert services.CLEAR_SCHEDULE_SCHEMA({}) == {}
    assert services.CLEAR_SCHEDULE_SCHEMA({"schedule_id": "sched-1"}) == {"schedule_id": "sched-1"}


def test_parse_departure_time():
    assert services._parse_departure_time(time(7, 30)) == (7, 30)
    assert services._parse_departure_time("23:59") == (23, 59)
    for invalid in ("25:00", "noon", None):
        with pytest.raises(ServiceValidationError):
            services._parse_departure_time(invalid)


@pytest.mark.asyncio
async def test_handlers_forward_to_connector_client(monkeypatch):
    calls = []

    async def fake_handle(hass, call, method_name, extra_args=None):
        calls.append((method_name, extra_args))

    monkeypatch.setattr(services, "async_handle_connector_service", fake_handle)
    call = SimpleNamespace(
        hass=object(),
        data={
            "departure_time": time(7, 30),
            "days": ["WEEKDAY"],
            "target_type": "SOC",
            "target_value": 80.0,
            "schedule_id": "sched-1",
            "active": True,
        },
    )
    await services.handle_set_smart_charging_schedule(call)
    await services.handle_clear_smart_charging_schedule(
        SimpleNamespace(hass=object(), data={"schedule_id": "sched-1"})
    )
    assert calls == [
        (
            "set_smart_charging_schedule",
            {
                "departure_hours": 7,
                "departure_minutes": 30,
                "days": ["WEEKDAY"],
                "target_type": "SOC",
                "target_value": 80.0,
                "schedule_id": "sched-1",
                "active": True,
            },
        ),
        ("clear_smart_charging_schedule", {"schedule_id": "sched-1"}),
    ]


@pytest.mark.asyncio
async def test_schedule_validation_error_surfaces_translated(monkeypatch):
    client = MagicMock(spec=SmappeeDeviceHandle)
    client.set_smart_charging_schedule = AsyncMock(
        side_effect=SmappeeScheduleError("ambiguous_schedule")
    )
    monkeypatch.setattr(services, "_resolve_sid", lambda hass, call: (object(), 12345))
    monkeypatch.setattr(services, "_raise_if_ambiguous_service_location", lambda rt, sid: None)
    monkeypatch.setattr(services, "get_connector_client", lambda *a, **k: client)
    call = SimpleNamespace(
        hass=object(),
        data={"departure_time": time(7, 30), "days": ["MONDAY"]},
    )
    with pytest.raises(ServiceValidationError) as err:
        await services.handle_set_smart_charging_schedule(call)
    assert err.value.translation_key == "ambiguous_schedule"
