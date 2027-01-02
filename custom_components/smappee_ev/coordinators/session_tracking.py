"""Active charging session tracking helpers for Smappee station coordinators."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timedelta
import logging
from time import time as _now
from typing import TYPE_CHECKING, Any

from aiohttp import ClientError
from homeassistant.core import CALLBACK_TYPE
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from ..api.errors import SmappeeError
from ..helpers import anonymize_uuid, charging_session_paused, charging_session_phase
from ..models.state import ConnectorState, IntegrationData, RecentSession
from ..sessions import find_connector_session, session_is_open
from .base import CoordinatorMixin

if TYPE_CHECKING:
    from ..api.device_handle import SmappeeDeviceHandle

_LOGGER = logging.getLogger(__name__)

SESSION_START_REFRESH_DELAY = 20
# Waits between further attempts while the Dashboard does not list the session yet.
SESSION_START_RETRY_DELAYS = (40, 60)
SESSION_RESUME_MIN_REFRESH_INTERVAL = 30
SESSION_ACTIVE_REFRESH_INTERVAL = 5 * 60
SESSION_PAUSED_REFRESH_INTERVAL = 15 * 60
SESSION_MIN_REFRESH_INTERVAL = 2 * 60
SESSION_EXPLICIT_MIN_REFRESH_INTERVAL = 10
SESSION_FINAL_REFRESH_DELAYS = (30, 2 * 60, 5 * 60)


class SessionTrackingMixin(CoordinatorMixin):
    """Recent-session refresh and active-session tracking helpers."""

    _last_session_api_attempt: float
    _session_refresh_task: asyncio.Task[None] | None
    _session_refresh_unsub: CALLBACK_TYPE | None
    _session_start_refresh_unsubs: dict[str | None, list[CALLBACK_TYPE]]
    _paused_session_connectors: set[str | None]
    _session_active_loop_unsub: CALLBACK_TYPE | None
    _session_active_loop_interval: int | None

    def _log_connector_session_transition(
        self, uuid: str, available: bool, err: Exception | None = None
    ) -> None:
        """Log connector session endpoint reachability only when it changes."""
        previous = self._connector_session_available.get(uuid)
        if previous is available:
            if not available and err is not None:
                _LOGGER.debug(
                    "Connector %s session fetch still failing: %s", anonymize_uuid(uuid), err
                )
            return

        self._connector_session_available[uuid] = available
        if available:
            if previous is False:
                _LOGGER.info("Connector %s session fetch recovered", anonymize_uuid(uuid))
            return

        if err is not None:
            _LOGGER.warning("Connector %s session fetch failed: %s", anonymize_uuid(uuid), err)

    def _cancel_session_refresh(self) -> None:
        """Cancel one-shot delayed session refresh."""
        if self._session_refresh_unsub is None:
            return

        unsub = self._session_refresh_unsub
        self._session_refresh_unsub = None
        with suppress(RuntimeError):
            unsub()

    def _is_session_active(self, conn: ConnectorState) -> bool:
        phase = charging_session_phase(conn.session_state, conn.status_current, conn.session_cause)
        if phase is not None:
            return phase != "finished"
        return (conn.raw_charging_mode or "").strip().upper() == "PAUSED" or bool(conn.paused)

    def _is_session_paused(self, conn: ConnectorState) -> bool:
        return charging_session_paused(
            conn.raw_charging_mode,
            conn.session_state,
            conn.session_cause,
            conn.status_current,
            fallback=conn.paused,
        )

    def _is_session_finished(self, conn: ConnectorState) -> bool:
        return (
            charging_session_phase(conn.session_state, conn.status_current, conn.session_cause)
            == "finished"
        )

    def _active_session_connectors(
        self, snapshot: IntegrationData | None = None
    ) -> list[ConnectorState]:
        """Return active connectors of the published state, or of a pending snapshot."""
        data = snapshot if snapshot is not None else self.data
        if not data:
            return []
        return [conn for conn in data.connectors.values() if self._is_session_active(conn)]

    def _session_loop_interval(self, snapshot: IntegrationData | None = None) -> int:
        active = self._active_session_connectors(snapshot)
        if active and all(self._is_session_paused(conn) for conn in active):
            return SESSION_PAUSED_REFRESH_INTERVAL
        return SESSION_ACTIVE_REFRESH_INTERVAL

    def _sync_session_tracking_from_current_state(self) -> None:
        if self._active_session_connectors():
            self._ensure_active_session_loop()

    def _apply_session_transition(
        self,
        conn: ConnectorState,
        was_active: bool,
        connector_uuid: str | None,
        *,
        snapshot: IntegrationData | None = None,
    ) -> bool:
        """Apply the consequences of a session-state change from MQTT or REST.

        ``conn`` already carries the new state. Pass ``snapshot`` when it belongs
        to data that has not been published yet. Returns whether readings changed.
        """
        changed = False
        if was_active and not self._is_session_active(conn):
            changed = bool(self._clear_connector_power(conn))
        self._handle_session_tracking_transition(
            conn, was_active, connector_uuid, snapshot=snapshot
        )
        return changed

    def _mqtt_reports_charger_state(self, connector_uuid: str) -> bool:
        """Return True while MQTT is the live source of this connector's state."""
        return bool(
            self.mqtt_transport_connected
            and self.measurement_freshness.is_fresh("charger_state", connector_uuid)
        )

    def _apply_rest_session_transitions(
        self, previous: IntegrationData | None, data: IntegrationData
    ) -> None:
        """Let a REST poll start or end a session only while MQTT cannot.

        With live MQTT charger state the poll keeps its historical behaviour, so
        a delayed REST response can never start or end a session by itself.
        """
        if previous is None:
            return
        for uuid, conn in data.connectors.items():
            prev = previous.connectors.get(uuid)
            if prev is None or self._mqtt_reports_charger_state(uuid):
                continue
            was_active = self._is_session_active(prev)
            if was_active != self._is_session_active(conn):
                self._apply_session_transition(conn, was_active, uuid, snapshot=data)

    def _handle_session_tracking_transition(
        self,
        conn: ConnectorState,
        was_active: bool,
        connector_uuid: str | None,
        *,
        snapshot: IntegrationData | None = None,
    ) -> None:
        if not self._session_tracking_started:
            return

        is_active = self._is_session_active(conn)
        was_paused = connector_uuid in self._paused_session_connectors
        is_paused = is_active and self._is_session_paused(conn)
        if is_paused:
            self._paused_session_connectors.add(connector_uuid)
        else:
            self._paused_session_connectors.discard(connector_uuid)

        if is_active:
            self._cancel_connector_final_session_refreshes(connector_uuid)
            self._ensure_active_session_loop(snapshot)

            if not was_active:
                # Cars can follow each other closely: the previous session's final
                # refresh must not hold back the query for the new session.
                self._schedule_start_session_refreshes(connector_uuid, minimum_interval=0)
            elif (
                was_paused
                and not is_paused
                and not session_is_open(self._known_session(connector_uuid))
            ):
                # The charger was already paused before the session itself began.
                self._schedule_start_session_refreshes(
                    connector_uuid, minimum_interval=SESSION_RESUME_MIN_REFRESH_INTERVAL
                )
            return

        self._cancel_connector_start_session_refreshes(connector_uuid)

        if was_active or self._is_session_finished(conn):
            if not self._active_session_connectors(snapshot):
                self._cancel_active_session_loop()
            self._schedule_final_session_refreshes(connector_uuid)

    def _ensure_active_session_loop(self, snapshot: IntegrationData | None = None) -> None:
        """Start periodic session refresh while a charging session is active."""
        if self._shutting_down:
            return

        interval = self._session_loop_interval(snapshot)

        if self._session_active_loop_unsub is not None:
            if self._session_active_loop_interval == interval:
                return
            self._cancel_active_session_loop()

        self._session_active_loop_interval = interval

        async def _refresh_active_session(_now: datetime) -> None:
            if self._shutting_down:
                self._cancel_active_session_loop()
                return

            if not self._active_session_connectors():
                self._cancel_active_session_loop()
                return

            await self._async_refresh_recent_sessions("active session interval")

            if not self._active_session_connectors():
                self._cancel_active_session_loop()
                return

            new_interval = self._session_loop_interval()
            if new_interval != self._session_active_loop_interval:
                self._ensure_active_session_loop()

        self._session_active_loop_unsub = async_track_time_interval(
            self.hass,
            _refresh_active_session,
            timedelta(seconds=interval),
        )

    def _cancel_active_session_loop(self) -> None:
        """Cancel periodic active-session refresh."""
        if self._session_active_loop_unsub is not None:
            unsub = self._session_active_loop_unsub
            self._session_active_loop_unsub = None
            with suppress(RuntimeError):
                unsub()

        self._session_active_loop_interval = None

    def _known_session(self, connector_uuid: str | None) -> dict[str, Any]:
        """Return the connector's newest session from the last query."""
        client = self.connector_clients.get(connector_uuid)
        if connector_uuid is None or client is None or not self.data:
            return {}
        return find_connector_session(
            self.data.recent_sessions,
            connector_uuid,
            client,
            only_connector=len(self.connector_clients) == 1,
        )[0]

    def _schedule_start_session_refreshes(
        self, connector_uuid: str | None, *, minimum_interval: float
    ) -> None:
        """Query a new session soon, and again while the Dashboard does not list it."""
        self._cancel_connector_start_session_refreshes(connector_uuid)
        if self._shutting_down:
            return

        def session_key() -> tuple[object, object]:
            session = self._known_session(connector_uuid)
            return session.get("id"), session.get("from")

        # The list may still show the previous session as running.
        previous = session_key()
        retry_delays = iter(SESSION_START_RETRY_DELAYS)
        # This list also identifies the series: a newer one replaces it.
        unsubs: list[CALLBACK_TYPE] = []
        self._session_start_refresh_unsubs[connector_uuid] = unsubs

        async def _refresh(_now: datetime) -> None:
            if self._session_start_refresh_unsubs.get(connector_uuid) is not unsubs:
                return
            unsubs.clear()
            await self._async_refresh_recent_sessions(
                f"connector {anonymize_uuid(connector_uuid) or '?'} active",
                minimum_interval=minimum_interval,
            )
            if self._session_start_refresh_unsubs.get(connector_uuid) is not unsubs:
                return
            found = session_key() != previous and session_is_open(
                self._known_session(connector_uuid)
            )
            delay = None if found else next(retry_delays, None)
            if delay is None:
                del self._session_start_refresh_unsubs[connector_uuid]
                return
            unsubs.append(async_call_later(self.hass, delay, _refresh))

        unsubs.append(async_call_later(self.hass, SESSION_START_REFRESH_DELAY, _refresh))

    def _cancel_connector_start_session_refreshes(self, connector_uuid: str | None) -> None:
        """Cancel one connector's queries for a new session."""
        for unsub in self._session_start_refresh_unsubs.pop(connector_uuid, []):
            with suppress(RuntimeError, ValueError):
                unsub()

    def _cancel_start_session_refreshes(self) -> None:
        """Cancel all queries for new sessions."""
        for connector_uuid in list(self._session_start_refresh_unsubs):
            self._cancel_connector_start_session_refreshes(connector_uuid)

    def _schedule_final_session_refreshes(self, connector_uuid: str | None) -> None:
        """Schedule final delayed refreshes after a charging session ends."""
        if self._shutting_down or connector_uuid in self._session_final_refresh_scheduled:
            return

        # Keep the completion marker after the timers run, until a new session
        # starts. Repeated terminal messages must not restart these deadlines.
        self._session_final_refresh_scheduled.add(connector_uuid)
        unsubs: list[CALLBACK_TYPE] = []
        self._session_final_refresh_unsubs[connector_uuid] = unsubs

        for delay in SESSION_FINAL_REFRESH_DELAYS:
            unsub_holder: dict[str, CALLBACK_TYPE] = {}

            async def _refresh(
                _now: datetime,
                delay: int = delay,
                unsub_holder: dict[str, CALLBACK_TYPE] = unsub_holder,
            ) -> None:
                unsub = unsub_holder.get("unsub")
                if (
                    self._shutting_down
                    or self._session_final_refresh_unsubs.get(connector_uuid) is not unsubs
                ):
                    return
                if unsub is not None:
                    with suppress(ValueError):
                        unsubs.remove(unsub)
                if not unsubs:
                    self._session_final_refresh_unsubs.pop(connector_uuid, None)

                await self._async_refresh_recent_sessions(
                    f"connector {anonymize_uuid(connector_uuid) or '?'} finalizing after {delay}s",
                    force=True,
                )

            unsub = async_call_later(self.hass, delay, _refresh)
            unsub_holder["unsub"] = unsub
            unsubs.append(unsub)

    def _cancel_connector_final_session_refreshes(self, connector_uuid: str | None) -> None:
        """Cancel one connector's deadlines without touching another session."""
        for unsub in self._session_final_refresh_unsubs.pop(connector_uuid, []):
            with suppress(RuntimeError, ValueError):
                unsub()
        self._session_final_refresh_scheduled.discard(connector_uuid)

    def _cancel_final_session_refreshes(self) -> None:
        """Cancel all final delayed session refresh callbacks."""
        for connector_uuid in list(self._session_final_refresh_unsubs):
            self._cancel_connector_final_session_refreshes(connector_uuid)
        self._session_final_refresh_scheduled.clear()

    def _schedule_session_refresh(self, reason: str, *, delay: int, force: bool = False) -> None:
        """Schedule one delayed recent-session refresh."""
        if self._shutting_down:
            return

        self._cancel_session_refresh()

        async def _refresh(_now: datetime) -> None:
            self._session_refresh_unsub = None

            if self._shutting_down:
                return

            await self._async_refresh_recent_sessions(reason, force=force)

        self._session_refresh_unsub = async_call_later(self.hass, delay, _refresh)

    async def _async_get_recent_sessions(self) -> list[RecentSession]:
        """Fetch recent charging sessions from the connector endpoints."""
        pairs = list(self.connector_clients.items())
        if not pairs:
            _LOGGER.warning("Skipping recent session refresh: no connector clients available")
            return []

        # The endpoint is station-scoped. Multiple connectors on one station
        # must share one request and must not duplicate the returned sessions.
        groups: dict[str, list[tuple[str, SmappeeDeviceHandle]]] = {}
        for uuid, client in pairs:
            serial = getattr(client, "charging_station_serial", None) or getattr(
                client, "serial", None
            )
            key = serial if isinstance(serial, str) and serial else uuid
            groups.setdefault(key, []).append((uuid, client))
        station_groups = list(groups.values())
        results = await asyncio.gather(
            *(group[0][1].async_get_recent_sessions() for group in station_groups),
            return_exceptions=True,
        )
        sessions: list[RecentSession] = []
        errors: list[tuple[str, Exception]] = []

        for group, result in zip(station_groups, results, strict=True):
            if isinstance(result, BaseException):
                if isinstance(result, asyncio.CancelledError):
                    raise result
                if isinstance(result, ConfigEntryAuthFailed):
                    raise result
                if isinstance(result, Exception):
                    for connector_uuid, _client in group:
                        errors.append((connector_uuid, result))
                        self._log_connector_session_transition(connector_uuid, False, result)
                    continue
                raise result
            for connector_uuid, _client in group:
                self._session_query_success[str(connector_uuid)] = _now()
                self._log_connector_session_transition(connector_uuid, True)
            sessions.extend(session for session in result if isinstance(session, dict))

        if errors and len(errors) == len(pairs):
            raise errors[0][1]
        return sessions

    async def _async_refresh_recent_sessions(
        self, reason: str, *, force: bool = False, minimum_interval: float | None = None
    ) -> None:
        """Share an in-flight query, including with explicit entity updates."""
        if self._is_stopping:
            return
        task = self._session_refresh_task
        if task is None or task.done():
            task = self.hass.async_create_background_task(
                self._async_run_session_refresh(
                    reason, force=force, minimum_interval=minimum_interval
                ),
                "Smappee recent session refresh",
            )
            self._session_refresh_task = task
            task.add_done_callback(self._log_background_task_exception)
        try:
            # Cancelling one service call must not cancel a query shared by others.
            await asyncio.shield(task)
        finally:
            if task.done() and self._session_refresh_task is task:
                self._session_refresh_task = None

    async def _async_run_session_refresh(
        self, reason: str, *, force: bool, minimum_interval: float | None
    ) -> None:
        if self._session_refresh_lock.locked():
            _LOGGER.debug("Skipping recent session refresh; previous refresh still running")
            return

        async with self._session_refresh_lock:
            now = _now()
            interval = minimum_interval
            if interval is None:
                interval = 0 if force else SESSION_MIN_REFRESH_INTERVAL
            if now - self._last_session_api_attempt < interval:
                _LOGGER.debug("Skipping recent session refresh for %s; throttled", reason)
                return
            self._last_session_api_attempt = now

            try:
                recent_sessions = await self._async_get_recent_sessions()
            except ConfigEntryAuthFailed:
                self._start_background_reauth()
                return
            except (SmappeeError, TimeoutError, ClientError, RuntimeError) as err:
                _LOGGER.warning("Recent session refresh failed for %s: %s", reason, err)
                return

            if self.data:
                self.data.recent_sessions = recent_sessions
                self.async_update_listeners()
            _LOGGER.debug("Recent sessions refreshed for %s", reason)
