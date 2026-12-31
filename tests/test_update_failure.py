"""Update failures are logged by whether Smappee could be reached."""

from unittest.mock import MagicMock

from aiohttp import ClientConnectorError, ClientResponseError, ServerDisconnectedError
from homeassistant.helpers.update_coordinator import UpdateFailed, UpdateFailedUnreachable
import pytest

from custom_components.smappee_ev.api.errors import (
    SmappeeAuthorizationError,
    SmappeeConnectionError,
    SmappeeMaintenanceError,
    SmappeeNotFoundError,
    SmappeeProtocolError,
    SmappeeRateLimitError,
    SmappeeServerError,
)
from custom_components.smappee_ev.const import DOMAIN
from custom_components.smappee_ev.coordinators.update_failure import (
    smappee_unreachable,
    update_failed,
)


def _response_error(status: int) -> ClientResponseError:
    return ClientResponseError(MagicMock(), (), status=status)


@pytest.mark.parametrize(
    "err",
    [
        SmappeeConnectionError("Dashboard connection failed"),
        SmappeeServerError("Dashboard unavailable (HTTP 503)"),
        SmappeeMaintenanceError("Smappee Dashboard under maintenance"),
        ServerDisconnectedError(),
        ClientConnectorError(MagicMock(), OSError("no route")),
        TimeoutError(),
        _response_error(500),
        _response_error(408),
    ],
    ids=type,
)
def test_unreachable_smappee(err):
    assert smappee_unreachable(err) is True


@pytest.mark.parametrize(
    "err",
    [
        SmappeeRateLimitError(),
        SmappeeAuthorizationError("Dashboard denied the request"),
        SmappeeProtocolError("Dashboard returned invalid JSON"),
        SmappeeNotFoundError("Dashboard resource not found (HTTP 404)"),
        _response_error(404),
        ValueError("unexpected status payload"),
    ],
    ids=type,
)
def test_rejected_or_malformed_answers_are_errors(err):
    assert smappee_unreachable(err) is False


def test_update_failed_is_translated_and_logged_by_reachability():
    unreachable = update_failed(SmappeeConnectionError("offline"), "update_failed")
    rejected = update_failed(SmappeeProtocolError("bad JSON"), "status_update_failed")

    assert type(unreachable) is UpdateFailedUnreachable
    assert type(rejected) is UpdateFailed
    assert unreachable.translation_domain == DOMAIN
    assert unreachable.translation_key == "update_failed"
    assert unreachable.translation_placeholders == {"error": "offline"}
    assert rejected.translation_key == "status_update_failed"
    assert rejected.translation_placeholders == {"error": "bad JSON"}
