"""Coordinator update failures, logged by whether Smappee could be reached."""

from __future__ import annotations

from aiohttp import ClientConnectionError, ClientResponseError
from homeassistant.helpers.update_coordinator import UpdateFailed, UpdateFailedUnreachable

from ..api.errors import SmappeeConnectionError, SmappeeMaintenanceError, SmappeeServerError
from ..const import DOMAIN

_UNREACHABLE_ERRORS = (
    SmappeeConnectionError,
    SmappeeServerError,
    SmappeeMaintenanceError,
    ClientConnectionError,
    TimeoutError,
)


def smappee_unreachable(err: BaseException) -> bool:
    """Return whether a failure means that Smappee could not be reached.

    Rejected, rate-limited or malformed answers are errors, not unavailability.
    """
    if isinstance(err, ClientResponseError):
        return err.status == 408 or err.status >= 500
    return isinstance(err, _UNREACHABLE_ERRORS)


def update_failed(err: BaseException, translation_key: str) -> UpdateFailed:
    """Return the translated update failure for an error.

    The coordinator logs the first UpdateFailedUnreachable once at info level, as
    the log-when-unavailable rule asks, and other failures at error level.
    """
    failure_class = UpdateFailedUnreachable if smappee_unreachable(err) else UpdateFailed
    return failure_class(
        translation_domain=DOMAIN,
        translation_key=translation_key,
        translation_placeholders={"error": str(err)},
    )
