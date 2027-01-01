import asyncio
import json
from pathlib import Path
import time
import traceback
from unittest.mock import AsyncMock, MagicMock

import aiohttp
from homeassistant.exceptions import ConfigEntryAuthFailed
import pytest

from custom_components.smappee_ev.api.dashboard_client import SmappeeDashboardClient
from custom_components.smappee_ev.api.errors import (
    SmappeeAuthorizationError,
    SmappeeConnectionError,
    SmappeeNotFoundError,
    SmappeeProtocolError,
    SmappeeRateLimitError,
    SmappeeServerError,
    SmappeeTransientError,
)


class _Response:
    def __init__(
        self,
        status: int,
        payload=None,
        *,
        text: str = "",
        content_length: int | None = 1,
        json_exc: Exception | None = None,
    ):
        self.status = status
        self._payload = payload
        self._text = text
        self.content_length = content_length
        self._json_exc = json_exc

    async def json(self):
        if self._json_exc is not None:
            raise self._json_exc
        return self._payload

    async def text(self):
        return self._text


class _ResponseContext:
    def __init__(self, response: _Response):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _Session:
    def __init__(self, *, posts=None, requests=None):
        self.posts = list(posts or [])
        self.requests = list(requests or [])
        self.post_calls = []
        self.request_calls = []

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        return _ResponseContext(self.posts.pop(0))

    def request(self, method, url, **kwargs):
        self.request_calls.append((method, url, kwargs))
        response = self.requests.pop(0)
        if isinstance(response, BaseException):
            raise response
        return _ResponseContext(response)


def _client(session=None, **kwargs) -> SmappeeDashboardClient:
    return SmappeeDashboardClient(
        username=kwargs.pop("username", None),
        password=kwargs.pop("password", None),
        refresh_token=kwargs.pop("refresh_token", None),
        session=session or MagicMock(),
        token_update_callback=kwargs.pop("token_update_callback", MagicMock()),
    )


@pytest.fixture
def expected_user_agent():
    manifest_path = (
        Path(__file__).parent.parent / "custom_components" / "smappee_ev" / "manifest.json"
    )
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    return f"smappee_ev/{manifest['version']}"


async def test_not_found_remains_a_protocol_error():
    client = _client(session=_Session(requests=[_Response(404)]))
    client.async_ensure_auth = AsyncMock(return_value=True)
    with pytest.raises(SmappeeNotFoundError) as exc:
        await client.async_get_charging_station_details("missing")
    assert isinstance(exc.value, SmappeeProtocolError)


def test_dashboard_token_update_handles_missing_and_invalid_expiration():
    token_callback = MagicMock()
    client = _client(token_update_callback=token_callback)

    client._update_token_data(
        {"token": "access", "refreshToken": "refresh", "tokenExpirationTimestamp": "bad"}
    )

    assert client._token == "access"  # noqa: S105 - fake test token
    assert client.refresh_token == "refresh"  # noqa: S105 - fake test token
    assert client._token_expires_at_ms == 0
    token_callback.assert_called_once_with({"dashboard_refresh_token": "refresh"})

    client._update_token_data({"token": "", "tokenExpirationTimestamp": 1234})
    assert client._token is None
    assert client._token_expires_at_ms == 1234


@pytest.mark.asyncio
async def test_login_success_updates_token_and_refresh_token(expected_user_agent):
    token_callback = MagicMock()
    expires_at = int(time.time() * 1000) + 300_000
    session = _Session(
        posts=[
            _Response(
                200,
                {
                    "token": "login-token",
                    "refreshToken": "login-refresh",
                    "tokenExpirationTimestamp": expires_at,
                    "refreshTokenExpirationTimestamp": expires_at + 86_400_000,
                },
            )
        ]
    )
    client = _client(
        session,
        username="user",
        password="pass",  # noqa: S106 - fake test password
        token_update_callback=token_callback,
    )

    assert await client.async_login() is True

    assert client._token == "login-token"  # noqa: S105 - fake test token
    assert client.refresh_token == "login-refresh"  # noqa: S105 - fake test token
    assert client._token_expires_at_ms == expires_at
    token_callback.assert_called_once_with({"dashboard_refresh_token": "login-refresh"})
    [(url, options)] = session.post_calls
    assert url == "https://dashboard.smappee.net/api/v10/login"
    assert options["json"] == {"userName": "user", "password": "pass", "refresh": 1}
    assert type(options["json"]["refresh"]) is int
    assert options["headers"] == {"Accept": "application/json", "User-Agent": expected_user_agent}


@pytest.mark.parametrize(
    "response_fields", [{}, {"refreshToken": ""}, {"refreshToken": "  "}, {"refreshToken": True}]
)
@pytest.mark.parametrize("login", [False, True], ids=["refresh", "login"])
async def test_runtime_keeps_refresh_token_when_no_replacement_is_issued(response_fields, login):
    """Keep the saved token and reuse the access token until it expires."""
    data = {
        "token": "access",
        "tokenExpirationTimestamp": int(time.time() * 1000) + 300_000,
        **response_fields,
    }
    session = _Session(posts=[_Response(200, data)])
    updates = MagicMock()
    client = _client(
        session,
        username="user",
        password="pass",  # noqa: S106 - synthetic credential
        refresh_token="saved",  # noqa: S106 - synthetic credential
        token_update_callback=updates,
    )
    authenticate = client.async_login if login else client.async_refresh
    assert await authenticate()
    assert await client.async_ensure_auth()
    assert len(session.post_calls) == 1
    assert client.refresh_token == "saved"  # noqa: S105 - synthetic credential
    updates.assert_not_called()


@pytest.mark.asyncio
async def test_set_capacity_protection_preserves_kw_precision():
    """Toggling protection must preserve the reported limit."""
    client = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token=None,
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    client._request = AsyncMock()

    await client.async_set_capacity_protection(200001, True, 5.06)

    client._request.assert_awaited_once_with(
        "PUT",
        "v10/servicelocation/200001/homecontrol/smart/capacityprotection",
        json={
            "locationId": 200001,
            "active": True,
            "capacityMaximumPower": 5.06,
            "capacitySuggestedPower": 0,
        },
        expected=(200, 204),
    )


@pytest.mark.asyncio
async def test_set_overload_protection_uses_confirmed_patch_payload():
    """Overload writes use the Dashboard PATCH payload confirmed from manual testing."""
    client = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token=None,
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    client._request = AsyncMock()

    await client.async_set_overload_protection(200001, True, 25)

    client._request.assert_awaited_once_with(
        "PATCH",
        "v10/servicelocation/200001/homecontrol/smart/overloadprotection",
        json={"active": True, "maximumLoad": 25},
        expected=(200, 204),
    )


@pytest.mark.asyncio
async def test_dashboard_charging_mode_action_payload():
    client = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token=None,
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    client._request = AsyncMock(return_value=True)

    ok = await client.async_set_charging_mode(
        200001, "CARCHARGER-acchargingcontroller-123", "smart"
    )

    assert ok is True
    client._request.assert_awaited_once_with(
        "POST",
        "v10/servicelocation/200001/homecontrol/smart/devices/CARCHARGER-acchargingcontroller-123/actions/setChargingMode",
        json=[
            {
                "spec": {
                    "name": "mode",
                    "species": "String",
                    "required": True,
                    "possibleValues": {
                        "values": [
                            {"String": "STANDARD"},
                            {"String": "SMART"},
                            {"String": "SOLAR"},
                        ],
                        "exhaustive": True,
                    },
                },
                "values": [{"String": "SMART"}],
            }
        ],
        expected=(200, 201, 204),
    )


@pytest.mark.asyncio
async def test_dashboard_solar_mode_does_not_write_min_surplus():
    client = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token=None,
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    client._request = AsyncMock(return_value=True)

    ok = await client.async_set_charging_mode(
        200001, "CARCHARGER-acchargingcontroller-123", "solar"
    )

    assert ok is True
    client._request.assert_awaited_once()
    assert client._request.await_args.args == (
        "POST",
        "v10/servicelocation/200001/homecontrol/smart/devices/CARCHARGER-acchargingcontroller-123/actions/setChargingMode",
    )


@pytest.mark.asyncio
async def test_dashboard_start_charging_action_payload():
    client = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token=None,
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    client._request = AsyncMock(return_value=True)

    ok = await client.async_start_charging(200001, "CARCHARGER-acchargingcontroller-123")

    assert ok is True
    client._request.assert_awaited_once_with(
        "POST",
        "v10/servicelocation/200001/homecontrol/smart/devices/CARCHARGER-acchargingcontroller-123/actions/startCharging",
        json=[
            {
                "spec": {
                    "name": "percentageLimit",
                    "species": "Integer",
                    "unit": "%",
                    "required": True,
                },
                "values": [{"Integer": 100}],
            }
        ],
        expected=(200, 201, 204),
    )


@pytest.mark.asyncio
async def test_dashboard_start_charging_sends_requested_percentage():
    """startCharging must carry the caller's limit, not a hardcoded 100%."""
    client = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token=None,
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    client._request = AsyncMock(return_value=True)

    assert await client.async_start_charging(200001, "device-1", 0) is True

    payload = client._request.await_args.kwargs["json"]
    assert payload[0]["values"] == [{"Integer": 0}]
    assert payload[0]["spec"]["name"] == "percentageLimit"


@pytest.mark.asyncio
async def test_dashboard_percentage_limit_action_payload_and_false_result():
    client = _client()
    client._request = AsyncMock(side_effect=[True, None])

    assert await client.async_set_percentage_limit(200001, "device-1", "75") is True
    assert await client.async_execute_device_action(200001, "device-1", "custom", []) is False

    first_call = client._request.await_args_list[0]
    assert first_call.args == (
        "POST",
        "v10/servicelocation/200001/homecontrol/smart/devices/device-1/actions/setPercentageLimit",
    )
    assert first_call.kwargs["json"][0]["values"] == [{"Integer": 75}]


@pytest.mark.asyncio
async def test_dashboard_led_brightness_configuration_patch_payload():
    client = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token=None,
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    client._request = AsyncMock(return_value=True)

    ok = await client.async_set_led_brightness(200001, "LED-controller-123", 42)

    assert ok is True
    client._request.assert_awaited_once_with(
        "PATCH",
        "v10/servicelocation/200001/homecontrol/smart/devices/LED-controller-123",
        json={
            "configurationProperties": [
                {
                    "spec": {"name": "etc.smart.device.type.car.charger.led.config.brightness"},
                    "values": [{"Integer": 42}],
                }
            ]
        },
        expected=(200, 201, 204),
    )


@pytest.mark.asyncio
async def test_dashboard_min_surplus_configuration_patch_payload():
    client = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token=None,
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    client._request = AsyncMock(return_value=True)

    ok = await client.async_set_min_surpluspct(200001, "device-1", 84)

    assert ok is True
    client._request.assert_awaited_once_with(
        "PATCH",
        "v10/servicelocation/200001/homecontrol/smart/devices/device-1",
        json={
            "configurationProperties": [
                {
                    "spec": {"name": "etc.smart.device.type.car.charger.config.min.excesspct"},
                    "values": [{"Integer": 84}],
                }
            ]
        },
        expected=(200, 201, 204),
    )


@pytest.mark.asyncio
async def test_dashboard_connector_max_current_configuration_patch_payload():
    """Connector max current writes use the Dashboard smart device config PATCH."""
    client = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token=None,
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    client._request = AsyncMock(return_value=True)

    ok = await client.async_set_connector_max_current(200001, "device-1", 16)

    assert ok is True
    client._request.assert_awaited_once_with(
        "PATCH",
        "v10/servicelocation/200001/homecontrol/smart/devices/device-1",
        json={
            "configurationProperties": [
                {
                    "spec": {"name": "etc.smart.device.type.car.charger.config.max.current"},
                    "values": [{"Quantity": {"value": 16, "unit": "A"}}],
                }
            ]
        },
        expected=(200, 201, 204),
    )


@pytest.mark.asyncio
async def test_dashboard_pause_and_stop_action_payloads():
    client = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token=None,
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    client._request = AsyncMock(return_value=True)

    assert await client.async_pause_charging(200001, "device-1")
    assert await client.async_stop_charging(200001, "device-1")

    client._request.assert_any_await(
        "POST",
        "v10/servicelocation/200001/homecontrol/smart/devices/device-1/actions/pauseCharging",
        json=[],
        expected=(200, 201, 204),
    )
    client._request.assert_any_await(
        "POST",
        "v10/servicelocation/200001/homecontrol/smart/devices/device-1/actions/stopCharging",
        json=[],
        expected=(200, 201, 204),
    )


@pytest.mark.asyncio
async def test_dashboard_smart_devices_uses_v10_homecontrol_endpoint():
    client = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token=None,
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    client._request = AsyncMock(return_value=[{"id": "device-1"}])

    devices = await client.async_get_smart_devices(200001)

    assert devices == [{"id": "device-1"}]
    client._request.assert_awaited_once_with(
        "GET",
        "v10/servicelocation/200001/homecontrol/smart/devices",
        params={"excludedCategories": ""},
        return_json=True,
    )


@pytest.mark.asyncio
async def test_dashboard_recent_sessions_uses_v10_range_mode():
    client = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token=None,
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    client._request = AsyncMock(return_value=[{"id": "session-1"}])

    sessions = await client.async_get_recent_sessions("STATIONSERIAL")

    assert sessions == [{"id": "session-1"}]
    method, path = client._request.await_args.args
    kwargs = client._request.await_args.kwargs
    assert method == "GET"
    assert path == "v10/chargingstations/STATIONSERIAL/sessions"
    assert kwargs["params"]["rangeMode"] == "stop_or_start"
    assert "," in kwargs["params"]["range"]
    assert kwargs["return_json"] is True


@pytest.mark.asyncio
async def test_dashboard_request_reauthenticates_and_retries_after_unauthorized(
    expected_user_agent,
):
    """A stale access token should be refreshed once and the API call retried."""
    token_updates = MagicMock()
    expires_at = int(time.time() * 1000) + 300_000
    session = _Session(
        posts=[
            _Response(
                200,
                {
                    "token": "new-token",
                    "refreshToken": "new-refresh",
                    "tokenExpirationTimestamp": expires_at,
                },
            )
        ],
        requests=[
            _Response(401, text="expired"),
            _Response(200, {"ok": True}),
        ],
    )
    client = _client(
        session,
        refresh_token="old-refresh",  # noqa: S106 - fake token value for retry behavior
        token_update_callback=token_updates,
    )
    client._token = "old-token"  # noqa: S105 - fake token value for retry behavior
    client._token_expires_at_ms = expires_at

    data = await client._request("GET", "v11/example", return_json=True)

    assert data == {"ok": True}
    assert [call[2]["headers"]["token"] for call in session.request_calls] == [
        "old-token",
        "new-token",
    ]
    token_updates.assert_called_once_with({"dashboard_refresh_token": "new-refresh"})
    [(url, options)] = session.post_calls
    assert url == "https://dashboard.smappee.net/api/v10/login/refresh"
    assert options["json"] == {"refreshToken": "old-refresh", "language": "nl"}
    assert options["headers"] == {"Accept": "application/json", "User-Agent": expected_user_agent}
    assert client._token_expires_at_ms == expires_at
    assert all(
        call[2]["headers"]["User-Agent"] == expected_user_agent for call in session.request_calls
    )


@pytest.mark.asyncio
async def test_dashboard_request_retries_only_once_after_repeated_unauthorized():
    """A repeated 401 after token refresh must not recurse into another retry."""
    expires_at = int(time.time() * 1000) + 300_000
    session = _Session(
        posts=[
            _Response(
                200,
                {
                    "token": "new-token",
                    "refreshToken": "new-refresh",
                    "tokenExpirationTimestamp": expires_at,
                },
            )
        ],
        requests=[
            _Response(401, text="expired"),
            _Response(401, text="still expired"),
        ],
    )
    client = _client(
        session,
        refresh_token="old-refresh",  # noqa: S106 - fake token value for retry behavior
    )
    client._token = "old-token"  # noqa: S105 - fake token value for retry behavior
    client._token_expires_at_ms = expires_at

    with pytest.raises(SmappeeAuthorizationError, match="after re-authentication") as caught:
        await client._request("GET", "v11/example", return_json=True)

    # The Dashboard just accepted the refresh token, so this must not start reauth.
    assert not isinstance(caught.value, ConfigEntryAuthFailed)
    assert isinstance(caught.value, SmappeeTransientError)
    assert len(session.request_calls) == 2
    assert len(session.post_calls) == 1
    assert [call[2]["headers"]["token"] for call in session.request_calls] == [
        "old-token",
        "new-token",
    ]


@pytest.mark.asyncio
async def test_dashboard_request_unauthorized_without_any_credentials_requests_reauth():
    """With nothing left to authenticate with, only the user can fix a 401."""
    session = _Session(requests=[_Response(401, text="expired")])
    client = _client(session)
    client._token = "old-token"  # noqa: S105 - fake token value
    client._token_expires_at_ms = int(time.time() * 1000) + 300_000

    with pytest.raises(ConfigEntryAuthFailed, match="Dashboard authorization failed"):
        await client._request("GET", "v11/example", return_json=True)

    assert len(session.request_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh_status", [400, 401, 403, 404])
async def test_dashboard_request_refused_refresh_falls_back_to_login(refresh_status):
    """A refused refresh token is not proof that the password is wrong."""
    expires_at = int(time.time() * 1000) + 300_000
    session = _Session(
        posts=[
            _Response(refresh_status, text="refused"),
            _Response(
                200,
                {
                    "token": "login-token",
                    "refreshToken": "login-refresh",
                    "tokenExpirationTimestamp": expires_at,
                },
            ),
        ],
        requests=[_Response(401, text="expired"), _Response(200, {"ok": True})],
    )
    client = _client(
        session,
        username="user",
        password="pass",  # noqa: S106 - fake password
        refresh_token="old-refresh",  # noqa: S106 - fake refresh token
    )
    client._token = "old-token"  # noqa: S105 - fake token value
    client._token_expires_at_ms = expires_at

    assert await client._request("GET", "v11/example", return_json=True) == {"ok": True}
    assert [url.rsplit("/", 1)[-1] for url, _ in session.post_calls] == ["refresh", "login"]
    assert client.refresh_token == "login-refresh"  # noqa: S105 - fake refresh token


@pytest.mark.asyncio
async def test_dashboard_rejected_login_after_refused_refresh_requests_reauth():
    """Only an explicitly rejected username/password login starts reauthentication."""
    session = _Session(
        posts=[_Response(400, text="refused"), _Response(401, text="bad credentials")]
    )
    client = _client(
        session,
        username="user",
        password="pass",  # noqa: S106 - fake password
        refresh_token="old-refresh",  # noqa: S106 - fake refresh token
    )

    with pytest.raises(ConfigEntryAuthFailed, match="Dashboard credentials rejected"):
        await client.async_ensure_auth()


@pytest.mark.asyncio
async def test_dashboard_refused_refresh_without_password_stays_protocol_error():
    client = _client(
        _Session(posts=[_Response(400, text="refused")]),
        refresh_token="old-refresh",  # noqa: S106 - fake refresh token
    )

    with pytest.raises(SmappeeProtocolError, match="Dashboard refresh failed 400") as caught:
        await client.async_ensure_auth()
    assert not isinstance(caught.value, ConfigEntryAuthFailed)


@pytest.mark.asyncio
async def test_dashboard_request_uses_new_token_if_another_task_refreshed_it():
    expires_at = int(time.time() * 1000) + 300_000
    session = _Session(requests=[_Response(401), _Response(200, {"ok": True})])
    client = _client(session)
    client._token = "old-token"  # noqa: S105 - fake token value for retry behavior
    client._token_expires_at_ms = expires_at

    class MutatingAuthLock:
        async def __aenter__(self):
            client._token = "new-token"  # noqa: S105 - fake token value for retry behavior
            client._token_expires_at_ms = expires_at

        async def __aexit__(self, exc_type, exc, tb):
            return False

    client._auth_lock = MutatingAuthLock()
    client.async_ensure_auth = AsyncMock(return_value=True)
    client.async_refresh = AsyncMock()
    client.async_login = AsyncMock()

    assert await client._request("GET", "v11/example", return_json=True) == {"ok": True}

    client.async_refresh.assert_not_awaited()
    client.async_login.assert_not_awaited()
    assert [call[2]["headers"]["token"] for call in session.request_calls] == [
        "old-token",
        "new-token",
    ]


@pytest.mark.asyncio
async def test_dashboard_ensure_auth_refresh_is_serialized_by_auth_lock():
    """Parallel auth callers should share the first successful refresh."""
    expires_at = int(time.time() * 1000) + 300_000
    refresh_started = asyncio.Event()
    release_refresh = asyncio.Event()

    class DelayedRefreshSession(_Session):
        async def _delayed_json(self):
            refresh_started.set()
            await release_refresh.wait()
            return {
                "token": "new-token",
                "refreshToken": "new-refresh",
                "tokenExpirationTimestamp": expires_at,
            }

        def post(self, url, **kwargs):
            self.post_calls.append((url, kwargs))
            response = _Response(200)
            response.json = self._delayed_json
            return _ResponseContext(response)

    session = DelayedRefreshSession()
    client = _client(
        session,
        refresh_token="old-refresh",  # noqa: S106 - fake refresh token
    )

    first = asyncio.create_task(client.async_ensure_auth())
    await refresh_started.wait()
    second = asyncio.create_task(client.async_ensure_auth())
    release_refresh.set()

    assert await asyncio.gather(first, second) == [True, True]
    assert len(session.post_calls) == 1
    assert client._token == "new-token"  # noqa: S105 - fake test token


@pytest.mark.asyncio
async def test_dashboard_request_returns_none_when_auth_unavailable():
    """No credentials means no network request is attempted."""
    session = _Session(requests=[_Response(200, {"ok": True})])
    client = _client(session)

    assert await client._request("GET", "v11/example", return_json=True) is None
    assert session.request_calls == []


@pytest.mark.asyncio
async def test_dashboard_login_rejects_bad_credentials():
    session = _Session(posts=[_Response(401, text="nope")])
    client = _client(session, username="user", password="wrong")  # noqa: S106

    with pytest.raises(ConfigEntryAuthFailed, match="Dashboard credentials rejected"):
        await client.async_login()


@pytest.mark.asyncio
async def test_dashboard_login_and_refresh_handle_bad_payloads_and_statuses():
    login_session = _Session(posts=[_Response(500, text="server error")])
    client = _client(login_session, username="user", password="pass")  # noqa: S106

    with pytest.raises(SmappeeServerError, match="500"):
        await client.async_login()

    bad_payload = _client(
        _Session(posts=[_Response(200, ["not", "a", "dict"])]),
        username="user",
        password="pass",  # noqa: S106
    )
    with pytest.raises(SmappeeProtocolError):
        await bad_payload.async_login()

    refresh = _client(
        _Session(posts=[_Response(500, text="no refresh"), _Response(200, ["bad"])]),
        refresh_token="refresh",  # noqa: S106 - fake refresh token
    )
    with pytest.raises(SmappeeServerError, match="500"):
        await refresh.async_refresh()
    with pytest.raises(SmappeeProtocolError):
        await refresh.async_refresh()


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", [None, "  ", "expired"])
async def test_existing_entry_reuses_access_only_login_after_missing_or_refused_refresh(saved):
    """Concurrent requests must not each trigger a password login."""
    expires_at = int(time.time() * 1000) + 300_000
    posts = [_Response(200, {"token": "access", "tokenExpirationTimestamp": expires_at})]
    if saved == "expired":
        posts.insert(0, _Response(401))
    session = _Session(posts=posts)
    updates = MagicMock()
    client = _client(
        session,
        username="user",
        password="pass",  # noqa: S106 - synthetic credential
        refresh_token=saved,
        token_update_callback=updates,
    )
    assert all(await asyncio.gather(*(client.async_ensure_auth() for _ in range(3))))
    assert [url.rsplit("/", 1)[-1] for url, _ in session.post_calls] == (
        ["refresh", "login"] if saved == "expired" else ["login"]
    )
    updates.assert_not_called()


@pytest.mark.asyncio
async def test_dashboard_ensure_auth_refresh_rejected_falls_back_to_login():
    expires_at = int(time.time() * 1000) + 300_000
    session = _Session(
        posts=[
            _Response(401, text="refresh rejected"),
            _Response(
                200,
                {
                    "token": "login-token",
                    "refreshToken": "login-refresh",
                    "tokenExpirationTimestamp": expires_at,
                },
            ),
        ]
    )
    client = _client(
        session,
        username="user",
        password="pass",  # noqa: S106
        refresh_token="refresh",  # noqa: S106
    )

    assert await client.async_ensure_auth() is True
    assert client._token == "login-token"  # noqa: S105 - fake test token


@pytest.mark.asyncio
async def test_dashboard_ensure_auth_refresh_rejected_without_password_raises_reauth():
    client = _client(
        _Session(posts=[_Response(403, text="refresh rejected")]),
        refresh_token="refresh",  # noqa: S106 - fake refresh token
    )

    with pytest.raises(ConfigEntryAuthFailed, match="Dashboard refresh token rejected"):
        await client.async_ensure_auth()


@pytest.mark.asyncio
async def test_dashboard_request_raises_for_http_error_and_empty_json_body():
    expires_at = int(time.time() * 1000) + 300_000
    error_client = _client(_Session(requests=[_Response(503, text="unavailable")]))
    error_client._token = "token"  # noqa: S105
    error_client._token_expires_at_ms = expires_at

    with pytest.raises(SmappeeServerError) as err:
        await error_client._request("GET", "v11/example", return_json=True)
    error_text = str(err.value)
    assert "503" in error_text
    assert "https://" not in error_text

    empty_client = _client(_Session(requests=[_Response(200, content_length=0)]))
    empty_client._token = "token"  # noqa: S105
    empty_client._token_expires_at_ms = expires_at
    assert await empty_client._request("GET", "v11/example", return_json=True) is None


@pytest.mark.asyncio
async def test_dashboard_request_204_without_json_returns_true_for_non_json_call():
    expires_at = int(time.time() * 1000) + 300_000
    session = _Session(requests=[_Response(204, content_length=0)])
    client = _client(session)
    client._token = "token"  # noqa: S105 - fake token value for auth header
    client._token_expires_at_ms = expires_at

    assert await client._request("PATCH", "v11/example", expected=(200, 204)) is True


@pytest.mark.asyncio
async def test_dashboard_request_error_redacts_path_and_exception():
    expires_at = int(time.time() * 1000) + 300_000
    session = _Session(requests=[aiohttp.ClientError("network down 1234567890")])
    client = _client(session)
    client._token = "token"  # noqa: S105 - fake token value for auth header
    client._token_expires_at_ms = expires_at

    with pytest.raises(SmappeeConnectionError) as err:
        await client._request(
            "GET", "v11/chargingstations/1234567890?detail=true", return_json=True
        )

    error_text = str(err.value)
    assert "Dashboard request failed" in error_text
    assert "ClientError" in error_text
    assert "GET v11/chargingstations/{}" in error_text
    assert "1234567890" not in error_text
    assert "detail" not in error_text
    assert "network down 1234567890" not in "".join(traceback.format_exception(err.value))


@pytest.mark.asyncio
async def test_dashboard_request_non_json_body_returns_none():
    expires_at = int(time.time() * 1000) + 300_000
    content_error = aiohttp.ContentTypeError(MagicMock(), ())
    session = _Session(requests=[_Response(200, json_exc=content_error)])
    client = _client(session)
    client._token = "token"  # noqa: S105 - fake token value for auth header
    client._token_expires_at_ms = expires_at

    assert await client._request("GET", "v11/example", return_json=True) is None


@pytest.mark.asyncio
async def test_dashboard_request_invalid_json_body_returns_none():
    expires_at = int(time.time() * 1000) + 300_000
    session = _Session(requests=[_Response(200, json_exc=ValueError("bad json"))])
    client = _client(session)
    client._token = "token"  # noqa: S105 - fake token value for auth header
    client._token_expires_at_ms = expires_at

    assert await client._request("GET", "v11/example", return_json=True) is None


@pytest.mark.asyncio
async def test_dashboard_list_and_dict_methods_ignore_malformed_response_shapes():
    client = _client()
    client._request = AsyncMock(
        side_effect=[
            {"unexpected": "dict"},
            ["unexpected-list"],
            ["unexpected-list"],
            {"unexpected": "dict"},
            ["unexpected-list"],
            {"unexpected": "dict"},
            ["unexpected-list"],
            ["unexpected-list"],
        ]
    )

    assert await client.async_get_service_locations_full_details() is None
    assert await client.async_get_highlevel_configuration(200001) is None
    assert await client.async_get_charging_station_details("SERIAL") is None
    assert await client.async_get_smart_devices(200001) is None
    assert await client.async_get_load_management(200001, "device-1") is None
    with pytest.raises(SmappeeProtocolError, match="list of objects"):
        await client.async_get_recent_sessions("SERIAL")
    assert await client.async_get_capacity_protection(200001) is None
    assert await client.async_get_overload_protection(200001) is None


@pytest.mark.asyncio
async def test_dashboard_ensure_auth_logs_missing_credentials_once():
    client = _client()

    assert await client.async_ensure_auth() is False
    assert await client.async_ensure_auth() is False

    assert client._missing_credentials_logged is True


@pytest.mark.asyncio
async def test_dashboard_refresh_rejects_bad_token_and_bad_payload():
    rejected = _client(
        _Session(posts=[_Response(403, text="forbidden")]),
        refresh_token="old-refresh",  # noqa: S106 - fake refresh token
    )
    with pytest.raises(ConfigEntryAuthFailed, match="Dashboard refresh token rejected"):
        await rejected.async_refresh()

    malformed = _client(
        _Session(posts=[_Response(200, {"refreshToken": "new-only"})]),
        refresh_token="old-refresh",  # noqa: S106 - fake refresh token
    )
    with pytest.raises(SmappeeProtocolError):
        await malformed.async_refresh()


@pytest.mark.asyncio
async def test_dashboard_charger_availability_uses_v11_patch():
    client = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token=None,
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    client._request = AsyncMock(return_value=True)

    ok = await client.async_set_charger_availability("STATIONSERIAL", False)

    assert ok is True
    client._request.assert_awaited_once_with(
        "PATCH",
        "v11/chargingstations/STATIONSERIAL",
        json={"available": False},
        expected=(200, 201, 204),
    )


@pytest.mark.asyncio
async def test_dashboard_set_cable_lock_uses_v11_patch():
    client = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token=None,
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    client._request = AsyncMock(return_value=True)

    ok = await client.async_set_cable_lock("STATIONSERIAL", True)

    assert ok is True
    client._request.assert_awaited_once_with(
        "PATCH",
        "v11/chargingstations/STATIONSERIAL",
        json={"cableLocked": True},
        expected=(200, 201, 204),
    )


@pytest.mark.asyncio
async def test_dashboard_restart_charging_station_uses_v11_post():
    client = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token=None,
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    client._request = AsyncMock(return_value=True)

    ok = await client.async_restart_charging_station("6220000001")

    assert ok is True
    client._request.assert_awaited_once_with(
        "POST",
        "v11/chargingstations/6220000001/restart",
        json={},
        expected=(200, 201, 204),
    )


@pytest.mark.asyncio
async def test_dashboard_offline_charging_uses_v11_patch():
    client = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token=None,
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    client._request = AsyncMock(return_value=True)

    ok = await client.async_set_offline_charging("STATIONSERIAL", True, 6)

    assert ok is True
    client._request.assert_awaited_once_with(
        "PATCH",
        "v11/chargingstations/STATIONSERIAL",
        json={"offlineCharging": {"enabled": True, "failSafe": 6}},
        expected=(200, 201, 204),
    )


async def test_request_stats_count_endpoints_without_identifiers_and_rate_limits():
    """Diagnostics must show the Dashboard load per endpoint without serials or UUIDs.

    Large installations (many stations over many service locations) multiply
    per-station polling; the counters make that visible in a diagnostics export,
    so they must group by endpoint and never keep the identifiers in the path.
    """
    client = _client(
        session=_Session(requests=[_Response(200, {}), _Response(200, {}), _Response(429)])
    )
    client.async_ensure_auth = AsyncMock(return_value=True)

    await client.async_get_charging_station_details("5010012345")
    await client.async_get_charging_station_details("5010067890")
    with pytest.raises(SmappeeRateLimitError):
        await client.async_get_smart_devices(200001)

    stats = client.request_stats
    assert stats.requests_by_endpoint == {
        "GET v10/chargingstations/{}": 2,
        "GET v10/servicelocation/{}/homecontrol/smart/devices": 1,
    }
    assert stats.rate_limited == 1
    assert "5010012345" not in json.dumps(stats.requests_by_endpoint)


async def test_location_inventory_uses_only_the_two_read_endpoints():
    session = _Session(
        requests=[
            _Response(200, [{"type": "POWERBOX"}]),
            _Response(200, []),
            _Response(200, {"private": True}),
            _Response(200, None),
        ]
    )
    client = _client(session)
    client.async_ensure_auth = AsyncMock(return_value=True)
    assert await client.async_get_location_devices(321) == [{"type": "POWERBOX"}]
    assert await client.async_get_controllable_nodes(321) == []
    assert await client.async_get_location_devices(322) is None
    assert await client.async_get_controllable_nodes(322) is None
    assert [(method, url.split("/api/")[-1]) for method, url, _ in session.request_calls] == [
        ("GET", f"v10/servicelocation/{sid}/{path}")
        for sid in (321, 322)
        for path in ("devices", "homecontrol/controllablenodes")
    ]


async def test_command_diagnostics_separate_retries_repeats_and_device_ids():
    session = _Session(
        requests=[
            _Response(401),
            _Response(200),
            _Response(200),
            _Response(204),
            _Response(200),
            _Response(500),
            _Response(200),
        ]
    )
    client = _client(session)
    client.async_ensure_auth = AsyncMock(return_value=True)
    client._async_refresh_or_login = AsyncMock(return_value=True)
    await client.async_set_percentage_limit(111111, "private", 15)
    await client.async_set_led_brightness(222222, "private", 50)
    await client.async_set_percentage_limit(111111, "private", 15)
    await client.async_set_percentage_limit(111111, "private", 20)
    with pytest.raises(SmappeeServerError):
        await client.async_pause_charging(111111, "private")
    await client.async_execute_device_action(111111, "private", "secret", [{"name": "sensitive"}])
    stats = client.request_stats
    assert stats.auth_retries == 1
    assert sum(stats.requests_by_endpoint.values()) == 7
    summary = stats.write_summary()
    assert summary["total"] == 6
    assert summary["succeeded"] == 5
    assert summary["failed"] == 1
    assert summary["consecutive_repeats"] == 1
    assert summary["by_operation"] == {
        "setPercentageLimit": 3,
        "pauseCharging": 1,
        "setBrightness": 1,
        "other": 1,
    }
    assert summary["mean_device_interval_s"] >= 0
    led = stats.write_summary({("222222", "private")})
    assert led["by_operation"] == {"setBrightness": 1}
    assert led["mean_device_interval_s"] is None
    serialized = json.dumps([summary, stats.requests_by_endpoint])
    for secret in ("111111", "222222", "private", "secret", "sensitive"):
        assert secret not in serialized
        assert secret not in repr(stats)
