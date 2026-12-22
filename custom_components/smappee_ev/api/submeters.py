"""Select usable CT channels from Dashboard appliance measurements."""

from __future__ import annotations

from hashlib import sha256
from math import isfinite
import re
from typing import Any

_FIELDS = {
    "activePower": ("channelData", "activePowerData"),
    "reactivePower": ("reactivePowerData",),
    "current": ("currentData",),
    "meterReadings": ("importActiveEnergyData", "exportActiveEnergyData"),
}
_PATH = re.compile(r"\$\.(\w+)\[([0-9]{1,4})\]")
_PHASES = {"PHASEA": 1, "PHASEB": 2, "PHASEC": 3, "L1": 1, "L2": 2, "L3": 3}


def meter_paths(metric: str, aspects: object) -> list[dict[str, Any]]:
    """Accept an entire phase group or none. Preserve separate energy directions."""
    if not isinstance(aspects, list):
        return []
    paths = []
    seen: set[str] = set()
    phases: set[tuple[int, int]] = set()
    for aspect in aspects:
        if not isinstance(aspect, dict):
            return []
        match = _PATH.fullmatch(str(aspect.get("path", "")))
        if not match or match[1] not in _FIELDS.get(metric, ()):
            return []
        path = match[0]
        if path in seen:
            continue
        seen.add(path)
        multiplier = aspect.get("multiplier", -1 if match[1] == "exportActiveEnergyData" else 1)
        if (
            isinstance(multiplier, bool)
            or not isinstance(multiplier, int | float)
            or not isfinite(multiplier)
            or multiplier == 0
        ):
            return []
        direction = -1 if metric == "meterReadings" and multiplier < 0 else 1
        default = 1 + sum(d == direction for d, _ in phases)
        label = str(aspect.get("label") or "").upper()
        phase = _PHASES.get(label, default)
        if phase > 3 or (direction, phase) in phases:
            return []
        phases.add((direction, phase))
        paths.append({"path": path, "multiplier": multiplier, "label": f"L{phase}"})
    return paths


def _mqtt_channels(row: dict[str, Any]) -> dict[str, dict[str, Any]]:
    channels = row.get("updateChannels")
    if not isinstance(channels, dict):
        return {}
    return {
        metric: channel
        for metric, channel in channels.items()
        if metric in _FIELDS
        and isinstance(channel, dict)
        and str(channel.get("protocol")).upper() == "MQTT"
        and isinstance(channel.get("name"), str)
        and channel["name"].strip()
    }


def submeter_channels(row: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Prefer the grouped channel. Some meters only list per-phase actuals."""
    channels = _mqtt_channels(row)
    actuals = row.get("actuals")
    if isinstance(actuals, list) and actuals:
        parts = [_mqtt_channels(a) for a in actuals if isinstance(a, dict)]
        for metric in _FIELDS:
            if (
                metric in channels
                or len(parts) != len(actuals)
                or not all(metric in a for a in parts)
            ):
                continue
            group = [a[metric] for a in parts]
            if len({c["name"] for c in group}) != 1 or not all(
                isinstance(c.get("aspectPaths"), list) and c["aspectPaths"] for c in group
            ):
                continue
            channels[metric] = {
                **group[0],
                "aspectPaths": [path for channel in group for path in channel["aspectPaths"]],
            }
    return {
        metric: {**channel, "aspectPaths": paths}
        for metric, channel in channels.items()
        if (paths := meter_paths(metric, channel.get("aspectPaths")))
    }


def submeter_identity(row: dict[str, Any], channels: dict[str, dict[str, Any]]) -> tuple[str, str]:
    """Keep identities independent of user labels, ordering and per-phase duplicates."""
    appliance = row.get("appliance")
    if not isinstance(appliance, dict):
        appliance = {}
    identity = next(
        (
            str(value).strip()
            for source in (row, appliance)
            for key in ("uuid", "id")
            if isinstance(value := source.get(key), str | int)
            and not isinstance(value, bool)
            and str(value).strip()
        ),
        None,
    )
    if identity is None:
        channel = channels.get("activePower") or channels[sorted(channels)[0]]
        paths = sorted(a["path"] for a in channel["aspectPaths"])
        identity = sha256(repr((channel["name"], paths)).encode()).hexdigest()[:20]
    name = str(row.get("name") or appliance.get("name") or "").strip()
    if not name:
        name = (
            str(appliance.get("type") or row.get("category") or "Submeter")
            .replace("_", " ")
            .capitalize()
        )
    return identity, name
