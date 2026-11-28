"""Coordinator update failures, logged by whether Smappee could be reached."""

from __future__ import annotations

from typing import Any

from aiohttp import ClientConnectionError, ClientResponseError
from homeassistant.helpers import update_coordinator
from homeassistant.helpers.update_coordinator import UpdateFailed

from ..api.errors import SmappeeConnectionError, SmappeeMaintenanceError, SmappeeServerError
from ..const import DOMAIN

_UNREACHABLE_ERRORS = (
    SmappeeConnectionError,
    SmappeeServerError,
    SmappeeMaintenanceError,
    ClientConnectionError,
    TimeoutError,
)


def unreachable_failure_class(module: Any = update_coordinator) -> type[UpdateFailed]:
    """Return the update failure Home Assistant logs at info level, if it has one.

    Home Assistant 2026.12 adds UpdateFailedUnreachable: the coordinator logs its
    first failure once at info level, as the log-when-unavailable rule asks.
    Older releases log every UpdateFailed at error level, as before.
    """
    failure_class: type[UpdateFailed] = getattr(module, "UpdateFailedUnreachable", UpdateFailed)
    return failure_class


UPDATE_FAILED_UNREACHABLE = unreachable_failure_class()


def smappee_unreachable(err: BaseException) -> bool:
    """Return whether a failure means that Smappee could not be reached.

    Rejected, rate-limited or malformed answers are errors, not unavailability.
    """
    if isinstance(err, ClientResponseError):
        return err.status == 408 or err.status >= 500
    return isinstance(err, _UNREACHABLE_ERRORS)


def update_failed(err: BaseException, translation_key: str) -> UpdateFailed:
    """Return the translated update failure for an error."""
    failure_class = UPDATE_FAILED_UNREACHABLE if smappee_unreachable(err) else UpdateFailed
    return failure_class(
        translation_domain=DOMAIN,
        translation_key=translation_key,
        translation_placeholders={"error": str(err)},
    )
