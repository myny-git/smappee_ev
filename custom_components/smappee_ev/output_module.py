"""Location-scoped discovery and confirmed state for Smappee Output Modules."""

from __future__ import annotations

import asyncio
from collections import Counter, deque
from collections.abc import Coroutine
from dataclasses import asdict, dataclass, field
from datetime import timedelta
import logging
import re
import time
from typing import Any, override

from aiohttp import ClientError
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api.dashboard_client import SmappeeDashboardClient
from .api.errors import (
    SmappeeConnectionError,
    SmappeeError,
    SmappeeRateLimitError,
    SmappeeServerError,
)
from .api.output_mqtt import OutputSubscription
from .const import DISCOVERY_INTERVAL, DOMAIN
from .models.runtime_data import RuntimeMode, SmappeeEvConfigEntry
from .mqtt_setup import iter_mqtt_clients

_LOGGER = logging.getLogger(__name__)
_REQUEST_ERRORS = (SmappeeError, ClientError, TimeoutError, HomeAssistantError)
OUTPUT_REFRESH_INTERVAL = timedelta(seconds=60)
# Keep the last confirmed states through a short Dashboard outage.
_STATE_MAX_AGE = 180.0
_FAILED_READ_RETRY = 15.0
_CONFIRM_DELAYS = (0, 1, 2, 4, 8)
_MQTT_DEBOUNCE = 1.0
_MQTT_MIN_INTERVAL = 10.0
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


@dataclass(eq=False)
class Command:
    """An anonymous record of one logical command and its readbacks."""

    output: str
    previous: bool
    requested: bool
    timestamp: float = field(default_factory=time.time)
    put: str = "pending"
    reads: list[dict[str, Any]] = field(default_factory=list)
    confirmed_after_s: float | None = None
    result: str = "pending"
    other_changed: bool = False
    other_commanded: bool = False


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
            update_interval=None,  # The first successful inventory selects the polling interval.
        )
        self.sid = sid
        self.client = client
        self.runtime = entry.runtime_data
        self.messages: dict[str, OutputSubscription] = {}
        self._mqtt_timer: asyncio.TimerHandle | None = None
        self._last_read: float | None = None
        self._stale = True
        self._stale_timer: asyncio.TimerHandle | None = None
        self._next_mqtt_read = 0.0
        self._mqtt_reading = False
        self._mqtt_dirty = False
        self._tasks: set[asyncio.Task[Any]] = set()
        self._closed = False
        self._auth_failed = False
        self._history: deque[Command] = deque(maxlen=10)
        self._aliases: dict[OutputKey, str] = {}
        self._pending: dict[OutputKey, Command] = {}
        self._checks: dict[OutputKey, asyncio.Task[None]] = {}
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
                self.alias((serial, cid))
                messages = self.messages.setdefault(
                    serial, OutputSubscription(self.request_mqtt_read)
                )
                channel = row.get("updateChannel")
                if isinstance(channel, dict) and not messages.registered:
                    messages.registered = any(
                        client.register_output_topic(serial, channel, messages)
                        for client in iter_mqtt_clients(self.runtime.mqtt.get(self.sid))
                    )
        return controls

    @property
    def enabled(self) -> bool:
        return (
            not self._closed
            and not self._auth_failed
            and not self.runtime.stopping
            and self.runtime.mode == RuntimeMode.NORMAL
            and not self.client.monitoring_only
        )

    def _pause_for_reauth(self) -> None:
        """Stop polling and event-driven reads until reauth reloads the entry."""
        self._auth_failed = True
        self.update_interval = None
        self._cancel_stale_timer()
        self._stale = True
        if not self.last_update_success:
            # HA skips listener updates on consecutive failures.
            self.async_update_listeners()

    @override
    async def _async_update_data(self) -> dict[OutputKey, OutputControl]:
        if not self.enabled:
            raise UpdateFailed("Output controls unavailable")
        try:
            devices = await self.client.async_get_location_devices(self.sid)
        except ConfigEntryAuthFailed:
            self._pause_for_reauth()
            raise
        except _REQUEST_ERRORS as err:
            quick = not isinstance(err, SmappeeRateLimitError)
            raise self._read_failed("Could not read Output Modules", quick) from None
        if devices is None:
            raise self._read_failed("No hardware inventory returned", True)
        data = self._parse(devices)
        self.update_interval = (
            OUTPUT_REFRESH_INTERVAL if self.device_identifiers else DISCOVERY_INTERVAL
        )
        self._last_read = self.hass.loop.time()
        self._stale = False
        self._cancel_stale_timer()
        return data

    def _read_failed(self, message: str, quick: bool) -> UpdateFailed:
        """Expire the last states on time and retry sooner while they are still usable."""
        if self._last_read is None or self._stale or not self.enabled:
            return UpdateFailed(message)
        expires = self._last_read + _STATE_MAX_AGE
        if self._stale_timer is None:
            # Repeated failures do not notify entities, so expiry needs its own timer.
            self._stale_timer = self.hass.loop.call_at(expires, self._expire)
        return UpdateFailed(message, retry_after=_FAILED_READ_RETRY if quick else None)

    def _expire(self) -> None:
        self._stale_timer = None
        self._stale = True
        self.async_update_listeners()

    def _cancel_stale_timer(self) -> None:
        if self._stale_timer is not None:
            self._stale_timer.cancel()
            self._stale_timer = None

    async def _read(self) -> dict[OutputKey, OutputControl] | None:
        """Capture the result before another refresh can replace the coordinator data."""
        await self.async_refresh()
        return self.data if self.last_update_success else None

    def state(self, key: OutputKey) -> bool | None:
        """Return the last Dashboard state, unless it became too old to trust."""
        if self.enabled and not self._stale and (control := self.data.get(key)):
            return control.is_on
        return None

    def alias(self, key: OutputKey) -> str:
        return self._aliases.setdefault(key, f"output_{len(self._aliases) + 1}")

    def diagnostics(self) -> dict[str, Any]:
        return {
            "last_read_success": self.last_update_success,
            "last_successful_read_age_s": (
                round(self.hass.loop.time() - self._last_read, 1)
                if self._last_read is not None
                else None
            ),
            "states_expired": self._stale,
            "mqtt": [
                {
                    **sub.diagnostics(),
                    "outputs": [alias for key, alias in self._aliases.items() if key[0] == serial],
                }
                for serial, sub in self.messages.items()
            ],
            "commands": [asdict(command) for command in self._history],
        }

    def _background[T](self, coro: Coroutine[Any, Any, T], name: str) -> asyncio.Task[T]:
        task = self.hass.async_create_background_task(
            coro, f"Smappee outputs {name}", eager_start=False
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def retry_discovery(self) -> None:
        """Retry failed initial reads quickly until regular inventory polling can take over."""
        if not self.enabled:
            return

        async def retry() -> None:
            delay = 15
            while self.enabled:
                await _wait(delay)
                await self.async_refresh()
                if self.last_update_success:
                    return
                delay = min(delay * 2, 300)

        self._background(retry(), "discovery")

    def request_mqtt_read(self) -> None:
        """Coalesce bursts. The Dashboard can lag, so each burst also gets a later read."""
        self._mqtt_dirty = True
        self._schedule_mqtt_read()

    def _schedule_mqtt_read(self) -> None:
        if not self.enabled or self._mqtt_timer is not None or self._mqtt_reading:
            return
        loop = self.hass.loop
        when = max(loop.time() + _MQTT_DEBOUNCE, self._next_mqtt_read)
        self._mqtt_timer = loop.call_at(when, self._mqtt_read)

    def _mqtt_read(self) -> None:
        self._mqtt_timer = None
        if self.enabled:
            self._mqtt_reading = True
            follow_up, self._mqtt_dirty = self._mqtt_dirty, False
            self._background(self._refresh_from_mqtt(follow_up), "MQTT refresh")

    async def _refresh_from_mqtt(self, follow_up: bool) -> None:
        try:
            await self.async_refresh()
        finally:
            self._mqtt_reading = False
            self._next_mqtt_read = self.hass.loop.time() + _MQTT_MIN_INTERVAL
            if follow_up or self._mqtt_dirty:
                self._schedule_mqtt_read()

    def stop(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._mqtt_timer:
            self._mqtt_timer.cancel()
            self._mqtt_timer = None
        self._cancel_stale_timer()
        for task in self._tasks:
            task.cancel()

    @override
    async def async_shutdown(self) -> None:
        self.stop()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await super().async_shutdown()

    async def _put(self, key: OutputKey, command: Command) -> None:
        """A missing response is inconclusive. Never repeat a command here."""
        control = self.data[key]
        try:
            accepted = await self.client.async_set_output_state(
                self.sid,
                *key,
                control.on_id if command.requested else control.off_id,
                command.requested,
            )
            command.put = "accepted" if accepted else "rejected"
        except ConfigEntryAuthFailed as err:
            command.put = command.result = "rejected"
            self._pause_for_reauth()
            # Writes run outside DataUpdateCoordinator's refresh handler.
            self.async_set_update_error(err)
            if self.config_entry is not None:
                self.config_entry.async_start_reauth_if_available(self.hass)
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="reauth_required"
            ) from err
        except SmappeeConnectionError, SmappeeServerError, ClientError, TimeoutError:
            # A gateway can also fail (HTTP 5xx) after passing on the command.
            command.put = "unknown"
        except SmappeeError, HomeAssistantError:
            command.put = "rejected"

    def _record_other_changes(
        self,
        key: OutputKey,
        command: Command,
        previous: dict[OutputKey, OutputControl],
        settled: list[Command],
        states: dict[str, bool | None],
    ) -> None:
        """Separate unexplained changes from those requested by another recent command."""
        since = command.timestamp - OUTPUT_REFRESH_INTERVAL.total_seconds()
        for other, old in previous.items():
            state = states.get(self.alias(other))
            if (
                other == key
                or other[0] != key[0]
                or None in (old.is_on, state)
                or state is old.is_on
            ):
                continue
            if any(
                item.output == self.alias(other)
                and item.put in ("accepted", "unknown")
                and item.requested is state
                and item.timestamp >= since
                and item not in settled
                for item in self._history
            ):
                command.other_commanded = True
            else:
                command.other_changed = True

    def _raise_if_auth_failed(self, command: Command) -> None:
        """A concurrent login failure must reach the caller even when polling stops."""
        if not self._auth_failed:
            return
        if command.put == "pending":
            command.put = "not_sent"
            command.result = "unavailable"
        else:
            command.result = "unconfirmed"
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="reauth_required")

    async def _verify(
        self,
        key: OutputKey,
        command: Command,
        started: float,
        previous: dict[OutputKey, OutputControl],
        settled: list[Command],
    ) -> None:
        # HA serializes scheduled and explicit async_refresh calls under the same
        # refresh lock. No earlier GET can complete after a newer GET.
        for delay in _CONFIRM_DELAYS:
            if delay:
                await _wait(delay)
            # Superseding this check must not cancel a GET: that would
            # fail the shared read that other outputs may also be waiting for.
            snapshot = await asyncio.shield(self._background(self._read(), "confirmation"))
            elapsed = round(self.hass.loop.time() - started, 3)
            states = {
                self.alias(k): snapshot[k].is_on if snapshot is not None and k in snapshot else None
                for k in previous
                if k[0] == key[0]
            }
            command.reads.append(
                {"elapsed_s": elapsed, "success": snapshot is not None, "states": states}
            )
            self._raise_if_auth_failed(command)
            if snapshot is not None:
                self._record_other_changes(key, command, previous, settled, states)
            if command.put == "rejected":
                command.result = "rejected"
                break
            if states[self.alias(key)] is command.requested:
                command.confirmed_after_s = elapsed
                command.result = "confirmed"
                return
        else:
            command.result = "unconfirmed"
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="output_unconfirmed")

    async def async_set_state(self, key: OutputKey, enabled: bool) -> None:
        """Serialize only PUTs. A newer intent supersedes just its own control."""
        previous = self.state(key)
        if previous is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="reauth_required" if self._auth_failed else "output_unavailable",
            )
        command = Command(self.alias(key), previous, enabled)
        self._history.append(command)
        self._pending[key] = command
        if old := self._checks.pop(key, None):
            old.cancel()
        try:
            async with self._write_lock:
                self._raise_if_auth_failed(command)
                if not self.enabled or self._pending.get(key) is not command:
                    return
                if self.state(key) is None:
                    command.result = "unavailable"
                    raise HomeAssistantError(
                        translation_domain=DOMAIN, translation_key="output_unavailable"
                    )
                baseline = self.data
                settled = [item for item in self._history if item.result == "confirmed"]
                started = self.hass.loop.time()
                await self._put(key, command)
            self._raise_if_auth_failed(command)
            if not self.enabled or self._pending.get(key) is not command:
                return
            check = self._background(
                self._verify(key, command, started, baseline, settled), "verification"
            )
            self._checks[key] = check
            try:
                await check
            except asyncio.CancelledError:
                if self.enabled and self._pending.get(key) is command:
                    raise
        finally:
            if self._pending.get(key) is command:
                self._pending.pop(key)
                self._checks.pop(key, None)
                if command.result == "pending":
                    command.result = "cancelled"
            else:
                command.result = "superseded"


async def _wait(seconds: int) -> None:
    await asyncio.sleep(seconds)
