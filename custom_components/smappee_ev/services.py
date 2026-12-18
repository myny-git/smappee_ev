from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
import probatio as vol

from .api.device_handle import (
    SCHEDULE_DAY_GROUPS,
    SCHEDULE_DAY_TYPES,
    SCHEDULE_TARGET_TYPES,
    SmappeeDeviceHandle,
    SmappeeScheduleError,
)
from .const import CHARGING_MODES, DEFAULT_MAX_CURRENT, DEFAULT_MIN_CURRENT, DOMAIN
from .helpers import connector_percentage_setpoint, dashboard_mode
from .models.runtime_data import RuntimeData, RuntimeMode, SmappeeSiteRuntime
from .models.state import ConnectorState
from .state_updates import async_write, update_connector

if TYPE_CHECKING:
    from .coordinator import SmappeeStationCoordinator

_LOGGER = logging.getLogger(__name__)
DASHBOARD_CHARGING_MODES = {mode.upper() for mode in CHARGING_MODES}

# ----------------------------
# Exception helpers
# ----------------------------


def _placeholder(value: object) -> str:
    return "" if value is None else str(value)


def _translation_placeholders(**values: object) -> dict[str, str]:
    return {key: _placeholder(value) for key, value in values.items()}


def _service_validation_error(
    translation_key: str, **placeholders: object
) -> ServiceValidationError:
    # With a translation key, Home Assistant builds the message from strings.json.
    return ServiceValidationError(
        translation_domain=DOMAIN,
        translation_key=translation_key,
        translation_placeholders=_translation_placeholders(**placeholders) or None,
    )


def _home_assistant_error(translation_key: str, **placeholders: object) -> HomeAssistantError:
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key=translation_key,
        translation_placeholders=_translation_placeholders(**placeholders) or None,
    )


# ----------------------------
# Helpers to find the right clients
# ----------------------------


def _loaded_runtime_data(entry: object) -> RuntimeData | None:
    runtime_data = getattr(entry, "runtime_data", None)
    return runtime_data if isinstance(runtime_data, RuntimeData) else None


def _iter_loaded_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    return [
        entry
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.state is ConfigEntryState.LOADED
    ]


def _iter_loaded_runtimes(hass: HomeAssistant) -> list[RuntimeData]:
    return [
        runtime_data
        for entry in _iter_loaded_entries(hass)
        if (runtime_data := _loaded_runtime_data(entry)) is not None
    ]


def _runtime_by_entry_id(hass: HomeAssistant, entry_id: str | None) -> RuntimeData | None:
    if not entry_id:
        return None
    entry = hass.config_entries.async_get_entry(entry_id)
    if not entry or entry.state is not ConfigEntryState.LOADED:
        return None
    return _loaded_runtime_data(entry)


def _find_runtime_for_sid(hass: HomeAssistant, sid: int) -> RuntimeData | None:
    """Return the runtime_data whose sites contains sid (first match)."""
    for runtime_data in _iter_loaded_runtimes(hass):
        if sid in runtime_data.sites:
            return runtime_data
    return None


def _only_or_single_sid(sites: dict[int, SmappeeSiteRuntime]) -> int | None:
    sids = list(sites.keys())
    return sids[0] if len(sids) == 1 else None


def _raise_multiple_service_locations() -> None:
    raise _service_validation_error(
        "multiple_service_locations",
    )


def _raise_if_ambiguous_service_location(rt: RuntimeData | None, sid: int | None) -> None:
    if rt is not None and sid is None and len(rt.sites) > 1:
        _raise_multiple_service_locations()


def _raise_service_location_not_found(sid: int) -> None:
    raise _service_validation_error(
        "service_location_not_found",
        service_location_id=sid,
    )


def _resolve_sid(hass: HomeAssistant, call: ServiceCall) -> tuple[RuntimeData | None, int | None]:
    runtime, sid = _resolve_sid_unchecked(hass, call)
    if runtime is not None and runtime.mode is RuntimeMode.MQTT_ONLY:
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="mqtt_only")
    return runtime, sid


def _resolve_sid_unchecked(
    hass: HomeAssistant, call: ServiceCall
) -> tuple[RuntimeData | None, int | None]:
    """Return (runtime, sid) based on optional config_entry_id + service_location_id.

    Precedence:
    1. If config_entry_id provided and valid, use that runtime.
    2. Else if service_location_id provided, find runtime containing that sid.
    3. Else fall back to first runtime and single-site inference.
    """
    entry_id = call.data.get("config_entry_id")
    explicit_rt = _runtime_by_entry_id(hass, entry_id)
    sid = call.data.get("service_location_id")
    if entry_id and explicit_rt is None:
        raise _service_validation_error(
            "config_entry_not_loaded",
            config_entry_id=entry_id,
        )
    if explicit_rt:
        if isinstance(sid, int):
            if sid not in explicit_rt.sites:
                raise _service_validation_error(
                    "service_location_not_in_entry",
                    service_location_id=sid,
                    config_entry_id=entry_id,
                )
            return explicit_rt, sid
        return explicit_rt, _only_or_single_sid(explicit_rt.sites)

    # No explicit entry: if sid given, try locate its runtime
    if isinstance(sid, int):
        rt_for_sid = _find_runtime_for_sid(hass, sid)
        if rt_for_sid:
            return rt_for_sid, sid
        _raise_service_location_not_found(sid)

    loaded_runtimes = _iter_loaded_runtimes(hass)
    if (
        not isinstance(sid, int)
        and sum(len(runtime_data.sites) for runtime_data in loaded_runtimes) > 1
    ):
        _raise_multiple_service_locations()

    if not loaded_runtimes:
        return None, None
    rt = loaded_runtimes[0]
    if isinstance(sid, int):
        return (rt, sid if sid in rt.sites else None)
    return rt, _only_or_single_sid(rt.sites)


def _connector_clients_for_site(
    site: SmappeeSiteRuntime, station_serial: str | None = None
) -> list[SmappeeDeviceHandle]:
    conns: list[SmappeeDeviceHandle] = []
    for bucket in site.stations.values():
        if station_serial is not None and bucket.charging_station_serial != station_serial:
            continue
        conns.extend(connector.connector_client for connector in bucket.connectors.values())
    return conns


def get_connector_client(
    rt: RuntimeData | None,
    sid: int | None,
    connector_id: int | None,
    *,
    station_serial: str | None = None,
) -> SmappeeDeviceHandle | None:
    if not rt or sid is None:
        return None
    site = rt.sites.get(sid)
    if site is None:
        return None
    conns = _connector_clients_for_site(site, station_serial)
    if connector_id is not None:
        conns = [client for client in conns if client.connector_number == connector_id]
    if len(conns) > 1:
        raise _service_validation_error(
            "ambiguous_connector",
        )
    if len(conns) == 1:
        return conns[0]
    return None


def _connector_coordinator(
    rt: RuntimeData | None, client: SmappeeDeviceHandle
) -> SmappeeStationCoordinator | None:
    """Return the station coordinator whose data holds *client*'s connector, or None."""
    if not rt:
        return None
    uuid = getattr(client, "smart_device_uuid", None)
    if not uuid:
        return None
    for site in rt.sites.values():
        for bucket in site.stations.values():
            coord = bucket.station_coordinator
            if coord and coord.data and uuid in coord.data.connectors:
                return coord
    return None


def _get_connector_state(
    rt: RuntimeData | None, client: SmappeeDeviceHandle
) -> ConnectorState | None:
    """Return the live ConnectorState for *client* from its coordinator, or None."""
    coord = _connector_coordinator(rt, client)
    if coord is None:
        return None
    return coord.data.connectors.get(client.smart_device_uuid)


def _schedule_dashboard_refresh_for_client(
    hass: HomeAssistant, client: SmappeeDeviceHandle
) -> None:
    """Schedule the owning coordinator to refresh slow Dashboard data after a write.

    Best-effort only: this runs from async_write's refresh callback, including
    after a failed write, so it must never raise and mask the real error
    (e.g. a translated ServiceValidationError) from the service call.
    """
    client_uuid = getattr(client, "smart_device_uuid", None)
    try:
        runtimes = _iter_loaded_runtimes(hass)
    except Exception:
        _LOGGER.debug("Dashboard refresh scheduling skipped", exc_info=True)
        return
    for runtime_data in runtimes:
        for site in runtime_data.sites.values():
            for bucket in site.stations.values():
                coord = bucket.station_coordinator
                if coord is None:
                    continue
                if bucket.station_client is client:
                    coord.async_schedule_dashboard_refresh()
                    return
                if client in [conn.connector_client for conn in bucket.connectors.values()]:
                    coord.async_schedule_dashboard_refresh()
                    return
                if client_uuid and client_uuid in getattr(coord.data, "connectors", {}):
                    coord.async_schedule_dashboard_refresh()
                    return


def _connector_current_range(
    rt: RuntimeData | None,
    client: SmappeeDeviceHandle,
) -> tuple[int, int]:
    """Return (min_current, max_current) from live ConnectorState, or defaults."""
    conn_state = _get_connector_state(rt, client)
    min_c = conn_state.min_current if conn_state else DEFAULT_MIN_CURRENT
    max_c = conn_state.max_current if conn_state else DEFAULT_MAX_CURRENT
    if max_c < min_c:
        max_c = min_c
    return min_c, max_c


def _runtime_owns_client(runtime: RuntimeData, client: SmappeeDeviceHandle) -> bool:
    return any(
        bucket.station_client is client
        or any(conn.connector_client is client for conn in bucket.connectors.values())
        for site in runtime.sites.values()
        for bucket in site.stations.values()
    )


def _reauth_required_error(hass: HomeAssistant, client: SmappeeDeviceHandle) -> HomeAssistantError:
    """Start reauthentication for the owning entry and describe it to the caller.

    ``ConfigEntryAuthFailed`` only triggers a reauth flow when raised from setup
    or a coordinator update; from an action it would surface as an unknown error.
    """
    for entry in _iter_loaded_entries(hass):
        runtime = _loaded_runtime_data(entry)
        if runtime is not None and _runtime_owns_client(runtime, client):
            entry.async_start_reauth_if_available(hass)
            break
    return _home_assistant_error(
        "reauth_required",
    )


# ----------------------------
# Generic async service handlers
# ----------------------------


async def async_handle_connector_service(
    hass: HomeAssistant,
    call: ServiceCall,
    method_name: str,
    extra_args: dict | None = None,
) -> None:
    rt, sid = _resolve_sid(hass, call)
    _raise_if_ambiguous_service_location(rt, sid)
    connector_id = call.data.get("connector_id")
    client = get_connector_client(
        rt, sid, connector_id, station_serial=call.data.get("station_serial")
    )
    if not client:
        raise _service_validation_error(
            "no_connector_client",
            config_entry_id=call.data.get("config_entry_id"),
            service_location_id=call.data.get("service_location_id"),
            connector_id=connector_id,
        )

    await _async_call_connector_client(hass, client, method_name, extra_args)

    # Mode reset handled by coordinator state logic; client is stateless now.


async def _async_call_connector_client(
    hass: HomeAssistant,
    client: SmappeeDeviceHandle,
    method_name: str,
    extra_args: dict | None = None,
) -> object:
    """Call a connector method on an already resolved client and return its result."""
    method = getattr(client, method_name, None)
    if not method:
        raise _service_validation_error(
            "connector_method_not_found",
            method_name=method_name,
        )
    try:
        return await async_write(
            method(**(extra_args or {})),
            lambda: _schedule_dashboard_refresh_for_client(hass, client),
        )
    except ConfigEntryAuthFailed as err:
        raise _reauth_required_error(hass, client) from err
    except SmappeeScheduleError as err:
        raise _service_validation_error(err.translation_key, **err.placeholders) from err
    except Exception as err:
        raise _home_assistant_error(
            "connector_service_failed",
            method_name=method_name,
            error=err,
        ) from err


# ----------------------------
# Service function wrappers
# ----------------------------


async def handle_start_charging(call: ServiceCall) -> None:
    connector_id = call.data.get("connector_id")
    rt, sid = _resolve_sid(call.hass, call)
    _raise_if_ambiguous_service_location(rt, sid)
    client = get_connector_client(
        rt, sid, connector_id, station_serial=call.data.get("station_serial")
    )
    if not client:
        raise _service_validation_error(
            "no_connector_client",
            config_entry_id=call.data.get("config_entry_id"),
            service_location_id=call.data.get("service_location_id"),
            connector_id=connector_id,
        )

    percentage = connector_percentage_setpoint(_get_connector_state(rt, client))
    await _async_call_connector_client(
        call.hass,
        client,
        "start_charging",
        {"percentage": percentage},
    )


async def handle_pause_charging(call: ServiceCall) -> None:
    await async_handle_connector_service(call.hass, call, "pause_charging")


async def handle_stop_charging(call: ServiceCall) -> None:
    await async_handle_connector_service(call.hass, call, "stop_charging")


async def handle_resume_charging(call: ServiceCall) -> None:
    connector_id = call.data.get("connector_id")
    rt, sid = _resolve_sid(call.hass, call)
    _raise_if_ambiguous_service_location(rt, sid)
    client = get_connector_client(
        rt, sid, connector_id, station_serial=call.data.get("station_serial")
    )
    if not client:
        raise _service_validation_error(
            "cannot_resolve_connector_client",
        )

    conn_state = _get_connector_state(rt, client)
    mode = "STANDARD"
    if conn_state:
        mode = (
            dashboard_mode(conn_state.selected_mode)
            or dashboard_mode(conn_state.ui_mode_base)
            or "STANDARD"
        )

    await _async_call_connector_client(
        call.hass,
        client,
        "set_charging_mode",
        {"mode": mode},
    )


async def handle_set_charging_mode(call: ServiceCall) -> None:
    await async_handle_connector_service(
        call.hass,
        call,
        "set_charging_mode",
        {"mode": call.data.get("mode")},
    )


async def handle_set_current(call: ServiceCall) -> None:
    current = round(float(call.data["current"]), 1)
    connector_id = call.data.get("connector_id")
    rt, sid = _resolve_sid(call.hass, call)
    _raise_if_ambiguous_service_location(rt, sid)
    client = get_connector_client(
        rt, sid, connector_id, station_serial=call.data.get("station_serial")
    )
    if not client:
        raise _service_validation_error(
            "no_connector_client",
            config_entry_id=call.data.get("config_entry_id"),
            service_location_id=call.data.get("service_location_id"),
            connector_id=connector_id,
        )
    min_c, max_c = _connector_current_range(rt, client)
    if current < float(min_c) or current > float(max_c):
        raise _service_validation_error(
            "current_out_of_range",
            current=current,
            min_current=min_c,
            max_current=max_c,
        )
    result = await _async_call_connector_client(
        call.hass,
        client,
        "set_current",
        {"current": current, "min_current": min_c, "max_current": max_c},
    )
    # Publish the confirmed setpoint now, like the current-limit number does.
    # start_charging resends the stored percentage, so a stale value would undo
    # this write when an automation starts charging right after it.
    coord = _connector_coordinator(rt, client)
    if coord is not None and isinstance(result, tuple):
        confirmed_current, confirmed_percentage = result
        update_connector(
            coord,
            client.smart_device_uuid,
            selected_current_limit=confirmed_current,
            selected_percentage_limit=confirmed_percentage,
        )


def _parse_departure_time(value: object) -> tuple[int, int]:
    """Accept an HA time value or an HH:MM[:SS] string."""
    hour = getattr(value, "hour", None)
    minute = getattr(value, "minute", None)
    if isinstance(hour, int) and isinstance(minute, int):
        return hour, minute
    parts = str(value).strip().split(":")
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except (IndexError, ValueError):
        raise _service_validation_error(
            "schedule_departure_invalid", departure_time=value
        ) from None
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        raise _service_validation_error("schedule_departure_invalid", departure_time=value)
    return hour, minute


async def handle_set_smart_charging_schedule(call: ServiceCall) -> None:
    hours, minutes = _parse_departure_time(call.data["departure_time"])
    await async_handle_connector_service(
        call.hass,
        call,
        "set_smart_charging_schedule",
        {
            "departure_hours": hours,
            "departure_minutes": minutes,
            "days": list(call.data["days"]),
            "target_type": call.data.get("target_type", "NONE"),
            "target_value": call.data.get("target_value"),
            "schedule_id": call.data.get("schedule_id"),
            "active": call.data.get("active", True),
        },
    )


async def handle_clear_smart_charging_schedule(call: ServiceCall) -> None:
    await async_handle_connector_service(
        call.hass,
        call,
        "clear_smart_charging_schedule",
        {"schedule_id": call.data.get("schedule_id")},
    )


# ----------------------------
# Service registration
# ----------------------------


START_CHARGING_SCHEMA = vol.Schema(
    {
        vol.Optional("config_entry_id"): cv.string,
        vol.Optional("service_location_id"): cv.positive_int,
        vol.Optional("connector_id"): cv.positive_int,
        vol.Optional("station_serial"): vol.All(cv.string, vol.Length(min=1)),
    }
)

PAUSE_STOP_SCHEMA = vol.Schema(
    {
        vol.Optional("config_entry_id"): cv.string,
        vol.Optional("service_location_id"): cv.positive_int,
        vol.Optional("connector_id"): cv.positive_int,
        vol.Optional("station_serial"): vol.All(cv.string, vol.Length(min=1)),
    }
)

SET_MODE_SCHEMA = vol.Schema(
    {
        vol.Optional("config_entry_id"): cv.string,
        vol.Optional("service_location_id"): cv.positive_int,
        vol.Optional("connector_id"): cv.positive_int,
        vol.Optional("station_serial"): vol.All(cv.string, vol.Length(min=1)),
        vol.Required("mode"): vol.All(
            str,
            str.upper,
            vol.In(DASHBOARD_CHARGING_MODES),
        ),
    }
)


SET_CURRENT_SCHEMA = vol.Schema(
    {
        vol.Optional("config_entry_id"): cv.string,
        vol.Optional("service_location_id"): cv.positive_int,
        vol.Optional("connector_id"): cv.positive_int,
        vol.Optional("station_serial"): vol.All(cv.string, vol.Length(min=1)),
        vol.Required("current"): vol.All(vol.Coerce(float), vol.Range(min=1.0)),
    }
)


_TARGETING_FIELDS = {
    vol.Optional("config_entry_id"): cv.string,
    vol.Optional("service_location_id"): cv.positive_int,
    vol.Optional("connector_id"): cv.positive_int,
    vol.Optional("station_serial"): vol.All(cv.string, vol.Length(min=1)),
}

SET_SCHEDULE_SCHEMA = vol.Schema(
    {
        **_TARGETING_FIELDS,
        vol.Optional("schedule_id"): vol.All(cv.string, vol.Length(min=1)),
        vol.Required("departure_time"): cv.time,
        vol.Required("days"): vol.All(
            cv.ensure_list,
            [vol.All(str, str.upper, vol.In([*SCHEDULE_DAY_TYPES, *SCHEDULE_DAY_GROUPS]))],
            vol.Length(min=1),
        ),
        vol.Optional("target_type", default="NONE"): vol.All(
            str, str.upper, vol.In(SCHEDULE_TARGET_TYPES)
        ),
        vol.Optional("target_value"): vol.All(
            vol.Coerce(float), vol.Range(min=0, min_included=False)
        ),
        vol.Optional("active", default=True): cv.boolean,
    }
)

CLEAR_SCHEDULE_SCHEMA = vol.Schema(
    {
        **_TARGETING_FIELDS,
        vol.Optional("schedule_id"): vol.All(cv.string, vol.Length(min=1)),
    }
)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the integration actions once, independent of config entries."""
    _LOGGER.info("Registering Smappee EV services")
    hass.services.async_register(
        DOMAIN, "start_charging", handle_start_charging, START_CHARGING_SCHEMA
    )
    hass.services.async_register(DOMAIN, "pause_charging", handle_pause_charging, PAUSE_STOP_SCHEMA)
    hass.services.async_register(DOMAIN, "stop_charging", handle_stop_charging, PAUSE_STOP_SCHEMA)
    hass.services.async_register(
        DOMAIN, "resume_charging", handle_resume_charging, PAUSE_STOP_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, "set_charging_mode", handle_set_charging_mode, SET_MODE_SCHEMA
    )
    hass.services.async_register(DOMAIN, "set_current", handle_set_current, SET_CURRENT_SCHEMA)
    hass.services.async_register(
        DOMAIN,
        "set_smart_charging_schedule",
        handle_set_smart_charging_schedule,
        SET_SCHEDULE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        "clear_smart_charging_schedule",
        handle_clear_smart_charging_schedule,
        CLEAR_SCHEDULE_SCHEMA,
    )
