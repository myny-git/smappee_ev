"""Module-scoped MQTT subscriptions and anonymised message statistics."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass, field
import json
import time
from typing import Any

from aiomqtt import Client

from ..const import MQTT_QOS_AT_LEAST_ONCE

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
