"""Live per-appliance readings from Dashboard CT mappings."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from math import hypot, isfinite

from ..api.discovery import MqttChannelSpec
from ..api.submeters import meter_paths
from ..const import DOMAIN
from ..models.state import MqttPayload
from .power import MQTT_PATH_RE


@dataclass(frozen=True)
class MeterPath:
    array: str
    index: int
    multiplier: float
    phase: int

    def read(self, payload: MqttPayload) -> float | None:
        values = payload.get(self.array)
        if not isinstance(values, list) or self.index >= len(values):
            return None
        value = values[self.index]
        if isinstance(value, bool) or not isinstance(value, int | float) or not isfinite(value):
            return None
        if self.array.endswith("EnergyData"):
            return value * abs(self.multiplier) / 1000 if value >= 0 else None
        return value * self.multiplier / (1000 if self.array == "currentData" else 1)


@dataclass
class MeterReading:
    metric: str
    topic: str
    paths: list[MeterPath]
    mqtt_field: str
    value: float | None = None

    def apply(self, payload: MqttPayload, accepted: set[str]) -> bool:
        values = []
        for path in self.paths:
            value = path.read(payload)
            if value is None or not isfinite(value):
                return False
            values.append(value)
        total: float | None = sum(values)
        if self.metric.startswith("power_factor_"):
            # Never mix samples from different messages. At zero apparent power
            # the factor is undefined, even if a previous sample had a value.
            active, reactive = values
            apparent = hypot(active, reactive)
            total = round(active / apparent, 4) if apparent else None
        if total is not None and not isfinite(total):
            return False
        accepted.add(self.mqtt_field)
        changed = self.value != total
        self.value = total
        return changed


@dataclass
class Submeter:
    key: str
    name: str
    readings: dict[str, MeterReading] = field(default_factory=dict)

    def identifier(self, sid: int) -> tuple[str, str]:
        return DOMAIN, f"submeter:{sid}:{self.key}"

    def add(self, metric: str, topic: str, paths: list[MeterPath]) -> None:
        if paths:
            self.readings[metric] = MeterReading(
                metric, topic, paths, f"submeter:{self.key}:{metric}"
            )

    def add_channel(self, spec: MqttChannelSpec) -> None:
        paths = []
        for aspect in meter_paths(spec.metric, spec.aspect_paths):
            match = MQTT_PATH_RE.fullmatch(aspect["path"])
            if match:
                paths.append(
                    MeterPath(
                        match[1], int(match[2]), aspect["multiplier"], int(aspect["label"][1])
                    )
                )
        if spec.metric == "meterReadings":
            self.add("energy_import", spec.topic, [p for p in paths if p.multiplier > 0])
            self.add("energy_export", spec.topic, [p for p in paths if p.multiplier < 0])
        if spec.metric == "activePower":
            self.add("power", spec.topic, paths)
        if spec.metric == "reactivePower":
            self.add("reactive_power", spec.topic, paths)
        if spec.metric in ("activePower", "current"):
            prefix = "power" if spec.metric == "activePower" else "current"
            for path in paths:
                self.add(f"{prefix}_l{path.phase}", spec.topic, [path])

    def add_power_factors(self) -> None:
        reactive = self.readings.get("reactive_power")
        if not reactive:
            return
        for path in reactive.paths:
            power = self.readings.get(f"power_l{path.phase}")
            if power and power.topic == reactive.topic:
                self.add(f"power_factor_l{path.phase}", power.topic, [*power.paths, path])


def build_submeters(specs: Iterable[MqttChannelSpec]) -> dict[str, Submeter]:
    """Group channels by source location and measurement, never by display name."""
    meters: dict[str, Submeter] = {}
    for spec in specs:
        if spec.role != "submeter" or not spec.meter_id or not spec.meter_name:
            continue
        key = f"{spec.service_location_id}:{spec.meter_id}"
        meter = meters.setdefault(key, Submeter(key, spec.meter_name))
        meter.add_channel(spec)
    for meter in meters.values():
        meter.add_power_factors()
    return {key: meter for key, meter in meters.items() if meter.readings}
