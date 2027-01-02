"""Find a connector's session in the Dashboard's list of recent charging sessions."""

from __future__ import annotations

from contextlib import suppress
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from .helpers import charging_session_phase, coerce_float

if TYPE_CHECKING:
    from .api.device_handle import SmappeeDeviceHandle


def session_ts_to_datetime(value: object) -> datetime | None:
    """Convert session timestamps that may be seconds or milliseconds."""
    ts = coerce_float(value)
    if ts is None:
        return None
    if abs(ts) > 10_000_000_000:
        ts /= 1000
    with suppress(OSError, OverflowError, ValueError):
        return datetime.fromtimestamp(ts, tz=UTC)
    return None


def nested_value(data: dict[str, Any], *paths: tuple[str, ...]) -> object:
    """Return the first value that is present and not empty."""
    for path in paths:
        cur: object = data
        for key in path:
            if not isinstance(cur, dict) or key not in cur:
                cur = None
                break
            cur = cur[key]
        if cur not in (None, ""):
            return cur
    return None


def newest_session(sessions: list[dict[str, Any]]) -> dict[str, Any]:
    """Return the session that started last; the API order decides only ties."""

    def started(session: dict[str, Any]) -> float:
        start = session_ts_to_datetime(session.get("from"))
        return start.timestamp() if start is not None else float("-inf")

    return max(sessions, key=started)


def session_is_open(session: dict[str, Any]) -> bool:
    """Return whether the Dashboard reports this session as still running."""
    if not session:
        return False
    status = session.get("status")
    if isinstance(status, str) and status.strip():
        return charging_session_phase(status, None, None) != "finished"
    return not session.get("to")


def session_matches_connector(
    session: dict[str, Any], connector_uuid: str, client: SmappeeDeviceHandle
) -> bool:
    """Return whether the session ran on this connector."""
    smart_device_id = str(client.smart_device_id)
    connector_number = str(client.connector_number or "")
    raw_station_serial = client.charging_station_serial or client.serial
    station_serial = str(raw_station_serial) if raw_station_serial else ""

    uuid_value = nested_value(
        session,
        ("connectorUuid",),
        ("connectorUUID",),
        ("smartDeviceUuid",),
        ("smartDeviceUUID",),
        ("deviceUuid",),
        ("deviceUUID",),
        ("connector", "uuid"),
        ("smartDevice", "uuid"),
        ("device", "uuid"),
    )
    if uuid_value is not None and str(uuid_value) == connector_uuid:
        return True

    id_value = nested_value(
        session,
        ("connectorId",),
        ("connectorID",),
        ("smartDeviceId",),
        ("smartDeviceID",),
        ("deviceId",),
        ("deviceID",),
        ("connector", "id"),
        ("smartDevice", "id"),
        ("device", "id"),
    )
    if id_value is not None and str(id_value) == smart_device_id:
        return True

    number_value = nested_value(
        session,
        ("connectorNumber",),
        ("connector", "number"),
        ("connector", "position"),
        ("position",),
        ("controller", "position"),
        ("controller", "label"),
    )
    serial_value = nested_value(
        session,
        ("chargingStationSerial",),
        ("stationSerial",),
        ("serialNumber",),
        ("chargingStation", "serialNumber"),
        ("chargingStation", "serial"),
        ("station", "serialNumber"),
        ("station", "serial"),
    )
    return (
        number_value is not None
        and bool(connector_number)
        and str(number_value) == connector_number
        and (serial_value is None or (bool(station_serial) and str(serial_value) == station_serial))
    )


def find_connector_session(
    sessions: object,
    connector_uuid: str,
    client: SmappeeDeviceHandle,
    *,
    only_connector: bool,
) -> tuple[dict[str, Any], bool]:
    """Return the connector's newest session, and whether it names the connector."""
    if not isinstance(sessions, list):
        return {}, False
    sessions = [session for session in sessions if isinstance(session, dict)]
    matched = [
        session
        for session in sessions
        if session_matches_connector(session, connector_uuid, client)
    ]
    if matched:
        return newest_session(matched), True
    with_energy = [session for session in sessions if "energy" in session]
    if only_connector and with_energy:
        return newest_session(with_energy), False
    return {}, False
