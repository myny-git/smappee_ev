"""Shared access to Dashboard settings that apply to a whole site."""

from __future__ import annotations

from typing import Any

from aiohttp import ClientError
from homeassistant.exceptions import HomeAssistantError

from .api.errors import SmappeeError
from .const import DOMAIN
from .coordinator import SmappeeCoordinator
from .models.runtime_data import SmappeeSiteRuntime
from .models.state import DashboardObject

COMMAND_ERRORS = (SmappeeError, ClientError, TimeoutError, RuntimeError, ValueError)


def service_failed(method: str, err: object, *, connector: bool = False) -> HomeAssistantError:
    """Return a translated error for a failed Dashboard command."""
    return HomeAssistantError(
        translation_domain=DOMAIN,
        translation_key="connector_service_failed" if connector else "station_service_failed",
        translation_placeholders={"method_name": method, "error": str(err)},
    )


def dashboard_coord_for_site(site: SmappeeSiteRuntime) -> SmappeeCoordinator | None:
    """Return a station coordinator that can serve site-scoped Dashboard settings."""
    for bucket in site.stations.values():
        coord = bucket.station_coordinator
        if coord is not None and getattr(coord, "dashboard_client", None) is not None:
            return coord
    return None


async def async_read_protection(dashboard: Any, sid: int, method: str) -> DashboardObject:
    """Read a protection's current settings from Smappee, right before a write.

    The Dashboard write always carries both ``active`` and the limit. A guess, or
    a value cached since the last refresh, would overwrite the other setting, for
    example after it was changed in the app.
    """
    if getattr(dashboard, "monitoring_only", False) is True:
        # The write is refused anyway; do not spend a cloud request first.
        raise HomeAssistantError(translation_domain=DOMAIN, translation_key="mqtt_only")
    try:
        payload: DashboardObject | None = await getattr(dashboard, method)(sid)
    except COMMAND_ERRORS as err:
        raise service_failed(method, err) from err
    return payload if isinstance(payload, dict) else {}
