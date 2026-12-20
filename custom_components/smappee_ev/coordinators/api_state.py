"""Station REST/API fetch and merge helpers for Smappee coordinators."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass, replace
import logging
from typing import Any

from aiohttp import ClientError
from homeassistant.exceptions import ConfigEntryAuthFailed

from ..api.device_handle import SmappeeDeviceHandle, SmartDeviceRequests
from ..api.errors import SmappeeError
from ..const import DEFAULT_MAX_CURRENT, DEFAULT_MIN_CURRENT
from ..helpers import (
    anonymize_uuid,
    charging_session_paused,
    dashboard_property_value,
    percentage_to_current,
    resolve_connector_current_range,
)
from ..models.state import ConnectorState, DashboardObject, StationState
from .base import CoordinatorMixin

_LOGGER = logging.getLogger(__name__)


def _dict_items(value: object) -> list[dict]:
    """Return the object entries of an API list; null or malformed data yields none."""
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def _spec_name(prop: dict) -> object:
    spec = prop.get("spec")
    return spec.get("name") if isinstance(spec, dict) else None


@dataclass(frozen=True, slots=True)
class ConnectorRestSnapshot:
    """Connector REST state with the bounds exactly as reported by the API.

    ``ConnectorState`` always contains a valid range for runtime consumers. The
    optional reported bounds keep a missing REST property distinguishable from
    an explicitly reported default until the snapshot is merged.
    """

    state: ConnectorState
    reported_min_current: int | None
    reported_max_current: int | None
    # The raw smartdevice payload, kept for diagnostics only.
    payload: DashboardObject | None = None


class StationApiMixin(CoordinatorMixin):
    """REST/API reachability, fetching, and merge helpers."""

    _station_api_available: bool | None
    _connector_api_available: dict[str, bool]

    def _log_connector_api_transition(
        self, uuid: str, available: bool, err: Exception | None = None
    ) -> None:
        """Log connector REST reachability only when it changes."""
        previous = self._connector_api_available.get(uuid)
        if previous is available:
            if not available and err is not None:
                _LOGGER.debug("Connector %s update still failing: %s", anonymize_uuid(uuid), err)
            return

        self._connector_api_available[uuid] = available
        if available:
            if previous is False:
                _LOGGER.info("Connector %s update recovered", anonymize_uuid(uuid))
            return

        if err is not None:
            _LOGGER.warning(
                "Connector %s update failed; marking unavailable: %s", anonymize_uuid(uuid), err
            )

    def _log_station_api_transition(self, available: bool, err: Exception | None = None) -> None:
        """Log station REST reachability only when it changes."""
        previous = self._station_api_available
        if previous is available:
            if not available and err is not None:
                _LOGGER.debug("Station update still failing: %s", err)
            return

        self._station_api_available = available
        if available:
            if previous is False:
                _LOGGER.info("Station update recovered")
            return

        if err is not None:
            _LOGGER.warning("Station update failed; marking unavailable: %s", err)

    @staticmethod
    def _merge_station_rest_state(prev: StationState | None, rest: StationState) -> StationState:
        """Merge REST station fields into the previous MQTT-rich station state.

        The smart-device list is scanned for the whole service location, so its
        LED brightness is not tied to this station. The Dashboard station
        details are. Once they have identified this station's LED, the Dashboard
        owns the brightness together with MQTT and commands, and the poll only
        supplies a value while none is known. Two remote reads then never write
        the same field, so their completion order cannot matter.
        """
        if prev is None:
            return rest
        dashboard_owns_led = (
            prev.dashboard_led_device_id is not None and prev.led_brightness is not None
        )
        return replace(
            prev,
            led_brightness=prev.led_brightness
            if dashboard_owns_led or rest.led_brightness is None
            else rest.led_brightness,
            dashboard_led_device_id=prev.dashboard_led_device_id,
            api_available=rest.api_available,
        )

    @staticmethod
    def _rest_selected_current_limit(
        prev: ConnectorState,
        rest: ConnectorState,
        min_current: int,
        max_current: int,
    ) -> float | None:
        """Derive the Ampere setpoint from the polled percentage limit.

        REST only exposes ``percentageLimit``, so without this a stale
        MQTT-derived ``selected_current_limit`` could never be corrected by a
        poll. Mirrors the MQTT gate: the percentage only drives the setpoint
        while the connector runs without an optimization strategy.
        """
        if (prev.optimization_strategy or "").upper() != "NONE":
            return prev.selected_current_limit
        if rest.selected_percentage_limit is None:
            return prev.selected_current_limit
        return percentage_to_current(rest.selected_percentage_limit, min_current, max_current)

    @staticmethod
    def _merge_connector_rest_state(
        prev: ConnectorState | None,
        rest: ConnectorState | ConnectorRestSnapshot,
        *,
        keep_session_state: bool = False,
    ) -> ConnectorState:
        """Merge REST connector fields into the previous MQTT-rich connector state.

        ``keep_session_state`` preserves the previous session state while MQTT
        reports it live. It is the only polled field that decides whether a
        session is active; status and cause are never read from REST.
        """
        if isinstance(rest, ConnectorRestSnapshot):
            rest_state = rest.state
            reported_min = rest.reported_min_current
            reported_max = rest.reported_max_current
        else:
            # Direct ConnectorState callers represent a complete REST range.
            rest_state = rest
            reported_min = rest.min_current
            reported_max = rest.max_current

        min_current, max_current = resolve_connector_current_range(
            previous_min=prev.min_current if prev is not None else None,
            previous_max=prev.max_current if prev is not None else None,
            reported_min=reported_min,
            reported_max=reported_max,
        )
        if prev is None:
            if (min_current, max_current) == (
                rest_state.min_current,
                rest_state.max_current,
            ):
                return rest_state
            return replace(rest_state, min_current=min_current, max_current=max_current)
        merged = replace(
            prev,
            connector_number=rest_state.connector_number,
            session_state=prev.session_state
            if keep_session_state or rest_state.session_state == "Initialize"
            else rest_state.session_state,
            selected_current_limit=StationApiMixin._rest_selected_current_limit(
                prev, rest_state, min_current, max_current
            ),
            selected_percentage_limit=rest_state.selected_percentage_limit
            if rest_state.selected_percentage_limit is not None
            else prev.selected_percentage_limit,
            min_current=min_current,
            max_current=max_current,
            min_surpluspct=rest_state.min_surpluspct
            if rest_state.min_surpluspct is not None
            else prev.min_surpluspct,
            support_grid=rest_state.support_grid
            if rest_state.support_grid is not None
            else prev.support_grid,
            api_available=rest_state.api_available,
            rest_session_state=rest_state.rest_session_state,
        )
        merged.paused = charging_session_paused(
            merged.raw_charging_mode,
            merged.session_state,
            merged.session_cause,
            merged.status_current,
            fallback=merged.paused,
        )
        return merged

    async def _fetch_station_state(
        self, client: SmappeeDeviceHandle, *, requests: SmartDeviceRequests | None = None
    ) -> StationState:
        """Read LED brightness by scanning all smartdevices for the station."""
        led_brightness: int | None = None
        try:
            devices = await client.async_get_smartdevices(requests=requests)
            if devices is None:
                err = RuntimeError("smartdevice list request returned no data")
                self._log_station_api_transition(False, err)
                return StationState(led_brightness=led_brightness, api_available=False)
            # Other smart devices at the location must not break the station update.
            for dev in _dict_items(devices):
                for prop in _dict_items(dev.get("configurationProperties")):
                    if (
                        _spec_name(prop)
                        == "etc.smart.device.type.car.charger.led.config.brightness"
                    ):
                        val = dashboard_property_value(prop)
                        if val is not None:
                            with suppress(TypeError, ValueError):
                                led_brightness = int(val)
                        break
            self._log_station_api_transition(True)
        except asyncio.CancelledError:
            raise
        except ConfigEntryAuthFailed:
            raise
        except (SmappeeError, TimeoutError, ClientError, RuntimeError) as err:
            self._log_station_api_transition(False, err)
            return StationState(led_brightness=led_brightness, api_available=False)

        return StationState(led_brightness=led_brightness, api_available=True)

    async def _fetch_connector_state(
        self, client: SmappeeDeviceHandle, *, requests: SmartDeviceRequests | None = None
    ) -> ConnectorRestSnapshot:
        """Read one connector's properties/config from its smartdevice."""
        session_state = "Initialize"
        rest_session_state: str | None = None
        selected_percentage: int | None = None
        reported_min_current: int | None = None
        reported_max_current: int | None = None
        min_surpluspct: int | None = None
        support_grid: int | None = None

        data = await client.async_get_smartdevice(client.smart_device_id, requests=requests)
        if data is None:
            raise RuntimeError(f"smartdevice fetch {client.smart_device_id} returned no data")

        for prop in _dict_items(data.get("properties")):
            name = _spec_name(prop)
            val: Any = prop.get("value")
            if name == "chargingState":
                session_state = val or session_state
                if val and val != "Initialize":
                    rest_session_state = str(val)
            elif name == "percentageLimit":
                with suppress(TypeError, ValueError):
                    selected_percentage = int(val)

        for prop in _dict_items(data.get("configurationProperties")):
            name = _spec_name(prop)
            val = dashboard_property_value(prop)
            if name == "etc.smart.device.type.car.charger.config.max.current":
                with suppress(TypeError, ValueError):
                    reported_max_current = int(val)
            elif name == "etc.smart.device.type.car.charger.config.min.current":
                with suppress(TypeError, ValueError):
                    reported_min_current = int(val)
            elif name == "etc.smart.device.type.car.charger.config.min.excesspct":
                if val is not None:
                    with suppress(TypeError, ValueError):
                        min_surpluspct = int(val)
            elif name == "etc.smart.device.type.car.charger.config.max.gridassistanceamps":
                with suppress(TypeError, ValueError):
                    support_grid = int(val)

        return ConnectorRestSnapshot(
            state=ConnectorState(
                connector_number=getattr(client, "connector_number", 1),
                session_state=session_state,
                selected_current_limit=None,
                selected_percentage_limit=selected_percentage,
                min_current=reported_min_current
                if reported_min_current is not None
                else DEFAULT_MIN_CURRENT,
                max_current=reported_max_current
                if reported_max_current is not None
                else DEFAULT_MAX_CURRENT,
                min_surpluspct=min_surpluspct,
                support_grid=support_grid,
                api_available=True,
                rest_session_state=rest_session_state,
            ),
            reported_min_current=reported_min_current,
            reported_max_current=reported_max_current,
            payload=data,
        )
