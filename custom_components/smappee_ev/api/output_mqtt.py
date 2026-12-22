"""Read-only, bounded MQTT observations for Output Module diagnostics."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
import json
import ssl
import time
from typing import Any
from uuid import uuid4

from aiomqtt import Client

from ..const import MQTT_HOST, MQTT_PORT_TLS, MQTT_QOS_AT_LEAST_ONCE

SEARCH_SECONDS = 600
_MAX_TOPICS = 50
# Only retain protocol vocabulary. Unknown keys can be user names or identifiers.
_FIELDS = frozenset(
    "id controls controlId configuration configurations configurationId channels channelStates "
    "current state output outputs value status name type index channel control timestamp "
    "jsonContent deviceUUID messageType serialNumber active enabled sensorId stateConfigIndex "
    "data properties events action updated values result deviceId".split()
)
_PARTS = frozenset(
    "outputmodule output outputs control controls configuration configurations channel channels "
    "state status event events updated update property properties value power etc homecontrol "
    "devices tracking homeassistant heartbeat led acledcontroller carcharger acchargingcontroller "
    "chargingstate v1 smart measurements".split()
)


def topic_shape(topic: str) -> str:
    """Mask the location and all device identifiers, including arbitrary subtopics."""
    parts = topic.split("/")
    safe = ["servicelocation", "<location>"]
    for index, part in enumerate(parts[2:18], 2):
        if parts[index - 1] == "outputmodule":
            safe.append("<module>")
        else:
            safe.append(part if part in _PARTS else "<other>")
    return "/".join(safe)


@dataclass
class MessageStats:
    """Never retain the payload, raw topic or unknown field names."""

    received: int = 0
    last_received: float | None = None
    last_json: bool | None = None
    last_fields: tuple[str, ...] = ()
    last_topic: str | None = None

    def observe(self, topic: str, raw: str) -> None:
        self.received += 1
        self.last_received = time.time()
        self.last_topic = topic_shape(topic)
        try:
            payload = json.loads(raw)
        except ValueError, RecursionError:
            self.last_json = False
            self.last_fields = ()
            return
        self.last_json = True
        keys = payload.keys() if isinstance(payload, dict) else ()
        self.last_fields = tuple(sorted({key if key in _FIELDS else "<other>" for key in keys}))


async def subscribe(client: Client, topic: str) -> str:
    """Handle both MQTT 3 granted QoS integers and MQTT 5 reason codes."""
    try:
        codes = await client.subscribe(topic, qos=MQTT_QOS_AT_LEAST_ONCE)
    except Exception:
        # Optional subscriptions must never take down the charging connection.
        return "unknown"
    if not isinstance(codes, (tuple, list)) or not codes:
        return "unknown"
    values = [getattr(code, "value", code) for code in codes]
    if any(isinstance(value, int) and value >= 128 for value in values):
        return "rejected"
    return "accepted" if all(value in (0, 1, 2) for value in values) else "unknown"


@dataclass
class OutputSubscription:
    """Track one module, shared by all its controls."""

    notify: Callable[[], None]
    registered: bool = False
    subscription: str = "unknown"
    stats: MessageStats = field(default_factory=MessageStats)

    async def attach(self, client: Client, base: str) -> None:
        self.subscription = await subscribe(client, f"{base}/#")

    def observe(self, topic: str, raw: str) -> None:
        self.stats.observe(topic, raw)
        self.notify()

    def diagnostics(self) -> dict[str, Any]:
        return {
            "registered": self.registered,
            "subscription": self.subscription,
            **asdict(self.stats),
        }


@dataclass
class TopicSearch:
    """An isolated site subscription with a fixed deadline and no publishing."""

    status: str = "not_started"
    subscription: str = "unknown"
    stats: MessageStats = field(default_factory=MessageStats)
    topics: dict[int, MessageStats] = field(default_factory=dict)
    truncated: bool = False

    def observe(self, topic: str, raw: str) -> None:
        self.stats.observe(topic, raw)
        # Process-local hashes distinguish topics with identical redacted shapes.
        key = hash(topic)
        if key not in self.topics and len(self.topics) >= _MAX_TOPICS:
            self.truncated = True
            return
        self.topics[key] = MessageStats(
            received=self.topics[key].received + 1 if key in self.topics else 1,
            last_received=self.stats.last_received,
            last_json=self.stats.last_json,
            last_fields=self.stats.last_fields,
            last_topic=self.stats.last_topic,
        )

    def diagnostics(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "subscription": self.subscription,
            **asdict(self.stats),
            "truncated": self.truncated,
            "topics": [asdict(item) for item in self.topics.values()],
        }

    async def run(
        self, location: str, username: str | None, password: str | None, deadline: float
    ) -> None:
        self.status = "running"
        timer = asyncio.timeout_at(deadline)
        try:
            async with timer:
                context = await asyncio.to_thread(ssl.create_default_context)
                async with Client(
                    hostname=MQTT_HOST,
                    port=MQTT_PORT_TLS,
                    username=username,
                    password=password,
                    identifier=f"om-{uuid4().hex[:20]}",
                    tls_context=context,
                    clean_session=True,
                ) as client:
                    base = f"servicelocation/{location}/"
                    self.subscription = await subscribe(client, base + "#")
                    if self.subscription != "accepted":
                        self.status = "failed"
                        return
                    async for msg in client.messages:
                        topic = str(msg.topic)
                        if topic.startswith(base):
                            self.observe(
                                topic,
                                msg.payload.decode("utf-8", "replace"),
                            )
            self.status = "failed"  # The stream ended before the deadline.
        except asyncio.CancelledError:
            self.status = "stopped"
            raise
        except TimeoutError:
            self.status = (
                "completed" if timer.expired() and self.subscription == "accepted" else "failed"
            )
        except Exception:
            # Even a connection or TLS failure is local to this temporary observer.
            self.status = "failed"
