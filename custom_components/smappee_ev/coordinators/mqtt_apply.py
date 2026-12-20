"""MQTT merge helpers for Smappee station coordinators."""

from __future__ import annotations

from contextlib import suppress
import logging
from time import time as _now
from typing import Any, cast

from ..const import LED_BRIGHTNESS_PROPERTY
from ..helpers import (
    charging_session_paused,
    percentage_to_current,
    resolve_connector_current_range,
)
from ..models.state import ConnectorState, StationState
from .base import CoordinatorMixin
from .freshness import MqttApplyResult

_LOGGER = logging.getLogger(__name__)


class MqttMixin(CoordinatorMixin):
    """Station MQTT topic parsing and payload merge helpers."""

    @staticmethod
    def _get_any(d: dict[str, Any], *names: str) -> Any:
        for k in names:
            if k in d:
                return d[k]
        low = {kk.lower(): vv for kk, vv in d.items()}
        for k in names:
            v = low.get(k.lower())
            if v is not None:
                return v
        return None

    def _device_uuid_from_topic(self, topic: str) -> str | None:
        """Return device UUID from .../devices/<UUID>/... ; None if not present."""
        marker = "/devices/"
        i = topic.find(marker)
        if i == -1:
            return None
        rest = topic[i + len(marker) :]
        return rest.split("/", 1)[0] if rest else None

    def _property_name_from_topic(self, topic: str) -> str | None:
        """Return property name from .../property/<name> (first segment)."""
        marker = "/property/"
        i = topic.find(marker)
        if i == -1:
            return None
        name = topic[i + len(marker) :]
        return name.split("/", 1)[0] if name else None

    @staticmethod
    def _derive_base_mode(mode: str | None, strategy: str | None) -> str | None:
        """Map raw API mode/strategy to the UI mode (STANDARD/SMART/SOLAR)."""
        m = (mode or "").upper()
        s = (strategy or "").upper()

        if m in ("NORMAL", "PAUSED", "STANDARD"):
            return "STANDARD"
        if s == "EXCESS_ONLY":
            return "SOLAR"
        if s == "SCHEDULES_FIRST_THEN_EXCESS":
            return "SMART"
        if m == "SMART":
            return "SMART"
        return None

    @staticmethod
    def _is_paused(
        raw_mode: str | None,
        charging_state: str | None,
        evse_cause: str | None,
        status_current: str | None = None,
    ) -> bool:
        """Resolve pause state using the same priority as session polling."""
        return charging_session_paused(raw_mode, charging_state, evse_cause, status_current)

    def _sync_base_mode(self, conn: ConnectorState) -> bool:
        """Update derived modes, including clearing an unrecognized mode."""
        base = self._derive_base_mode(conn.raw_charging_mode, conn.optimization_strategy)
        changed = conn.ui_mode_base != base or conn.selected_mode != base
        conn.ui_mode_base = conn.selected_mode = base
        self._record_live_state_fields(conn, ("ui_mode_base", "selected_mode"))
        return changed

    @staticmethod
    def _derive_evcc_letter(iec: str | None, _charging_state: str | None = None) -> str | None:
        if not iec:
            return None
        first = iec.strip()[:1].upper()
        return first if first in ("A", "B", "C", "E", "F") else None

    @staticmethod
    def _evcc_code(letter: str | None) -> int | None:
        return {"A": 0, "B": 1, "C": 2, "E": 3, "F": 4}.get((letter or "").upper())

    def apply_mqtt_connection_change(self, up: bool) -> None:
        data = self.data
        if not data:
            return
        st = data.station
        changed = False
        if up:
            if not getattr(st, "mqtt_connected", False):
                st.mqtt_connected = True
                changed = True
                _LOGGER.info("Station MQTT availability recovered")
        elif getattr(st, "mqtt_connected", None) is not False:
            st.mqtt_connected = False
            changed = True
            _LOGGER.log(
                logging.DEBUG if self.hass.is_stopping is True else logging.INFO,
                "Station MQTT unavailable",
            )

        if changed:
            # Mutated the existing snapshot. Preserve the REST poll deadline so
            # continuous MQTT traffic cannot postpone Dashboard recovery.
            self.async_update_listeners()

    def apply_mqtt_properties(self, topic: str, payload: dict) -> MqttApplyResult:
        """Merge incoming MQTT properties/state in the current snapshot."""
        result = MqttApplyResult()
        data = self.data
        if not data:
            return result

        changed = False

        st = getattr(data, "station", None)
        if st is not None:
            st.last_mqtt_rx = _now()
            if not getattr(st, "mqtt_connected", False):
                st.mqtt_connected = True
                changed = True

        if "/etc/carcharger/acchargingcontroller/" in topic and topic.endswith("/devices/updated"):
            changed |= self._handle_connector_devices_updated(payload)
        elif "/etc/carcharger/acchargingcontroller/" in topic and "/devices/" in topic:
            changed |= self._handle_connector_mqtt(topic, payload)
            uuid = self._device_uuid_from_topic(topic) or payload.get("deviceUUID")
            if (
                "/property/" in topic
                and self._property_name_from_topic(topic) == "chargingstate"
                and isinstance(uuid, str)
                and uuid in data.connectors
                and self._has_charger_state(payload)
            ):
                result.connector(uuid).add("charger_state")
                observation = self._control_observation(payload)
                if observation is not None:
                    result.connector(uuid).add("control_complete")
                    self._complete_control[uuid] = observation
                self._observe_schedule_signal(uuid, payload, complete=observation is not None)
        elif topic.endswith("/power") or topic in (self._power_index_maps_by_topic or {}):
            changed |= self._handle_power(topic, payload, result)
        elif "/etc/chargingstation/acchargingstation/" in topic and topic.endswith("/properties"):
            changed |= self._handle_station_properties(payload)
        elif "/etc/led/acledcontroller/" in topic and topic.endswith("/devices/updated"):
            changed |= self._handle_led_updated(payload)

        changed |= self.measurement_freshness.record(result)
        if changed or any(result.connector_fields.values()):
            self.async_update_listeners()
        return result

    def _observe_schedule_signal(self, uuid: str, payload: dict, *, complete: bool) -> None:
        """Only a complete packet can signal that the optimisation target disappeared."""
        previous = self._schedule_signals.get(uuid, (None, None, None))
        mode = self._get_any(payload, "chargingMode")
        strategy = self._get_any(payload, "optimizationStrategy")
        signal = (
            mode if isinstance(mode, str) and mode.strip() else previous[0],
            strategy if isinstance(strategy, str) and strategy.strip() else previous[1],
            "optimisationTarget" in payload if complete else previous[2],
        )
        self._schedule_signals[uuid] = signal
        if any(old is not None and old != new for old, new in zip(previous, signal, strict=True)):
            self._queue_schedule_refresh(uuid)

    @staticmethod
    def _control_observation(payload: dict[str, Any]) -> dict[str, str] | None:
        """Keep one complete packet separate from retained/merged control fields."""
        iec = payload.get("iecStatus")
        status = payload.get("status")
        values = {
            "iec_status": iec.get("current") if isinstance(iec, dict) else None,
            "status_current": status.get("current") if isinstance(status, dict) else None,
            "charging_mode": payload.get("chargingMode"),
            "optimization_strategy": payload.get("optimizationStrategy"),
            "session_state": payload.get("chargingState"),
        }
        if not all(isinstance(value, str) and value.strip() for value in values.values()):
            return None
        return cast(dict[str, str], values)

    @staticmethod
    def _has_charger_state(payload: dict) -> bool:
        """An empty/unknown payload does not confirm a live charging state."""
        values = {str(key).lower(): value for key, value in payload.items()}
        for key in ("chargingstate", "chargingmode", "optimizationstrategy", "iecstatus"):
            value = values.get(key)
            if isinstance(value, str) and value.strip():
                return True
            if (
                key == "iecstatus"
                and isinstance(value, dict)
                and isinstance(value.get("current"), str)
            ):
                return bool(value["current"].strip())
        status = values.get("status")
        return bool(
            isinstance(status, dict)
            and isinstance(status.get("current"), str)
            and status["current"].strip()
        )

    def _handle_connector_devices_updated(self, payload: dict) -> bool:
        """Process devices/updated for AC charging controller."""
        data = self.data
        if not data:
            return False

        dev_uuid = payload.get("deviceUUID")
        if not dev_uuid or dev_uuid not in data.connectors:
            return False

        conn = data.connectors[dev_uuid]
        changed = False

        if "minimumCurrent" in payload or "maximumCurrent" in payload:
            reported_min = (
                self._as_int(payload.get("minimumCurrent")) if "minimumCurrent" in payload else None
            )
            reported_max = (
                self._as_int(payload.get("maximumCurrent")) if "maximumCurrent" in payload else None
            )
            min_current, max_current = resolve_connector_current_range(
                previous_min=conn.min_current,
                previous_max=conn.max_current,
                reported_min=reported_min,
                reported_max=reported_max,
            )
            # Apply a validated pair in an order that keeps the live object
            # coherent even when two disjoint valid ranges replace each other.
            if min_current > conn.max_current:
                changed |= self._set_if_changed(conn, "max_current", max_current)
                changed |= self._set_if_changed(conn, "min_current", min_current)
            else:
                changed |= self._set_if_changed(conn, "min_current", min_current)
                changed |= self._set_if_changed(conn, "max_current", max_current)

        ccp = payload.get("customConfigurationProperties") or {}
        if isinstance(ccp, dict):
            v = ccp.get("etc.smart.device.type.car.charger.config.min.excesspct")
            v_int = self._as_int(v, None)
            if v_int is not None:
                changed |= self._set_if_changed(conn, "min_surpluspct", v_int)

            grid_support = self._as_int(
                ccp.get("etc.smart.device.type.car.charger.config.max.gridassistanceamps"),
                None,
            )
            if grid_support is not None:
                changed |= self._set_if_changed(conn, "support_grid", grid_support)

            n = ccp.get("etc.smart.device.type.car.charger.smappee.charger.number")
            n_int = None
            if n is not None:
                with suppress(TypeError, ValueError):
                    n_int = int(n)
            if n_int is not None:
                changed |= self._set_if_changed(conn, "connector_number", n_int)

        if "percentageLimit" in payload:
            if (conn.optimization_strategy or "").upper() == "NONE":
                pct = self._as_int(payload.get("percentageLimit"), None)
                if pct is not None:
                    if self._set_if_changed(conn, "selected_percentage_limit", pct):
                        changed = True
                    cur = percentage_to_current(pct, conn.min_current, conn.max_current)
                    changed |= self._set_if_changed(conn, "selected_current_limit", cur)

        return changed

    def _handle_connector_mqtt(self, topic: str, payload: dict) -> bool:
        data = self.data
        if not data:
            return False
        dev_uuid = self._device_uuid_from_topic(topic)
        if not dev_uuid or dev_uuid not in data.connectors:
            return False
        conn: ConnectorState = data.connectors[dev_uuid]

        if topic.endswith("/state"):
            return self._handle_connector_state(conn, payload)

        if "/property/" in topic and self._property_name_from_topic(topic) == "chargingstate":
            changed = self._handle_connector_property_chargingstate(conn, payload, dev_uuid)
            changed |= self._sync_station_availability_from_chargingstate(payload)
            return changed

        return False

    @staticmethod
    def _handle_connector_state(conn: ConnectorState, payload: dict) -> bool:
        changed = False
        cs = payload.get("connectionStatus")
        if cs and str(cs) != getattr(conn, "connection_status", None):
            conn.connection_status = str(cs)
            changed = True
        errs = payload.get("configurationErrors")
        if isinstance(errs, list):
            new_errs = [str(e) for e in errs]
            if new_errs != (conn.configuration_errors or []):
                conn.configuration_errors = new_errs
                changed = True
        return changed

    def _handle_connector_property_chargingstate(
        self, conn: ConnectorState, payload: dict, connector_uuid: str | None = None
    ) -> bool:
        was_active = self._is_session_active(conn)
        changed = False
        changed |= self._merge_cs_primary(conn, payload)
        changed |= self._merge_cs_context(conn, payload)
        changed |= self._merge_cs_modes(conn, payload)
        changed |= self._merge_cs_limits_availability(conn, payload)

        changed |= self._update_evcc(conn)

        changed |= self._apply_session_transition(conn, was_active, connector_uuid)
        return bool(changed)

    @staticmethod
    def _clear_connector_power(conn: ConnectorState) -> bool:
        """Clear stale power/current readings when a charging session ends."""
        changed = False
        for attr, zero in (("power_total", 0), ("power_phases", None), ("current_phases", None)):
            if getattr(conn, attr) not in (zero, None):
                setattr(conn, attr, zero)
                changed = True
        return changed

    def _merge_cs_primary(self, conn: ConnectorState, payload: dict) -> bool:
        v = self._get_any(payload, "chargingState", "chargingstate")
        if not isinstance(v, str) or not v.strip():
            return False
        return cast(bool, self._set_if_changed(conn, "session_state", v))

    def _merge_cs_context(self, conn: ConnectorState, payload: dict) -> bool:
        changed = False

        status_obj = self._get_any(payload, "status")
        if isinstance(status_obj, dict):
            evse_cur = status_obj.get("current")
            changed |= self._set_if_changed(
                conn, "session_cause", str(evse_cur) if evse_cur else None
            )
            changed |= self._set_if_changed(
                conn, "status_current", str(evse_cur) if evse_cur else None
            )
            sbc = status_obj.get("stoppedByCloud")
            changed |= self._set_if_changed(
                conn, "stopped_by_cloud", bool(sbc) if sbc is not None else None
            )

        iec_obj = self._get_any(payload, "iecStatus", "iecstatus")
        iec_cur = iec_obj.get("current") if isinstance(iec_obj, dict) else iec_obj
        changed |= self._set_if_changed(conn, "iec_status", str(iec_cur) if iec_cur else None)

        return cast(bool, changed)

    def _merge_cs_limits_availability(self, conn: ConnectorState, payload: dict) -> bool:
        changed = False

        pct_raw = self._get_any(payload, "percentageLimit", "percentagelimit")
        if pct_raw is not None:
            if (conn.optimization_strategy or "").upper() == "NONE":
                pct = self._as_int(pct_raw, conn.selected_percentage_limit)
                if pct is not None:
                    if self._set_if_changed(conn, "selected_percentage_limit", pct):
                        changed = True
                    cur = percentage_to_current(pct, conn.min_current, conn.max_current)
                    changed |= self._set_if_changed(conn, "selected_current_limit", cur)

        avail = self._get_any(payload, "available")
        if avail is not None:
            changed |= self._set_if_changed(conn, "available", bool(avail))

        return changed

    def _sync_station_availability_from_chargingstate(self, payload: dict) -> bool:
        """Mirror MQTT chargingstate.available to the station-level availability switch."""
        data = self.data
        if not data:
            return False

        avail = self._get_any(payload, "available")
        if avail is None:
            return False

        return cast(bool, self._set_if_changed(data.station, "available", bool(avail)))

    def _merge_cs_modes(self, conn: ConnectorState, payload: dict) -> bool:
        changed = False
        mode = self._get_any(payload, "chargingMode", "chargingmode")
        strategy = self._get_any(payload, "optimizationStrategy", "optimizationstrategy")
        mode_present = any(key.lower() == "chargingmode" for key in payload)
        strategy_present = any(key.lower() == "optimizationstrategy" for key in payload)
        for present, attr, value in (
            (mode_present, "raw_charging_mode", mode),
            (strategy_present, "optimization_strategy", strategy),
        ):
            if present:
                normalized = str(value) if value is not None else None
                if getattr(conn, attr) != normalized:
                    setattr(conn, attr, normalized)
                    changed = True
                self._record_live_state_fields(conn, (attr,))

        if mode_present or strategy_present:
            changed |= self._sync_base_mode(conn)
        paused = self._is_paused(
            conn.raw_charging_mode, conn.session_state, conn.session_cause, conn.status_current
        )
        changed |= self._set_if_changed(
            conn,
            "paused",
            paused,
            confirm=self._has_charger_state(payload) or isinstance(payload.get("status"), dict),
        )
        return cast(bool, changed)

    def _update_evcc(self, conn: ConnectorState) -> bool:
        new_letter = self._derive_evcc_letter(conn.iec_status)
        if new_letter is None:
            return False
        changed = self._set_if_changed(conn, "evcc_state", new_letter)
        new_code = self._evcc_code(new_letter)
        changed |= self._set_if_changed(conn, "evcc_state_code", new_code)
        return cast(bool, changed)

    def _handle_station_properties(self, payload: dict) -> bool:
        changed = False
        station: StationState = self.data.station
        if "available" in payload:
            avail = bool(payload["available"])
            changed |= self._set_if_changed(station, "available", avail)
        if "ledBrightness" in payload:
            new_bri = self._as_int(payload.get("ledBrightness"))
            changed |= self._set_if_changed(station, "led_brightness", new_bri)
        return changed

    def _handle_led_updated(self, payload: dict) -> bool:
        """Parse LED controller 'devices/updated' and update station.led_brightness."""
        vals = payload.get("configurationPropertyValues") or []
        if not isinstance(vals, list):
            return False

        new_bri = None
        for item in vals:
            if isinstance(item, dict) and item.get("propertySpecName") == LED_BRIGHTNESS_PROPERTY:
                new_bri = self._as_int(item.get("value"))
                break

        if new_bri is None:
            return False

        station = self.data.station
        return cast(bool, self._set_if_changed(station, "led_brightness", new_bri))
