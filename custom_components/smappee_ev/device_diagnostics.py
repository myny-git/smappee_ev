"""Allowlisted Dashboard device capabilities for downloaded diagnostics only."""

from __future__ import annotations

import asyncio
from contextlib import suppress
import re
from typing import Any

from aiohttp import ClientError
from homeassistant.exceptions import ConfigEntryAuthFailed

from .api.dashboard_client import SmappeeDashboardClient
from .api.errors import (
    SmappeeAuthorizationError,
    SmappeeError,
    SmappeeMaintenanceError,
    SmappeeRateLimitError,
)
from .models.runtime_data import RuntimeData, RuntimeMode, SmappeeSiteRuntime
from .output_module import binary_control

# Export only recognised capabilities and states, never action arguments or topics.
_CATEGORY = re.compile(r"[A-Z][A-Z_]{0,62}")
_SPEC = re.compile(r"etc\.smart\.device\.type\.[a-zA-Z0-9_.-]{1,100}")
_ACTION = re.compile(
    r"on|off|set(?:PercentageLimit|CurrentLimit|MinCurrent|MaxCurrent|Availability|ChargingPhases|ChargingStrategy|OptimizationStrategy|ChargingProfile|LedBrightness|MinSurplusPercentage)|"
    r"(?:set|toggle|turn|switch|activate|deactivate|open|close|start|pause|stop|pulse|reset|enable|disable|trigger|restart|lock|unlock)"
    r"(?:_?(?:output|relay|channel|switch|charging|power|brightness))?(?:_?(?:on|off|state|mode|status|pulse|[0-9]{1,2}))?",
    re.IGNORECASE | re.ASCII,
)
_PROPERTY = re.compile(
    r"percentageLimit|chargingState|chargingMode|mode|currentLimit|connectionStatus|"
    r"(?:output|relay|channel|switch|power|onOff|state|status|brightness|enabled|available|reachable|online|duration|value|pulse|index)(?:State|Status|Number|Index|Mode|Value|Duration|[0-9]{1,2})?"
)
_PHASE = re.compile(
    r"(?:AUTO(?:MATIC)?|DEFAULT|UNKNOWN|NONE|STAR|DELTA|[ABC]|L[123](?:[,_ ]?L[123]){0,2}"
    r"|(?:SINGLE|ONE|TWO|THREE|MONO|TRI|[123])(?:[_-]?(?:P|PHASES?))?"
    r"(?:[X_](?:230|400)V?)?(?:[+_]N|_WITH_NEUTRAL|_WITHOUT_NEUTRAL)?"
    r"|PHASE_?[123ABC](?:[,_+ ]?PHASE_?[123ABC]){0,2}|3N_?400V?"
    r"|(?:SINGLE|ONE|TWO|THREE|MONO|TRI|[123])[_-]?PHASES?[_-]?(?:WITH_?|WITHOUT_?)?N(?:EUTRAL)?"
    r"|[123]X(?:230|400)V?(?:[+_]N)?|(?:SINGLE|THREE)[_-]?PHASE[_-]?(?:230|400)V?)"
)
_MODULE_TYPE = re.compile(
    r"SMAPPEE2|[A-Z][A-Z_]{0,62}|(?i:(?:AC|DC)?(?:LED|CHARGING|POWER|OUTPUT|INPUT|RELAY|METER)"
    r"(?:Module|Controller|Board|Box)?[0-9]{0,2})",
    re.ASCII,
)
_POSITION = re.compile(
    r"(?:[A-Z]|L[123]|[A-Z]?[0-9]{1,2}(?:[.-][0-9]{1,2})?|"
    r"(?:left|right|top|bottom|front|back|LED|connector|output|input|module)(?:[ _-]?[0-9]{1,2})?)",
    re.IGNORECASE | re.ASCII,
)
_VERSION = re.compile(r"(?:[vV]|EC )?[0-9]{1,4}(?:\.[0-9]{1,4}){1,3}(?:[-+][0-9]{1,6})?")
_GATEWAY = re.compile(
    r"SMAPPEE2|(?:SMAPPEE[ _-]?)?(?:GENIUS(?:[ _-]?FLEX)?|(?:ETHERNET[ _-]?)?CONNECT|INFINITY|WIFI[ _-]?CONNECT|SOLAR|ENERGY)",
    re.ASCII | re.IGNORECASE,
)


def gateway_type(value: object) -> str | None:
    """Keep only recognised models from the site, independent of charger modules."""
    return value if isinstance(value, str) and _GATEWAY.fullmatch(value) else None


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
            for key in (
                "supported",
                "enabled",
                "phases",
                "value",
                "phaseType",
                "type",
                "selected",
                "numberOfPhases",
                "phaseCount",
                "hasNeutral",
            )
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


def _action_rows(source: dict[str, Any]) -> list[dict[str, Any]]:
    """Accept technical action codes as strings, schema rows or keyed actions."""
    result: list[dict[str, Any]] = []
    for key in ("actions", "availableActions"):
        actions = source.get(key)
        if isinstance(actions, dict):
            actions = list(actions)
        if isinstance(actions, list):
            result.extend(
                {"name": a} if isinstance(a, str) else a
                for a in actions
                if isinstance(a, str | dict)
            )
    return result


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
        items = (
            _action_rows(device) + _action_rows(schema)
            if key == "actions"
            else _rows(device.get(key)) + _rows(schema.get(key))
        )
        summary[key] = _codes(items, actions=key == "actions")
        if items:
            summary[f"{key}_entry_count"] = len(items)
        if key == "actions":
            summary["actions_filtered_count"] = sum(
                _code(item, action=True) is None for item in items
            )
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
    summary.update(_output_info(device, schema))
    return summary


def _output_info(device: dict[str, Any], schema: dict[str, Any] | None = None) -> dict[str, Any]:
    """Keep output counts, never names or arbitrary nested settings."""
    summary: dict[str, Any] = {}
    output = device.get("output")
    if isinstance(output, dict) and device.get("type") == "OUTPUT_MODULE":
        summary["output_module_present"] = True
        if isinstance(channels := output.get("channels"), list):
            summary["output_count"] = len(channels)
        if isinstance(rows := output.get("controls"), list):
            controls = []
            for index, row in enumerate(rows):
                if not isinstance(row, dict):
                    continue
                binary = binary_control(row)
                channel = row.get("updateChannel")
                controls.append(
                    {
                        "index": index,
                        "active": row.get("active") is True,
                        "binary": binary is not None,
                        "is_on": binary.is_on if binary else None,
                        "mqtt": isinstance(channel, dict) and channel.get("protocol") == "MQTT",
                    }
                )
            summary["output_controls"] = controls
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


def module_inventory(details: object, aliases: dict[str, str] | None = None) -> dict[str, Any]:
    """Describe station hardware without exporting serial numbers or custom labels."""
    modules = details.get("modules") if isinstance(details, dict) else None
    if not isinstance(modules, list):
        return {"available": False}
    return {
        "available": True,
        **_module_list(modules, depth=0, aliases=aliases if aliases is not None else {}),
    }


def _hardware_alias(item: dict[str, Any], serial: object, aliases: dict[str, str]) -> None:
    """Correlate the same serial within one export, without a persistent fingerprint."""
    if isinstance(serial, str | int) and not isinstance(serial, bool) and str(serial).strip():
        item["hardware_alias"] = aliases.setdefault(
            str(serial).strip(), f"hardware_{len(aliases) + 1}"
        )


def _module_list(modules: list[Any], *, depth: int, aliases: dict[str, str]) -> dict[str, Any]:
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
        _hardware_alias(item, module.get("serialNumber"), aliases)
        item.update(_output_info(module))
        for key in (
            "active",
            "supportsDynamicInstallation",
            "supportsFirmwarePackages",
            "supportsMID",
            "replacementAllowed",
        ):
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
                _module_list(children, depth=depth + 1, aliases=aliases)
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


def _node_summary(node: dict[str, Any], aliases: dict[str, str]) -> dict[str, Any]:
    """Describe potential outputs without assuming their schema or ability to switch."""
    summary = _device_summary(node)
    device = node.get("device")
    serial = node.get("serialNumber") or node.get("deviceSerialNumber")
    if isinstance(device, dict):
        serial = serial or device.get("serialNumber")
        summary["device"] = _device_summary(device)
    _hardware_alias(summary, serial, aliases)
    known_fields = (
        "id uuid name type nodeType deviceType category serialNumber deviceSerialNumber "
        "deviceId deviceUUID controllableNodeId smartDeviceId device smartDevice module "
        "outputModule channel relay output outputs index outputIndex outputNumber properties "
        "configurationProperties actions availableActions onAction offAction state status value "
        "on isOn active enabled connected online available connectionStatus stateUpdateChannel "
        "stateUpdateTopic controlChannel nodeId numberOfOutputs onOff switchState relayState"
    ).split()
    summary["fields_present"] = [key for key in known_fields if key in node]
    summary["other_field_count"] = len(node) - len(summary["fields_present"])
    for key in (
        "on",
        "isOn",
        "active",
        "enabled",
        "connected",
        "connectionStatus",
        "state",
        "status",
        "value",
        "onOff",
        "switchState",
        "relayState",
    ):
        value = node.get(key)
        if isinstance(value, bool) or (
            isinstance(value, str)
            and value.upper()
            in {
                "ON",
                "OFF",
                "OPEN",
                "CLOSED",
                "CONNECTED",
                "DISCONNECTED",
                "ONLINE",
                "OFFLINE",
                "UNKNOWN",
            }
        ):
            summary[key] = value
    for key in ("nodeType", "deviceType", "type"):
        code = node.get(key)
        if isinstance(code, str) and re.fullmatch(
            r"(?i)(?:digital[_-]?)?(?:output[_-]?(?:module)?|relay|channel|switch|on[_-]?off|controllable[_-]?node)",
            code,
        ):
            summary[key] = code
    for key in ("output", "outputIndex", "outputNumber", "index", "channel", "relay"):
        value = node.get(key)
        if type(value) is int and 0 <= value <= 255:
            summary[key] = value
    device = node.get("smartDevice")
    if isinstance(device, dict):
        summary["smartDevice"] = _device_summary(device)
    return summary


def _hardware_inventory(
    runtime: RuntimeData, sid: int, rows: list[dict[str, Any]], aliases: dict[str, str]
) -> dict[str, Any]:
    """Pair each fresh Dashboard reading with the coordinator value without refreshing HA."""
    inventory = module_inventory({"modules": rows}, aliases)
    site = runtime.sites.get(sid)
    if not site or not (outputs := site.output_coordinator):
        return inventory
    for item in inventory["items"]:
        module = rows[item["index"]]
        for control in item.get("output_controls", []):
            row = module["output"]["controls"][control["index"]]
            key = (str(module.get("serialNumber")), str(row.get("id")))
            if outputs.data and key in outputs.data:
                control["alias"] = outputs.alias(key)
                control["ha_is_on"] = outputs.state(key)
    return inventory


async def async_device_inventory(
    runtime: RuntimeData | None, aliases: dict[str, str] | None = None
) -> dict[int, dict[str, Any]]:
    """Read three sources per distinct location, only for a diagnostics download."""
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
    if aliases is None:
        aliases = {}
    locations = dict.fromkeys(sid for site in runtime.sites.values() for sid in _locations(site))
    sources = (
        ("smart_devices", client.async_get_smart_devices),
        ("controllable_nodes", client.async_get_controllable_nodes),
        ("hardware_devices", client.async_get_location_devices),
    )
    # Keep successful sources when another endpoint times out or is unavailable.
    with suppress(TimeoutError):
        async with asyncio.timeout(8):
            for sid in locations:
                for source, fetch in sources:
                    if (
                        runtime.stopping
                        or runtime.mode != RuntimeMode.NORMAL
                        or getattr(client, "monitoring_only", False) is True
                        or runtime.recovery.status not in ("inactive", "recovered")
                    ):
                        return inventory
                    try:
                        async with asyncio.timeout(3):
                            devices = await fetch(sid)
                    except (
                        ConfigEntryAuthFailed,
                        SmappeeAuthorizationError,
                        SmappeeMaintenanceError,
                        SmappeeRateLimitError,
                    ):
                        return inventory
                    except SmappeeError, TimeoutError, ClientError, RuntimeError:
                        continue
                    if not isinstance(devices, list):
                        continue
                    rows = _rows(devices)
                    if devices and not rows:
                        continue
                    result = inventory.setdefault(sid, {"available": False})
                    if source == "smart_devices":
                        result.update(
                            available=True,
                            count=len(rows),
                            devices=[_device_summary(row) for row in rows],
                        )
                    elif source == "hardware_devices":
                        result[source] = _hardware_inventory(runtime, sid, rows, aliases)
                    else:
                        result[source] = {
                            "available": True,
                            "count": len(rows),
                            "items": [_node_summary(row, aliases) for row in rows],
                        }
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
            "hardware_devices": {"available": False},
            "controllable_nodes": {"available": False},
            **inventory.get(sid, {"available": False}),
        }
        for sid in locations
    ]
