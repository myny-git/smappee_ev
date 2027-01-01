from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
import json
import logging
from pathlib import Path
import re
import time
from typing import Any

import aiohttp
from aiohttp import ClientSession, ClientTimeout
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError

from ..const import (
    CONF_DASHBOARD_REFRESH_TOKEN,
    DASHAPI_URL,
    DASHBOARD_API_URL,
    DOMAIN,
    HTTP_CONNECT_TIMEOUT,
    HTTP_TOTAL_TIMEOUT,
    LED_BRIGHTNESS_PROPERTY,
)
from ..models.state import DashboardObject, DashboardObjectList, RecentSession
from .errors import (
    SmappeeAuthenticationError,
    SmappeeAuthorizationError,
    SmappeeConnectionError,
    SmappeeError,
    SmappeeMaintenanceError,
    SmappeeNotFoundError,
    SmappeeProtocolError,
    SmappeeRateLimitError,
    SmappeeServerError,
)

_LOGGER = logging.getLogger(__name__)
_TOKEN_RENEW_SKEW_MS = 60_000
_MAINTENANCE_TEXT = "the smappee dashboard is currently under maintenance."


@dataclass
class DashboardMaintenanceState:
    """Remember maintenance and retry deadlines across client recreation."""

    active: bool = False
    retry_after_monotonic: float = 0.0

    def check_retry_deadline(self) -> None:
        remaining = self.retry_after_monotonic - time.monotonic()
        if remaining > 0:
            raise SmappeeRateLimitError(remaining)

    def check_response(self, text: str) -> None:
        """Recognize only the explicit maintenance notice, without logging its body."""
        if _MAINTENANCE_TEXT not in text.casefold():
            return
        if not self.active:
            self.active = True
            _LOGGER.warning("Smappee Dashboard under maintenance; will retry automatically")
        raise SmappeeMaintenanceError("Smappee Dashboard under maintenance")

    def authentication_succeeded(self) -> None:
        """Report recovery only after authentication actually succeeds."""
        if self.active:
            self.active = False
            _LOGGER.info("Smappee Dashboard recovered from maintenance")


def _retry_after_seconds(value: object) -> float:
    """Accept Retry-After delay-seconds or HTTP-date; use 30s when absent/invalid."""
    if not isinstance(value, str):
        return 30.0
    value = value.strip()
    try:
        if value.isascii() and value.isdecimal():
            return float(int(value))
        deadline = parsedate_to_datetime(value)
        if deadline.tzinfo is None:
            return 30.0
        return max(0.0, (deadline - datetime.now(UTC)).total_seconds())
    except ValueError, TypeError, OverflowError:
        return 30.0


_LITERAL_PATH_SEGMENT_RE = re.compile(r"v\d+|[a-z]+")


def endpoint_template(method: str, path: str) -> str:
    """Return ``METHOD v10/chargingstations/{}``: the endpoint without ids or query."""
    segments = path.split("?", 1)[0].strip("/").split("/")
    template = "/".join(
        segment
        if _LITERAL_PATH_SEGMENT_RE.fullmatch(segment)
        and (
            index == 0
            or segments[index - 1]
            not in {
                "devices",
                "actions",
                "servicelocation",
                "chargingstations",
                "output",
                "controls",
            }
        )
        else "{}"
        for index, segment in enumerate(segments)
    )
    return f"{method.upper()} {template}"


_WRITE_NAMES = {
    "setOutputState": "setOutputState",
    "startCharging": "startCharging",
    "pauseCharging": "pauseCharging",
    "stopCharging": "stopCharging",
    "setChargingMode": "setChargingMode",
    "setPercentageLimit": "setPercentageLimit",
    LED_BRIGHTNESS_PROPERTY: "setBrightness",
    "etc.smart.device.type.car.charger.config.min.excesspct": "setMinSurplusPercentage",
    "etc.smart.device.type.car.charger.config.max.current": "setMaxCurrent",
}


@dataclass
class _DeviceWrites:
    """Keep counters and one process-local comparison key per smart device."""

    counts: dict[str, int] = field(default_factory=dict)
    succeeded: int = 0
    failed: int = 0
    repeated: int = 0
    first: float | None = None
    last: float | None = None
    previous: int | None = field(default=None, repr=False)

    def record(self, name: str, payload: object) -> None:
        key = _WRITE_NAMES.get(name, "other")
        self.counts[key] = self.counts.get(key, 0) + 1
        signature = hash((name, repr(payload)))
        self.repeated += int(self.previous == signature)
        self.previous = signature
        self.last = time.monotonic()
        if self.first is None:
            self.first = self.last


@dataclass
class DashboardRequestStats:
    """Count Dashboard requests per endpoint, for diagnostics only."""

    started_at: float = field(default_factory=time.time)
    requests_by_endpoint: dict[str, int] = field(default_factory=dict)
    rate_limited: int = 0
    auth_retries: int = 0
    _writes: dict[tuple[str, str], _DeviceWrites] = field(default_factory=dict, repr=False)

    def begin_write(
        self, location: int | str, device: str, name: str, payload: object
    ) -> _DeviceWrites:
        """Count logical commands once, even if authentication requires another attempt."""
        key = (str(location), str(device))
        writes = self._writes.setdefault(key, _DeviceWrites())
        writes.record(name, payload)
        return writes

    def write_summary(self, devices: set[tuple[str, str]] | None = None) -> dict[str, Any]:
        """Summarise commands without returning device keys, times or arguments."""
        counts: dict[str, int] = {}
        succeeded = failed = repeated = intervals = 0
        elapsed = 0.0
        for key, writes in self._writes.items():
            if devices is not None and key not in devices:
                continue
            for name, count in writes.counts.items():
                counts[name] = counts.get(name, 0) + count
            succeeded += writes.succeeded
            failed += writes.failed
            repeated += writes.repeated
            intervals += sum(writes.counts.values()) - 1
            if writes.first is not None and writes.last is not None:
                elapsed += writes.last - writes.first
        return {
            "by_operation": counts,
            "total": sum(counts.values()),
            "succeeded": succeeded,
            "failed": failed,
            "consecutive_repeats": repeated,
            "mean_device_interval_s": round(elapsed / intervals, 2) if intervals else None,
        }

    def record(self, method: str, path: str) -> None:
        key = endpoint_template(method, path)
        self.requests_by_endpoint[key] = self.requests_by_endpoint.get(key, 0) + 1


class _RefreshRefusedError(SmappeeProtocolError):
    """The Dashboard answered a token refresh with an unexpected HTTP status."""


def _refresh_token_or_none(value: object) -> str | None:
    """Only non-blank strings can be used or persisted as refresh tokens."""
    return value if isinstance(value, str) and value.strip() else None


class SmappeeDashboardClient:
    """Optional client for Smappee Dashboard v10/v11 endpoints."""

    def __init__(
        self,
        *,
        username: str | None,
        password: str | None,
        refresh_token: str | None,
        session: ClientSession,
        token_update_callback: Callable[[dict[str, str]], None],
        maintenance_state: DashboardMaintenanceState | None = None,
    ) -> None:
        self.username = username
        self.password = password
        self.refresh_token = _refresh_token_or_none(refresh_token)
        self._session = session
        self._token_update_callback = token_update_callback
        self._timeout = ClientTimeout(connect=HTTP_CONNECT_TIMEOUT, total=HTTP_TOTAL_TIMEOUT)
        self._token: str | None = None
        self._token_expires_at_ms = 0
        self._auth_lock = asyncio.Lock()
        self._missing_credentials_logged = False
        self._user_agent: str | None = None
        self.monitoring_only = False
        self._maintenance_state = maintenance_state or DashboardMaintenanceState()
        self.request_stats = DashboardRequestStats()

    async def _async_user_agent(self) -> str:
        """Identify the integration release without account or device information."""
        if self._user_agent is None:
            manifest_path = Path(__file__).parent.parent / "manifest.json"
            manifest_text = await asyncio.to_thread(manifest_path.read_text, encoding="utf-8")
            manifest = json.loads(manifest_text)
            self._user_agent = f"{DOMAIN}/{manifest['version']}"
        return self._user_agent

    def _token_valid(self) -> bool:
        return bool(
            self._token
            and self._token_expires_at_ms > int(time.time() * 1000) + _TOKEN_RENEW_SKEW_MS
        )

    def _update_token_data(self, data: DashboardObject) -> None:
        token = data.get("token")
        refresh_token = _refresh_token_or_none(data.get("refreshToken"))
        expires_at = data.get("tokenExpirationTimestamp")
        self._token = str(token) if token else None
        # A response may renew only the access token. Keep the saved token then.
        if refresh_token is not None:
            self.refresh_token = refresh_token
            self._token_update_callback({CONF_DASHBOARD_REFRESH_TOKEN: refresh_token})
        if expires_at is not None:
            with suppress(TypeError, ValueError):
                self._token_expires_at_ms = int(expires_at)

    async def async_login(self) -> bool:
        """Authenticate with dashboard username/password."""
        if not self.username or not self.password:
            return False
        self._maintenance_state.check_retry_deadline()

        async with self._response(
            self._session.post(
                f"{DASHAPI_URL}/login",
                # Request a refresh token explicitly: some v10 logins return only access.
                json={"userName": self.username, "password": self.password, "refresh": 1},
                headers={
                    "Accept": "application/json",
                    "User-Agent": await self._async_user_agent(),
                },
                timeout=self._timeout,
            )
        ) as resp:
            text = await resp.text()
            self._maintenance_state.check_response(text)
            if resp.status in (401, 403):
                raise SmappeeAuthenticationError("Dashboard credentials rejected")
            if resp.status != 200:
                raise SmappeeProtocolError(f"Dashboard login failed {resp.status}")
            data = await resp.json()
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("token"), str)
            or not data["token"].strip()
        ):
            raise SmappeeProtocolError("Dashboard authentication response has no valid token")
        self._update_token_data(data)
        if self._token:
            self._maintenance_state.authentication_succeeded()
        return bool(self._token)

    async def async_refresh(self) -> bool:
        """Refresh the dashboard access token."""
        if not self.refresh_token:
            return False
        self._maintenance_state.check_retry_deadline()

        async with self._response(
            self._session.post(
                f"{DASHAPI_URL}/login/refresh",
                json={"refreshToken": self.refresh_token, "language": "nl"},
                headers={
                    "Accept": "application/json",
                    "User-Agent": await self._async_user_agent(),
                },
                timeout=self._timeout,
            )
        ) as resp:
            self._maintenance_state.check_response(await resp.text())
            if resp.status in (401, 403):
                raise SmappeeAuthenticationError("Dashboard refresh token rejected")
            if resp.status != 200:
                raise _RefreshRefusedError(f"Dashboard refresh failed {resp.status}")
            data = await resp.json()
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("token"), str)
            or not data["token"].strip()
        ):
            raise SmappeeProtocolError("Dashboard authentication response has no valid token")
        self._update_token_data(data)
        if self._token:
            self._maintenance_state.authentication_succeeded()
        return bool(self._token)

    async def _async_refresh_or_login(self) -> bool:
        """Refresh the token; a refresh the Dashboard refuses falls back to login.

        A refused refresh token does not prove the account credentials are wrong,
        so reauthentication is requested only when no password login is possible
        or when that explicit login is itself rejected. Outages and malformed
        responses are re-raised without trying the password.
        """
        if self.refresh_token:
            try:
                if await self.async_refresh():
                    return True
            except (ConfigEntryAuthFailed, _RefreshRefusedError) as err:
                if not (self.username and self.password):
                    raise
                _LOGGER.debug(
                    "Dashboard token refresh refused (%s); trying username/password login",
                    type(err).__name__,
                )
        return await self.async_login()

    async def async_ensure_auth(self) -> bool:
        """Return True when dashboard auth is available."""
        self._maintenance_state.check_retry_deadline()
        if self._token_valid():
            return True

        async with self._auth_lock:
            if self._token_valid():
                return True

            try:
                if await self._async_refresh_or_login():
                    return True
            except (
                ConfigEntryAuthFailed,
                SmappeeError,
            ):
                raise
            except (aiohttp.ClientError, TimeoutError) as err:
                raise SmappeeConnectionError("Dashboard authentication connection failed") from err
            except (RuntimeError, ValueError) as err:
                raise SmappeeProtocolError("Unexpected Dashboard authentication failure") from err

        if not self._missing_credentials_logged:
            _LOGGER.warning(
                "Dashboard API disabled: no valid dashboard refresh token or password available"
            )
            self._missing_credentials_logged = True
        return False

    @asynccontextmanager
    async def _response(self, context: Any) -> AsyncIterator[Any]:
        """Classify outages, including failures while entering/reading a response."""
        try:
            async with context as response:
                self._maintenance_state.check_response(await response.text())
                if response.status == 429:
                    self.request_stats.rate_limited += 1
                    delay = _retry_after_seconds(
                        getattr(response, "headers", {}).get("Retry-After")
                    )
                    self._maintenance_state.retry_after_monotonic = max(
                        self._maintenance_state.retry_after_monotonic, time.monotonic() + delay
                    )
                    raise SmappeeRateLimitError(delay)
                if response.status == 408:
                    raise SmappeeConnectionError("Dashboard request timed out (HTTP 408)")
                if response.status >= 500:
                    raise SmappeeServerError(f"Dashboard unavailable (HTTP {response.status})")
                yield response
        # aiohttp exceptions may include the raw URL, identifiers and query.
        except ValueError:
            raise SmappeeProtocolError("Dashboard returned invalid JSON") from None
        except aiohttp.ContentTypeError:
            raise SmappeeProtocolError("Dashboard returned an unexpected content type") from None
        except (aiohttp.ClientError, TimeoutError) as err:
            raise SmappeeConnectionError(
                f"Dashboard connection failed ({type(err).__name__})"
            ) from None

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: Any | None = None,
        params: DashboardObject | None = None,
        expected: tuple[int, ...] = (200,),
        return_json: bool = False,
        retry_auth: bool = True,
    ) -> Any | None:
        """Run an authenticated Dashboard API request."""
        if self.monitoring_only and method.upper() != "GET":
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="mqtt_only")
        if not await self.async_ensure_auth():
            if method.upper() != "GET":
                raise SmappeeConnectionError("Dashboard authentication unavailable")
            return None

        url = f"{DASHBOARD_API_URL}/{path.lstrip('/')}"
        user_agent = await self._async_user_agent()
        failed_token = self._token
        self.request_stats.record(method, path)
        if not retry_auth:
            self.request_stats.auth_retries += 1
        try:
            response_context = self._session.request(
                method,
                url,
                json=json,
                params=params,
                headers={
                    "token": str(failed_token),
                    "content-type": "application/json",
                    "User-Agent": user_agent,
                },
                timeout=self._timeout,
            )
        except (aiohttp.ClientError, TimeoutError) as err:
            raise SmappeeConnectionError(
                f"Dashboard request failed ({endpoint_template(method, path)}, "
                f"{type(err).__name__})"
            ) from None

        async with self._response(response_context) as resp:
            if resp.status in (401, 403) and retry_auth:
                async with self._auth_lock:
                    if self._token and self._token != failed_token and self._token_valid():
                        refreshed = True
                    else:
                        self._token = None
                        refreshed = await self._async_refresh_or_login()
                if refreshed:
                    return await self._request(
                        method,
                        path,
                        json=json,
                        params=params,
                        expected=expected,
                        return_json=return_json,
                        retry_auth=False,
                    )
            if resp.status in (401, 403):
                if retry_auth:
                    # No refresh token or password is left to authenticate with.
                    raise SmappeeAuthenticationError("Dashboard authorization failed")
                # Fresh credentials were just accepted, so they are not the problem.
                raise SmappeeAuthorizationError(
                    f"Dashboard denied the request after re-authentication (HTTP {resp.status})"
                )
            if resp.status not in expected:
                if resp.status == 404:
                    raise SmappeeNotFoundError("Dashboard resource not found (HTTP 404)")
                raise SmappeeProtocolError(
                    f"Dashboard request failed (HTTP {resp.status}, {method})"
                )
            if not return_json:
                return True
            if resp.content_length == 0:
                return None
            with suppress(aiohttp.ContentTypeError, ValueError):
                return await resp.json()
            return None

    async def async_get_service_locations_full_details(self) -> DashboardObjectList | None:
        data = await self._request(
            "GET", "v11/user/servicelocations?fullDetails=true", return_json=True
        )
        return data if isinstance(data, list) else None

    async def async_get_service_location_details(
        self, service_location_id: int | str
    ) -> DashboardObject | None:
        """Fetch one service location, including its topology details."""
        data = await self._request(
            "GET",
            f"v10/servicelocation/{service_location_id}?includeDetails=true",
            return_json=True,
        )
        return data if isinstance(data, dict) else None

    async def async_get_highlevel_configuration(
        self, service_location_id: int | str
    ) -> DashboardObject | None:
        data = await self._request(
            "GET",
            f"v10/servicelocation/{service_location_id}/highlevelconfiguration",
            return_json=True,
        )
        return data if isinstance(data, dict) else None

    async def async_get_charging_station_details(self, serial: str) -> DashboardObject | None:
        data = await self._request(
            "GET", f"v10/chargingstations/{serial}?includeDetails=true", return_json=True
        )
        return data if isinstance(data, dict) else None

    async def async_get_location_devices(
        self, service_location_id: int | str
    ) -> DashboardObjectList | None:
        """Read location hardware, including Output Module controls."""
        data = await self._request(
            "GET", f"v10/servicelocation/{service_location_id}/devices", return_json=True
        )
        return data if isinstance(data, list) else None

    async def async_set_output_state(
        self, sid: int, serial: str, control_id: str, config_id: str, enabled: bool
    ) -> bool:
        """Select one Dashboard configuration without sending any other output states."""
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", serial) or not re.fullmatch(r"[0-9]+", control_id):
            raise SmappeeProtocolError("Invalid output identifier")
        payload = {"id": config_id, "name": "ON" if enabled else "OFF"}
        path = f"v10/servicelocation/{sid}/homecontrol/output/{serial}/controls/{control_id}/state"
        stats = self.request_stats.begin_write(
            sid, f"output:{serial}:{control_id}", "setOutputState", payload
        )
        return await self._write_command("PUT", path, payload, stats)

    async def async_get_controllable_nodes(
        self, service_location_id: int | str
    ) -> DashboardObjectList | None:
        """Read the Dashboard's separate inventory of controllable nodes."""
        data = await self._request(
            "GET",
            f"v10/servicelocation/{service_location_id}/homecontrol/controllablenodes",
            return_json=True,
        )
        return data if isinstance(data, list) else None

    async def async_get_smart_devices(
        self, service_location_id: int | str
    ) -> DashboardObjectList | None:
        data = await self._request(
            "GET",
            f"v10/servicelocation/{service_location_id}/homecontrol/smart/devices",
            params={"excludedCategories": ""},
            return_json=True,
        )
        return data if isinstance(data, list) else None

    async def async_get_load_management(
        self, service_location_id: int | str, device_id: str
    ) -> DashboardObject | None:
        data = await self._request(
            "GET",
            f"v10/servicelocation/{service_location_id}/homecontrol/smart/devices/{device_id}/loadmanagement",
            return_json=True,
        )
        return data if isinstance(data, dict) else None

    async def async_get_recent_sessions(self, serial: str) -> list[RecentSession]:
        now_ms = int(time.time() * 1000)
        from_ms = now_ms - (7 * 24 * 60 * 60 * 1000)
        data = await self._request(
            "GET",
            f"v10/chargingstations/{serial}/sessions",
            params={"range": f"{from_ms},{now_ms}", "rangeMode": "stop_or_start"},
            return_json=True,
        )
        if not isinstance(data, list) or any(not isinstance(session, dict) for session in data):
            raise SmappeeProtocolError("Dashboard sessions response must be a list of objects")
        return data

    async def async_get_capacity_protection(
        self, service_location_id: int | str
    ) -> DashboardObject | None:
        data = await self._request(
            "GET",
            f"v10/servicelocation/{service_location_id}/homecontrol/smart/capacityprotection",
            return_json=True,
        )
        return data if isinstance(data, dict) else None

    async def async_set_capacity_protection(
        self,
        service_location_id: int | str,
        active: bool,
        capacity_maximum_power_kw: float,
    ) -> None:
        # Only the number entity rounds input. A toggle must preserve the reported limit.
        payload = {
            "locationId": int(service_location_id),
            "active": bool(active),
            "capacityMaximumPower": capacity_maximum_power_kw,
            "capacitySuggestedPower": 0,
        }
        await self._request(
            "PUT",
            f"v10/servicelocation/{service_location_id}/homecontrol/smart/capacityprotection",
            json=payload,
            expected=(200, 204),
        )

    async def async_get_overload_protection(
        self, service_location_id: int | str
    ) -> DashboardObject | None:
        data = await self._request(
            "GET",
            f"v10/servicelocation/{service_location_id}/homecontrol/smart/overloadprotection",
            return_json=True,
        )
        return data if isinstance(data, dict) else None

    async def async_set_overload_protection(
        self,
        service_location_id: int | str,
        active: bool,
        maximum_load_a: int,
    ) -> None:
        payload = {"active": bool(active), "maximumLoad": int(maximum_load_a)}
        await self._request(
            "PATCH",
            f"v10/servicelocation/{service_location_id}/homecontrol/smart/overloadprotection",
            json=payload,
            expected=(200, 204),
        )

    async def async_set_charger_availability(self, serial: str, available: bool) -> bool:
        return bool(
            await self._request(
                "PATCH",
                f"v11/chargingstations/{serial}",
                json={"available": bool(available)},
                expected=(200, 201, 204),
            )
        )

    async def async_set_cable_lock(self, serial: str, locked: bool) -> bool:
        return bool(
            await self._request(
                "PATCH",
                f"v11/chargingstations/{serial}",
                json={"cableLocked": bool(locked)},
                expected=(200, 201, 204),
            )
        )

    async def async_restart_charging_station(self, serial: str) -> bool:
        return bool(
            await self._request(
                "POST",
                f"v11/chargingstations/{serial}/restart",
                json={},
                expected=(200, 201, 204),
            )
        )

    async def async_set_offline_charging(
        self, serial: str, enabled: bool, failsafe_amps: int
    ) -> bool:
        return bool(
            await self._request(
                "PATCH",
                f"v11/chargingstations/{serial}",
                json={
                    "offlineCharging": {
                        "enabled": bool(enabled),
                        "failSafe": int(failsafe_amps),
                    }
                },
                expected=(200, 201, 204),
            )
        )

    async def _write_smart_device(
        self,
        service_location_id: int | str,
        device_id: str,
        name: str,
        payload: DashboardObjectList | DashboardObject,
        *,
        action: bool,
    ) -> bool:
        path = f"v10/servicelocation/{service_location_id}/homecontrol/smart/devices/{device_id}"
        if action:
            path += f"/actions/{name}"
        stats = self.request_stats.begin_write(service_location_id, device_id, name, payload)
        return await self._write_command("POST" if action else "PATCH", path, payload, stats)

    async def _write_command(
        self,
        method: str,
        path: str,
        payload: DashboardObjectList | DashboardObject,
        stats: _DeviceWrites,
    ) -> bool:
        """Count each logical command once, including failures during authentication."""
        success = False
        try:
            success = bool(
                await self._request(method, path, json=payload, expected=(200, 201, 204))
            )
            return success
        finally:
            if success:
                stats.succeeded += 1
            else:
                stats.failed += 1

    async def async_execute_device_action(
        self,
        service_location_id: int | str,
        device_id: str,
        action_name: str,
        payload: DashboardObjectList,
    ) -> bool:
        return await self._write_smart_device(
            service_location_id, device_id, action_name, payload, action=True
        )

    async def async_update_configuration_property(
        self,
        service_location_id: int | str,
        device_id: str,
        property_name: str,
        value_dict: DashboardObject,
    ) -> bool:
        payload = {
            "configurationProperties": [{"spec": {"name": property_name}, "values": [value_dict]}]
        }
        return await self._write_smart_device(
            service_location_id, device_id, property_name, payload, action=False
        )

    @staticmethod
    def _percentage_limit_payload(percentage: int) -> DashboardObjectList:
        """Build the shared ``percentageLimit`` action payload."""
        return [
            {
                "spec": {
                    "name": "percentageLimit",
                    "species": "Integer",
                    "unit": "%",
                    "required": True,
                },
                "values": [{"Integer": int(percentage)}],
            }
        ]

    async def async_set_percentage_limit(
        self, service_location_id: int | str, device_id: str, percentage: int
    ) -> bool:
        return await self.async_execute_device_action(
            service_location_id,
            device_id,
            "setPercentageLimit",
            self._percentage_limit_payload(percentage),
        )

    async def async_set_led_brightness(
        self, service_location_id: int | str, device_id: str, brightness: int
    ) -> bool:
        return await self.async_update_configuration_property(
            service_location_id,
            device_id,
            LED_BRIGHTNESS_PROPERTY,
            {"Integer": int(brightness)},
        )

    async def async_set_min_surpluspct(
        self, service_location_id: int | str, device_id: str, min_surpluspct: int
    ) -> bool:
        return await self.async_update_configuration_property(
            service_location_id,
            device_id,
            "etc.smart.device.type.car.charger.config.min.excesspct",
            {"Integer": int(min_surpluspct)},
        )

    async def async_set_connector_max_current(
        self, service_location_id: int | str, device_id: str, max_current_a: int
    ) -> bool:
        return await self.async_update_configuration_property(
            service_location_id,
            device_id,
            "etc.smart.device.type.car.charger.config.max.current",
            {"Quantity": {"value": int(max_current_a), "unit": "A"}},
        )

    async def async_start_charging(
        self, service_location_id: int | str, device_id: str, percentage: int = 100
    ) -> bool:
        return await self.async_execute_device_action(
            service_location_id,
            device_id,
            "startCharging",
            self._percentage_limit_payload(percentage),
        )

    async def async_pause_charging(self, service_location_id: int | str, device_id: str) -> bool:
        return await self.async_execute_device_action(
            service_location_id, device_id, "pauseCharging", []
        )

    async def async_stop_charging(self, service_location_id: int | str, device_id: str) -> bool:
        return await self.async_execute_device_action(
            service_location_id,
            device_id,
            "stopCharging",
            [],
        )

    async def async_set_charging_mode(
        self, service_location_id: int | str, device_id: str, mode: str
    ) -> bool:
        mode_up = mode.upper()
        payload = [
            {
                "spec": {
                    "name": "mode",
                    "species": "String",
                    "required": True,
                    "possibleValues": {
                        "values": [
                            {"String": "STANDARD"},
                            {"String": "SMART"},
                            {"String": "SOLAR"},
                        ],
                        "exhaustive": True,
                    },
                },
                "values": [{"String": mode_up}],
            }
        ]
        return await self.async_execute_device_action(
            service_location_id, device_id, "setChargingMode", payload
        )
