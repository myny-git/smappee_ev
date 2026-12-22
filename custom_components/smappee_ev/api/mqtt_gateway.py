# custom_components/smappee_ev/api/mqtt_gateway.py
from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
import json
import logging
import re
import ssl
import time
from typing import Any

from aiomqtt import Client, MqttError

from ..const import (
    MQTT_HEARTBEAT_TOPIC_SUFFIX,
    MQTT_HOST,
    MQTT_PORT_TLS,
    MQTT_QOS_AT_LEAST_ONCE,
    MQTT_RECONNECT_INITIAL_BACKOFF,
    MQTT_RECONNECT_MAX_BACKOFF,
    MQTT_STABLE_CONNECTION_SEC,
    MQTT_TRACK_INTERVAL_SEC,
    MQTT_TRACKING_TYPE_RT_VALUES,
)
from ..helpers import anonymize_uuid
from .output_mqtt import OutputSubscription, TopicSearch, topic_shape

_LOGGER = logging.getLogger(__name__)
_TOPIC_SECRET_RE = re.compile(r"(servicelocation/)([^/]+)(/)")
_DEVICE_TOPIC_SECRET_RE = re.compile(r"(devices/)([^/]+)(/)")
_ON_PROPERTIES_PARSE_ERRORS = (
    RuntimeError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
)
_JSON_CONTENT_PARSE_ERRORS = (json.JSONDecodeError, TypeError)


def redact_mqtt_topic(topic: str) -> str:
    """Redact sensitive UUIDs from MQTT topics using stable anonymization."""

    def replacer(match: re.Match[str]) -> str:
        prefix = match.group(1)
        uuid = match.group(2)
        suffix = match.group(3)
        if uuid in {"+", "#"}:
            return match.group(0)

        return f"{prefix}{anonymize_uuid(uuid)}{suffix}"

    if "/outputmodule/" in topic:
        return topic_shape(topic)
    return _DEVICE_TOPIC_SECRET_RE.sub(replacer, _TOPIC_SECRET_RE.sub(replacer, topic))


def _backoff_after_connection(backoff: float, subscribed_at: float | None) -> float:
    """Start over at the initial delay only after a connection that stayed up.

    A connection that subscribes and then drops at once keeps growing the delay,
    so a recurring failure cannot turn into a fast reconnect loop.
    """
    if subscribed_at is not None and time.monotonic() - subscribed_at >= MQTT_STABLE_CONNECTION_SEC:
        return MQTT_RECONNECT_INITIAL_BACKOFF
    return backoff


class SmappeeMqtt:
    """Lightweight MQTT client for Smappee live updates."""

    def __init__(
        self,
        *,
        service_location_uuid: str | None,
        client_id: str,
        serial_number: str,
        on_properties: Callable[[str, dict], None],
        service_location_id: int | str,
        service_location_uuids: list[str] | None = None,
        service_location_ids_by_uuid: dict[str, int | str] | None = None,
        on_connection_change: Callable[[bool], None] | None = None,
        mqtt_specs: list[Any] | None = None,
        tracking_serials: dict[str, str] | None = None,
    ) -> None:
        slus = service_location_uuids or ([service_location_uuid] if service_location_uuid else [])
        self._slus = tuple(dict.fromkeys(str(slu) for slu in slus if slu))
        self._slu = self._slus[0] if self._slus else service_location_uuid
        self._slu_ids = service_location_ids_by_uuid or {}
        self._client_id = client_id
        self._serial = serial_number
        self._tracking_serials = tracking_serials
        self._on_properties = on_properties
        self._slu_id = service_location_id
        self._on_conn = on_connection_change
        self._mqtt_specs = mqtt_specs or []
        self._mqtt_username = self._first_spec_attr("username") or service_location_uuid
        self._mqtt_password = self._first_spec_attr("password") or service_location_uuid

        self._client: Client | None = None
        self._output_handlers: dict[str, OutputSubscription] = {}
        self._output_tasks: set[asyncio.Task[None]] = set()
        self._stop = asyncio.Event()
        self._start_task: asyncio.Task | None = None
        self._runner_task: asyncio.Task | None = None
        self._track_task: asyncio.Task | None = None
        self._mqtt_was_connected: bool | None = None
        self._routing_diagnostics: object | None = None

    # ---------- helpers ----------

    def _first_spec_attr(self, attr: str) -> str | None:
        for spec in self._mqtt_specs:
            value = getattr(spec, attr, None)
            if value:
                return str(value)
        return None

    def _spec_topic(self, spec: Any) -> str | None:
        topic = getattr(spec, "topic", None)
        if topic is None and isinstance(spec, dict):
            topic = spec.get("topic")
        text = str(topic).strip() if topic is not None else ""
        return text or None

    @staticmethod
    def _to_text(raw: object) -> str:
        dec = getattr(raw, "decode", None)
        if callable(dec):
            try:
                decoded = dec("utf-8", "ignore")
                if isinstance(decoded, str):
                    return decoded
            except (TypeError, UnicodeDecodeError) as err:
                _LOGGER.debug("decode() failed on payload: %s", err)

        tob = getattr(raw, "tobytes", None)
        if callable(tob):
            try:
                data = tob()
                if isinstance(data, bytes | bytearray | memoryview):
                    return bytes(data).decode("utf-8", "ignore")
            except (TypeError, AttributeError, ValueError, UnicodeDecodeError) as err:
                _LOGGER.debug("tobytes()/decode failed on payload: %s", err)

        if isinstance(raw, str):
            return raw

        return str(raw)

    @staticmethod
    async def _cancel_and_wait(task: asyncio.Task) -> None:
        """Cancel a task and wait until cancellation has propagated."""
        task.cancel()
        with suppress(asyncio.CancelledError):
            await asyncio.gather(task)

    def register_output_topic(
        self, serial: str, channel: dict[str, Any], handler: OutputSubscription
    ) -> bool:
        """Validate the exact Dashboard base before appending our subscription wildcard."""
        topic = channel.get("name")
        if (
            not isinstance(topic, str)
            or not re.fullmatch(r"[a-zA-Z0-9_-]+", serial)
            or not re.fullmatch(r"servicelocation/[^/#+]+/outputmodule/[^/#+]+", topic)
            or channel.get("protocol") != "MQTT"
            or channel.get("userName", self._mqtt_username) != self._mqtt_username
            or channel.get("password", self._mqtt_password) != self._mqtt_password
            or not any(
                topic == f"servicelocation/{slu}/outputmodule/{serial}" for slu in self._slus
            )
        ):
            return False
        self._output_handlers[topic] = handler
        if self._client is not None and not self._stop.is_set():
            task = asyncio.create_task(
                handler.attach(self._client, topic), name="smappee-output-subscribe"
            )
            self._output_tasks.add(task)
            task.add_done_callback(self._output_tasks.discard)
        return True

    def covers_site(self, location: str) -> bool:
        return location in self._slus and bool(re.fullmatch(r"[^/#+]+", location))

    async def async_search_outputs(
        self, location: str, search: TopicSearch, deadline: float
    ) -> None:
        """Use the matching site's credentials on a separate, passive connection."""
        await search.run(location, self._mqtt_username, self._mqtt_password, deadline)

    def _dispatch_output(self, topic: str, raw: str) -> bool:
        base = "/".join(topic.split("/", 4)[:4])
        if handler := self._output_handlers.get(base):
            handler.observe(topic, raw)
            return True
        return False

    async def _subscribe_all(self, client: Client) -> None:
        """(Re)subscribe all topics after connect/reconnect."""
        outputs = list(self._output_handlers.items())
        topics: list[str] = []
        for spec in self._mqtt_specs:
            topic = self._spec_topic(spec)
            if topic:
                topics.append(topic)
        for slu in self._slus:
            topics.extend(
                [
                    f"servicelocation/{slu}/etc/carcharger/acchargingcontroller/v1/devices/+/state",
                    f"servicelocation/{slu}/etc/carcharger/acchargingcontroller/v1/devices/+/property/chargingstate",
                    f"servicelocation/{slu}/etc/carcharger/acchargingcontroller/v1/devices/updated",
                    f"servicelocation/{slu}/etc/led/acledcontroller/v1/devices/updated",
                    f"servicelocation/{slu}{MQTT_HEARTBEAT_TOPIC_SUFFIX}",
                    f"servicelocation/{slu}/power",
                ]
            )
        topics = list(dict.fromkeys(topics))
        for t in topics:
            await client.subscribe(t, qos=MQTT_QOS_AT_LEAST_ONCE)
        for base, handler in outputs:
            await handler.attach(client, base)

    def _notify_conn(self, up: bool) -> None:
        cb = self._on_conn
        if not cb:
            return
        try:
            cb(up)
        except (RuntimeError, ValueError, TypeError, KeyError, AttributeError) as err:
            _LOGGER.debug("on_connection_change callback error: %s", err)

    def _log_mqtt_connection_transition(
        self, up: bool, err: BaseException | None = None, backoff: float | None = None
    ) -> None:
        """Log MQTT availability only when it changes."""
        if self._mqtt_was_connected is up:
            if not up and err is not None and backoff is not None:
                _LOGGER.debug("MQTT reconnect attempt failed: %s (retry in %.0fs)", err, backoff)
            return

        self._mqtt_was_connected = up
        if up:
            _LOGGER.info("MQTT connected to %s:%s", MQTT_HOST, MQTT_PORT_TLS)
        elif err is not None and backoff is not None:
            _LOGGER.info("MQTT disconnected/error: %s; will retry in %.0fs", err, backoff)
        else:
            _LOGGER.info("MQTT disconnected")

    def track_start_task(self, task: asyncio.Task) -> None:
        """Track the HA-created startup task so stop() can cancel it during unload."""
        self._start_task = task
        task.add_done_callback(self._startup_done)

    def _startup_done(self, task: asyncio.Task) -> None:
        if self._start_task is task:
            self._start_task = None
        if task.cancelled():
            return
        try:
            task.result()
        except Exception as err:
            _LOGGER.warning("MQTT startup failed: %s", err)

    def _runner_done(self, task: asyncio.Task) -> None:
        if self._runner_task is task:
            self._runner_task = None
        if task.cancelled():
            return
        try:
            task.result()
        except Exception as err:
            _LOGGER.warning("MQTT runner stopped unexpectedly: %s", err)
            self._notify_conn(False)

    def begin_shutdown(self) -> None:
        """Synchronously request MQTT shutdown from HA stop callbacks."""
        self._stop.set()
        for subscription in self._output_tasks:
            subscription.cancel()
        for task in (self._start_task, self._runner_task, self._track_task):
            if task is not None and not task.done():
                task.cancel()

    def _log_runner_failure(self, err: Exception, backoff: float) -> None:
        """Log a lost connection, or an unexpected runner error with its traceback."""
        if isinstance(err, MqttError | OSError | TimeoutError):
            self._log_mqtt_connection_transition(False, err, backoff)
            return
        _LOGGER.warning(
            "MQTT runner failed unexpectedly; reconnecting in %.0f s", backoff, exc_info=err
        )

    def _dispatch_message(self, topic_str: str, payload: Any, payload_raw: str) -> None:
        """Keep module diagnostics separate from charger and heartbeat routing."""
        if topic_str.endswith(MQTT_HEARTBEAT_TOPIC_SUFFIX):
            self._notify_conn(True)
            try:
                self._on_properties(
                    topic_str,
                    payload if isinstance(payload, dict) else {"raw": payload_raw},
                )
            except _ON_PROPERTIES_PARSE_ERRORS as err:
                _LOGGER.debug("on_properties (heartbeat) raised: %s", err)
            return

        try:
            self._on_properties(topic_str, payload)
        except _ON_PROPERTIES_PARSE_ERRORS as err:
            _LOGGER.warning("on_properties raised: %s", err)

    async def _runner_main(self, ssl_ctx: ssl.SSLContext) -> None:
        """Maintain connection with auto-reconnect."""
        backoff = MQTT_RECONNECT_INITIAL_BACKOFF
        max_backoff = MQTT_RECONNECT_MAX_BACKOFF

        try:
            while not self._stop.is_set():
                subscribed_at: float | None = None
                try:
                    async with Client(
                        hostname=MQTT_HOST,
                        port=MQTT_PORT_TLS,
                        username=self._mqtt_username,
                        password=self._mqtt_password,
                        identifier=self._client_id,  # aiomqtt v2.x
                        tls_context=ssl_ctx,
                        clean_session=True,
                        keepalive=MQTT_TRACK_INTERVAL_SEC,
                    ) as client:
                        self._client = client
                        self._log_mqtt_connection_transition(True)
                        self._notify_conn(True)

                        # (Re)subscribe all topics
                        await self._subscribe_all(client)
                        subscribed_at = time.monotonic()

                        # First tracking ping en periodically
                        await self._publish_tracking_once()
                        self._track_task = asyncio.create_task(
                            self._tracking_loop(), name="smappee-mqtt-tracking"
                        )

                        async for msg in client.messages:
                            if self._stop.is_set():
                                break

                            topic_str = (
                                msg.topic.value if hasattr(msg.topic, "value") else str(msg.topic)
                            )
                            payload_raw = self._to_text(msg.payload)
                            if self._dispatch_output(topic_str, payload_raw):
                                continue
                            _LOGGER.debug(
                                "MQTT RX %s (%d bytes)",
                                redact_mqtt_topic(topic_str),
                                len(payload_raw),
                            )

                            try:
                                payload = json.loads(payload_raw)
                                if isinstance(payload, dict) and "jsonContent" in payload:
                                    try:
                                        inner = json.loads(payload["jsonContent"])
                                    except _JSON_CONTENT_PARSE_ERRORS:
                                        inner = None
                                    if isinstance(inner, dict):
                                        for k in ("deviceUUID", "messageType", "messsageType"):
                                            if k in payload:
                                                inner.setdefault(k, payload[k])
                                        payload = inner
                            except json.JSONDecodeError:
                                _LOGGER.debug(
                                    "Non-JSON MQTT payload on %s",
                                    redact_mqtt_topic(topic_str),
                                )
                                continue

                            self._dispatch_message(topic_str, payload, payload_raw)

                except asyncio.CancelledError:
                    break
                except Exception as err:
                    # Any error reconnects; an unexpected one must not end MQTT until a reload.
                    backoff = _backoff_after_connection(backoff, subscribed_at)
                    self._log_runner_failure(err, backoff)
                    self._notify_conn(False)

                    if self._track_task:
                        await self._cancel_and_wait(self._track_task)
                        self._track_task = None
                    self._client = None

                    with suppress(TimeoutError):
                        await asyncio.wait_for(self._stop.wait(), timeout=backoff)
                    backoff = min(backoff * 2.0, max_backoff)

                finally:
                    if self._track_task:
                        await self._cancel_and_wait(self._track_task)
                        self._track_task = None
                    self._client = None
                    if self._stop.is_set():
                        _LOGGER.info("MQTT stopped")
                        self._notify_conn(False)
                    else:
                        self._log_mqtt_connection_transition(False)
                        self._notify_conn(False)
                        _LOGGER.debug("MQTT connection loop ended; reconnecting")
        finally:
            self._client = None

    async def start(self) -> None:
        """Start the MQTT client, subscribe, and begin tracking."""
        self._stop.clear()

        # Build SSL context off the event loop (create_default_context, and possibly
        # set_default_verify_paths / load_default_certs are blocking).
        async def _build_ssl_ctx() -> ssl.SSLContext:
            def _mk() -> ssl.SSLContext:
                ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
                # Any attribute that might touch cert paths stays inside the thread too
                ctx.minimum_version = ssl.TLSVersion.TLSv1_2
                ctx.check_hostname = True
                ctx.verify_mode = ssl.CERT_REQUIRED
                return ctx

            return await asyncio.to_thread(_mk)

        try:
            ssl_ctx = await _build_ssl_ctx()
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.warning("MQTT startup failed: %s", err)
            self._notify_conn(False)
            return

        # stop() may have been called while the SSL context was being built.
        if self._stop.is_set():
            _LOGGER.debug("MQTT start aborted: stop() was called during SSL context build")
            return

        self._runner_task = asyncio.create_task(
            self._runner_main(ssl_ctx), name="smappee-mqtt-runner"
        )
        self._runner_task.add_done_callback(self._runner_done)

    async def stop(self) -> None:
        """Stop loops and disconnect."""
        self.begin_shutdown()
        if self._output_tasks:
            await asyncio.gather(*self._output_tasks, return_exceptions=True)
        start_task = self._start_task
        if start_task is not None:
            await self._cancel_and_wait(start_task)
            if self._start_task is start_task:
                self._start_task = None
        runner_task = self._runner_task
        if runner_task is not None:
            await self._cancel_and_wait(runner_task)
            if self._runner_task is runner_task:
                self._runner_task = None

    async def _tracking_loop(self) -> None:
        """Publish RT_VALUES tracking ping every minute."""
        try:
            while not self._stop.is_set():
                await self._publish_tracking_once()
                await self._publish_ha_heartbeat_once()
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), timeout=MQTT_TRACK_INTERVAL_SEC)
        except asyncio.CancelledError:
            return

    async def _publish_tracking_once(self) -> None:
        client = self._client
        if not client or not self._slus:
            return
        for slu in self._slus:
            topic = f"servicelocation/{slu}/tracking"
            serial = self._serial
            if self._tracking_serials is not None:
                tracking_serial = self._tracking_serials.get(
                    str(self._slu_ids.get(slu, self._slu_id))
                )
                if not tracking_serial:
                    # Never request a different location's gateway as a fallback.
                    continue
                serial = tracking_serial
            payload = {
                "value": "ON",
                "clientId": self._client_id,
                "serialNumber": serial,
                "type": MQTT_TRACKING_TYPE_RT_VALUES,
            }
            with suppress(MqttError):
                await client.publish(topic, json.dumps(payload), qos=0)
                _LOGGER.debug("MQTT tracking published to %s", redact_mqtt_topic(topic))

    async def _publish_ha_heartbeat_once(self) -> None:
        client = self._client
        if not client or not self._slus:
            return
        for slu in self._slus:
            topic = f"servicelocation/{slu}{MQTT_HEARTBEAT_TOPIC_SUFFIX}"
            value: int | str | None = self._slu_ids.get(slu, self._slu_id)
            with suppress(TypeError, ValueError):
                if isinstance(value, str):
                    value = int(value)
            if not isinstance(value, int | float):
                _LOGGER.debug(
                    "Heartbeat serviceLocationId not numeric (slu_id=%r); sending null", value
                )
                value = None
            payload = {"serviceLocationId": value}
            with suppress(MqttError):
                await client.publish(topic, json.dumps(payload), qos=0)
                _LOGGER.debug(
                    "MQTT HA heartbeat published to %s",
                    redact_mqtt_topic(topic),
                )
