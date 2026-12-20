"""Allowlisted Dashboard device capabilities for downloaded diagnostics only."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import re
from typing import Any

from aiohttp import ClientError
from homeassistant.exceptions import ConfigEntryAuthFailed

from .api.dashboard_client import SmappeeDashboardClient
from .api.errors import SmappeeError, SmappeeMaintenanceError, SmappeeRateLimitError
from .models.runtime_data import RuntimeData, RuntimeMode, SmappeeSiteRuntime

# Never export a whole device, an action argument, a property value or a topic.
_CATEGORY = re.compile(r"[A-Z][A-Z_]{0,62}")
_SPEC = re.compile(r"etc\.smart\.device\.type\.[a-zA-Z0-9_.-]{1,100}")
_ACTION = re.compile(
    r"(?:set|toggle|turn|switch|activate|deactivate|open|close|start|pause|stop|pulse|reset|enable|disable|trigger|restart|lock|unlock)"
    r"(?:_?(?:output|relay|channel|switch|charging|power|brightness))?(?:_?(?:on|off|state|mode|status|pulse|[0-9]{1,2}))?",
    re.IGNORECASE | re.ASCII,
)
_PROPERTY = re.compile(
    r"(?:output|relay|channel|switch|power|onOff|state|status|brightness|enabled|available|reachable|online|duration|value|pulse|index)(?:State|Status|Number|Index|Mode|Value|Duration|[0-9]{1,2})?"
)
_PHASE = re.compile(
    r"(?:AUTO(?:MATIC)?|DEFAULT|UNKNOWN|NONE|STAR|DELTA|[ABC]|L[123](?:[,_ ]?L[123]){0,2}"
    r"|(?:SINGLE|ONE|TWO|THREE|MONO|TRI|[123])(?:[_-]?(?:P|PHASES?))?"
    r"(?:[X_](?:230|400)V?)?(?:[+_]N|_WITH_NEUTRAL|_WITHOUT_NEUTRAL)?"
    r"|PHASE_?[123ABC]|3N_?400V?)"
)
_MODULE_TYPE = re.compile(
    r"[A-Z][A-Z_]{0,62}|(?i:(?:AC|DC)?(?:LED|CHARGING|POWER|OUTPUT|INPUT|RELAY|METER)"
    r"(?:Module|Controller|Board|Box)?[0-9]{0,2})",
    re.ASCII,
)
_POSITION = re.compile(
    r"(?:[A-Z]|L[123]|[A-Z]?[0-9]{1,2}(?:[.-][0-9]{1,2})?|"
    r"(?:left|right|top|bottom|front|back|LED|connector|output|input|module)(?:[ _-]?[0-9]{1,2})?)",
    re.IGNORECASE | re.ASCII,
)
_VERSION = re.compile(r"[vV]?[0-9]{1,4}(?:\.[0-9]{1,4}){1,3}(?:[-+][0-9]{1,6})?")


def _rows(value: object) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _phase_value(value: object) -> object:
    """Filter phase enums and counts without exposing arbitrary nested data."""
    if isinstance(value, bool) or (isinstance(value, int) and 0 <= value <= 3):
        return value
    if isinstance(value, str) and len(value) <= 40 and _PHASE.fullmatch(value.upper()):
        return value
    if isinstance(value, list) and len(value) <= 12:
        items = [_phase_value(item) for item in value]
        if all(item is not None for item in items):
            return items
    if isinstance(value, dict):
        return {
            key: filtered
            for key in ("supported", "enabled", "phases", "value", "phaseType", "type", "selected")
            if (filtered := _phase_value(value.get(key))) is not None
        } or None
    return None


def _phase_fields(details: object) -> dict[str, Any]:
    """Collect raw phase fields internally, preserving original module indices."""
    if not isinstance(details, dict):
        return {}
    result = {
        key: details[key]
        for key in ("phaseType", "allowedPhaseTypes", "userConfiguredChargingPhases")
        if key in details
    }
    modules = details.get("modules")
    for index, module in enumerate(modules if isinstance(modules, list) else []):
        if not isinstance(module, dict):
            continue
        device = module.get("smartDevice")
        charger = device.get("carCharger") if isinstance(device, dict) else None
        if isinstance(charger, dict) and "phases" in charger:
            result[f"modules[{index}].smartDevice.carCharger.phases"] = charger["phases"]
    return result


def phase_settings(details: object) -> dict[str, Any]:
    """Report charging settings as returned, without inferring write support."""
    return {
        key: filtered
        for key, value in _phase_fields(details).items()
        if (filtered := _phase_value(value)) is not None
    }


def phase_field_status(details: object) -> dict[str, str]:
    """Distinguish null fields and unrecognised values from missing settings."""
    return {
        key: "null" if value is None else "filtered"
        for key, value in _phase_fields(details).items()
        if _phase_value(value) is None
    }


def _code(item: dict[str, Any], *, action: bool = False) -> str | None:
    spec = item.get("spec")
    code = spec.get("name") if isinstance(spec, dict) else item.get("name")
    pattern = _ACTION if action else _PROPERTY
    if isinstance(code, str) and (_SPEC.fullmatch(code) or pattern.fullmatch(code)):
        return code
    return None


def _codes(items: list[dict[str, Any]], *, actions: bool = False) -> list[str]:
    return sorted({code for item in items if (code := _code(item, action=actions))})


def _device_summary(device: dict[str, Any]) -> dict[str, Any]:
    kind = device.get("type")
    schema = kind if isinstance(kind, dict) else {}
    category = schema.get("category") or device.get("category") or kind
    summary: dict[str, Any] = {
        "category": category
        if isinstance(category, str) and _CATEGORY.fullmatch(category)
        else None,
        "identifier_fields_present": [
            key
            for key in ("id", "uuid", "smartDeviceId", "smartDeviceUuid")
            if device.get(key) is not None
        ],
    }
    type_name = schema.get("name")
    if isinstance(type_name, str) and _SPEC.fullmatch(type_name):
        summary["type_spec"] = type_name
    for key in ("properties", "configurationProperties", "actions"):
        items = _rows(device.get(key)) + _rows(schema.get(key))
        summary[key] = _codes(items, actions=key == "actions")
        if items:
            summary[f"{key}_entry_count"] = len(items)
        if key == "actions":
            parameters = {
                action: _codes(_rows(item.get("parameterSpecs")))
                for item in items
                if item.get("parameterSpecs") and (action := _code(item, action=True))
            }
            if parameters:
                summary["action_parameters"] = parameters
    for key in ("online", "available"):
        if isinstance(device.get(key), bool):
            summary[key] = device[key]
    module = device.get("outputModule")
    if isinstance(module, dict):
        summary["output_module_present"] = True
    for source in (device, module, schema):
        if not isinstance(source, dict):
            continue
        outputs = source.get("outputs")
        count = len(outputs) if isinstance(outputs, list) else source.get("numberOfOutputs")
        if type(count) is int and 0 <= count <= 256:
            summary["output_count"] = count
            break
    return summary


def module_inventory(details: object) -> dict[str, Any]:
    """Describe station hardware without exporting serial numbers or custom labels."""
    modules = details.get("modules") if isinstance(details, dict) else None
    if not isinstance(modules, list):
        return {"available": False}
    return {"available": True, **_module_list(modules, depth=0)}


def _module_list(modules: list[Any], *, depth: int) -> dict[str, Any]:
    """Keep array indices so entries can be compared with Dashboard field paths."""
    items = []
    for index, module in enumerate(modules):
        if not isinstance(module, dict):
            continue
        item: dict[str, Any] = {
            "index": index,
            "identifier_fields_present": [
                key for key in ("id", "uuid", "serialNumber") if module.get(key) is not None
            ],
        }
        for key in ("active", "supportsDynamicInstallation"):
            if isinstance(module.get(key), bool):
                item[key] = module[key]
        for key in ("position", "midBusAddress"):
            value = module.get(key)
            if type(value) is int and 0 <= value <= 255:
                item[key] = value
        for key, pattern in (
            ("type", _MODULE_TYPE),
            ("positionLabel", _POSITION),
            ("firmwareVersion", _VERSION),
        ):
            value = module.get(key)
            if isinstance(value, str) and pattern.fullmatch(value):
                item[key] = value
            elif value is not None:
                item[f"{key}_filtered"] = True
        firmware = module.get("firmware")
        if isinstance(firmware, dict):
            item["firmware"] = {
                key: value
                for key in ("current", "target")
                if isinstance(value := firmware.get(key), str) and _VERSION.fullmatch(value)
            }
        device = module.get("smartDevice")
        if isinstance(device, dict):
            item["smartDevice"] = _device_summary(device)
        children = module.get("childModules")
        if isinstance(children, list):
            item["childModules"] = (
                _module_list(children, depth=depth + 1)
                if depth < 4
                else {"count": len(children), "truncated": bool(children)}
            )
        items.append(item)
    return {"count": len(modules), "items": items}


def _locations(site: SmappeeSiteRuntime) -> list[int]:
    """Include the parent Genius even when only children have charging stations."""
    return list(
        dict.fromkeys(
            [site.site_location_id, *site.control_location_ids, *site.measurement_location_ids]
        )
    )


async def async_device_inventory(runtime: RuntimeData | None) -> dict[int, dict[str, Any]]:
    """Read each distinct location once per download, never during MQTT-only operation."""
    if not runtime or runtime.mode != RuntimeMode.NORMAL or runtime.stopping:
        return {}
    if runtime.recovery.status not in ("inactive", "recovered"):
        return {}
    client = runtime.dashboard or runtime.api
    if (
        not isinstance(client, SmappeeDashboardClient)
        or getattr(client, "monitoring_only", False) is True
    ):
        return {}
    inventory: dict[int, dict[str, Any]] = {}
    locations = dict.fromkeys(sid for site in runtime.sites.values() for sid in _locations(site))
    # Bound total diagnostic latency. A failing location must not lose the rest of the report.
    with suppress(TimeoutError):
        async with asyncio.timeout(8):
            for sid in locations:
                try:
                    async with asyncio.timeout(3):
                        devices = await client.async_get_smart_devices(sid)
                except ConfigEntryAuthFailed, SmappeeMaintenanceError, SmappeeRateLimitError:
                    break
                except SmappeeError, TimeoutError, ClientError, RuntimeError:
                    continue
                if isinstance(devices, list):
                    rows = [_device_summary(device) for device in _rows(devices)]
                    inventory[sid] = {"available": True, "count": len(rows), "devices": rows}
    return inventory


def site_devices(
    site: SmappeeSiteRuntime, inventory: dict[int, dict[str, Any]]
) -> list[dict[str, Any]]:
    """Expose location roles instead of raw location IDs."""
    locations = _locations(site)
    # Match the aliases already used for CT measurements in this report.
    aliases = list(dict.fromkeys([*site.highlevel_configs, *locations]))
    return [
        {
            "location_alias": f"location_{aliases.index(sid) + 1}",
            "is_site": sid == site.site_location_id,
            "is_control": sid in site.control_location_ids,
            "is_measurement": sid in site.measurement_location_ids,
            **inventory.get(sid, {"available": False}),
        }
        for sid in locations
    ]
