"""Config entry runtime containers for the Smappee EV integration."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Protocol

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE

from ..api.mqtt_gateway import SmappeeMqtt
from .mqtt_diagnostics import MqttRoutingDiagnostics
from .state import HighLevelConfigMap

if TYPE_CHECKING:
    from ..api.device_handle import SmappeeDeviceHandle
    from ..api.output_mqtt import OutputSubscription
    from ..coordinator import SmappeeSiteCoordinator, SmappeeStationCoordinator
    from ..coordinators.status import SmappeeStatusCoordinator

type MqttRuntimeValue = SmappeeMqtt | list[SmappeeMqtt] | None


class RuntimeMode(StrEnum):
    """Whether Dashboard controls are usable for this runtime."""

    NORMAL = "normal"
    MQTT_ONLY = "mqtt_only"


@dataclass
class DashboardRecoveryDiagnostics:
    """Recovery progress without response bodies, credentials or identifiers."""

    status: str = "inactive"
    attempts: int = 0
    last_attempt: datetime | None = None
    next_attempt: datetime | None = None
    last_error_category: str | None = None


@dataclass
class SmappeeConnectorRuntime:
    """Runtime objects for one connector."""

    connector_key: str
    connector_uuid: str | None
    connector_position: int | None
    connector_client: SmappeeDeviceHandle


@dataclass
class SmappeeLedRuntime:
    """Runtime objects for one LED controller."""

    led_key: str
    led_device_id: str | None
    led_device_uuid: str | None = None
    led_device_name: str | None = None


@dataclass
class SmappeeStationRuntime:
    """Runtime objects for one charging station."""

    site_location_id: int
    control_location_id: int
    site_name: str | None
    gateway_serial: str | None
    gateway_type: str | None
    control_name: str | None
    control_uuid: str | None
    control_function_type: str | None
    station_name: str | None
    charging_station_serial: str
    charging_station_model: str | None
    station_client: SmappeeDeviceHandle
    station_coordinator: SmappeeStationCoordinator | None
    mqtt: MqttRuntimeValue = None
    site_coordinator: SmappeeSiteCoordinator | None = None
    highlevel_configs: HighLevelConfigMap = field(default_factory=dict)
    led_devices: dict[str, SmappeeLedRuntime] = field(default_factory=dict)
    connectors: dict[str, SmappeeConnectorRuntime] = field(default_factory=dict)
    offline_charging_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class OutputRuntime(Protocol):
    """What the runtime needs from OutputCoordinator, without an import cycle."""

    messages: dict[str, OutputSubscription]
    device_identifiers: set[str]

    @property
    def data(self) -> Mapping[tuple[str, str], object]: ...

    def state(self, key: tuple[str, str]) -> bool | None: ...

    def alias(self, key: tuple[str, str]) -> str: ...

    def diagnostics(self) -> dict[str, Any]: ...

    def stop(self) -> None: ...

    async def async_refresh(self) -> None: ...

    async def async_shutdown(self) -> None: ...


@dataclass
class SmappeeSiteRuntime:
    """Runtime objects for one site/service location."""

    site_location_id: int
    site_name: str | None
    site_function_type: str | None
    site_uuid: str | None
    gateway_serial: str | None
    gateway_type: str | None
    control_location_ids: list[int] = field(default_factory=list)
    measurement_location_ids: list[int] = field(default_factory=list)
    highlevel_configs: HighLevelConfigMap = field(default_factory=dict)
    tracking_serials: dict[str, str] = field(default_factory=dict)
    mqtt_clients: MqttRuntimeValue = None
    site_coordinator: SmappeeSiteCoordinator | None = None
    stations: dict[str, SmappeeStationRuntime] = field(default_factory=dict)
    output_coordinator: OutputRuntime | None = None
    # Held while reading and writing back the capacity protection settings, which
    # the limit number and the on/off switch change in one shared Dashboard write.
    capacity_protection_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


@dataclass
class RuntimeData:
    """Runtime storage placed on ConfigEntry.runtime_data."""

    api: object
    sites: dict[int, SmappeeSiteRuntime]
    mqtt: dict[int, MqttRuntimeValue]
    dashboard: object | None = None
    background_tasks: set[asyncio.Task] = field(default_factory=set)
    mqtt_diagnostics: dict[int, list[MqttRoutingDiagnostics]] = field(default_factory=dict)
    discovery_task: asyncio.Task[None] | None = None
    # Sites whose last hardware addition failed halfway; the next scan repeats it.
    discovery_pending: set[int] = field(default_factory=set)
    shutdown_task: asyncio.Task[None] | None = None
    mode: RuntimeMode = RuntimeMode.NORMAL
    stopping: bool = False
    cleanup_callbacks: list[CALLBACK_TYPE] = field(default_factory=list)
    site_listeners: list[Callable[[int, SmappeeSiteRuntime], None]] = field(default_factory=list)
    setup_outputs: Callable[[int, SmappeeSiteRuntime], Awaitable[None]] | None = None
    recovery: DashboardRecoveryDiagnostics = field(default_factory=DashboardRecoveryDiagnostics)
    status_coordinator: SmappeeStatusCoordinator | None = None


type SmappeeEvConfigEntry = ConfigEntry[RuntimeData]
