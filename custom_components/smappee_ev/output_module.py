"""Location-scoped discovery and confirmed state for Smappee Output Modules."""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
import logging
import re
from typing import Any, override

from aiohttp import ClientError
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api.dashboard_client import SmappeeDashboardClient
from .api.errors import SmappeeError
from .const import DASHBOARD_REFRESH_INTERVAL, DOMAIN
from .models.runtime_data import RuntimeMode, SmappeeEvConfigEntry
from .mqtt_setup import iter_mqtt_clients

_LOGGER = logging.getLogger(__name__)
_REQUEST_ERRORS = (SmappeeError, ClientError, TimeoutError, HomeAssistantError)
type OutputKey = tuple[str, str]


@dataclass(frozen=True)
class OutputControl:
    """One logical switch. Control IDs and physical channel indices need not match."""

    name: str
    firmware: str | None
    on_id: str
    off_id: str
    is_on: bool | None


def binary_control(row: dict[str, Any], firmware: str | None = None) -> OutputControl | None:
    """Require two distinct named configurations and preserve the opaque IDs."""
    configurations = row.get("configurations")
    if (
        row.get("active") is not True
        or not isinstance(configurations, list)
        or len(configurations) != 2
    ):
        return None
    choices = {
        item["name"]: item
        for item in configurations
        if isinstance(item, dict)
        and item.get("name") in ("ON", "OFF")
        and isinstance(item.get("id"), str)
        and item["id"].strip()
    }
    if len(choices) != 2 or choices["ON"]["id"] == choices["OFF"]["id"]:
        return None
    on, off = choices["ON"].get("current"), choices["OFF"].get("current")
    name = row.get("name")
    return OutputControl(
        name=name.strip() if isinstance(name, str) and name.strip() else f"Output {row.get('id')}",
        firmware=firmware,
        on_id=choices["ON"]["id"],
        off_id=choices["OFF"]["id"],
        is_on=on if isinstance(on, bool) and isinstance(off, bool) and on != off else None,
    )


@dataclass
class OutputMessages:
    """Store only counts and recognised field presence, never MQTT values."""

    registered: bool = False
    count: int = 0
    fields: tuple[str, ...] = ()

    def observe(self, payload: object) -> None:
        self.count += 1
        self.fields = tuple(
            key
            for key in (
                "id",
                "controls",
                "controlId",
                "configuration",
                "configurations",
                "channels",
                "channelStates",
                "current",
                "state",
                "output",
                "value",
            )
            if isinstance(payload, dict) and key in payload
        )


class OutputCoordinator(DataUpdateCoordinator[dict[OutputKey, OutputControl]]):
    """Use one Dashboard inventory read for all modules on the parent site."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: SmappeeEvConfigEntry,
        sid: int,
        client: SmappeeDashboardClient,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name="Smappee Output Modules",
            config_entry=entry,
            update_interval=DASHBOARD_REFRESH_INTERVAL,
        )
        self.sid = sid
        self.client = client
        self.runtime = entry.runtime_data
        self.messages: dict[str, OutputMessages] = {}
        self.device_identifiers: set[str] = set()
        self._write_lock = asyncio.Lock()

    def identifier(self, serial: str) -> str:
        return f"output_module:{self.sid}:{serial}"

    def _parse(self, devices: list[dict[str, Any]]) -> dict[OutputKey, OutputControl]:
        controls: dict[OutputKey, OutputControl] = {}
        modules = [d for d in devices if isinstance(d, dict) and d.get("type") == "OUTPUT_MODULE"]
        serials = Counter(str(d.get("serialNumber")) for d in modules)
        for module in modules:
            raw_serial = module.get("serialNumber")
            if type(raw_serial) not in (str, int):
                continue
            serial = str(raw_serial)
            output = module.get("output")
            if (
                module.get("active") is not True
                or not re.fullmatch(r"[a-zA-Z0-9_-]+", serial)
                or serials[serial] != 1
                or not isinstance(output, dict)
                or not isinstance(rows := output.get("controls"), list)
            ):
                continue
            firmware = module.get("firmware")
            version = firmware.get("current") if isinstance(firmware, dict) else None
            ids = Counter(str(row.get("id")) for row in rows if isinstance(row, dict))
            for row in rows:
                if not isinstance(row, dict) or str(row.get("serialNumber", serial)) != serial:
                    continue
                cid = str(row.get("id"))
                if not re.fullmatch(r"[0-9]+", cid) or ids[cid] != 1:
                    continue
                control = binary_control(row, version if isinstance(version, str) else None)
                if control is None:
                    continue
                controls[serial, cid] = control
                self.device_identifiers.add(self.identifier(serial))
                messages = self.messages.setdefault(serial, OutputMessages())
                channel = row.get("updateChannel")
                if isinstance(channel, dict) and not messages.registered:
                    messages.registered = any(
                        client.register_output_topic(serial, channel, messages.observe)
                        for client in iter_mqtt_clients(self.runtime.mqtt.get(self.sid))
                    )
        return controls

    @property
    def enabled(self) -> bool:
        return (
            not self.runtime.stopping
            and self.runtime.mode == RuntimeMode.NORMAL
            and not self.client.monitoring_only
        )

    @override
    async def _async_update_data(self) -> dict[OutputKey, OutputControl]:
        if not self.enabled:
            raise UpdateFailed("Output controls unavailable")
        try:
            devices = await self.client.async_get_location_devices(self.sid)
        except _REQUEST_ERRORS:
            raise UpdateFailed("Could not read Output Modules") from None
        if devices is None:
            raise UpdateFailed("No hardware inventory returned")
        return self._parse(devices)

    def state(self, key: OutputKey) -> bool | None:
        if self.enabled and self.last_update_success and (control := self.data.get(key)):
            return control.is_on
        return None

    async def async_set_state(self, key: OutputKey, enabled: bool) -> None:
        """Serialize commands and report only confirmed Dashboard state."""
        async with self._write_lock:
            if self.state(key) is None:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="output_unavailable"
                )
            control = self.data[key]
            try:
                accepted = await self.client.async_set_output_state(
                    self.sid, *key, control.on_id if enabled else control.off_id, enabled
                )
            except _REQUEST_ERRORS:
                accepted = False
            await self.async_refresh()
            if not accepted or self.state(key) is not enabled:
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="output_unconfirmed"
                )
