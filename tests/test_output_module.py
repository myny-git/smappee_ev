"""Regression tests for the two logical controls on a Dashboard Output Module."""

import asyncio
from datetime import timedelta
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr
import pytest

from custom_components.smappee_ev import output_module
from custom_components.smappee_ev.api import output_mqtt
from custom_components.smappee_ev.api.dashboard_client import (
    SmappeeDashboardClient,
    endpoint_template,
)
from custom_components.smappee_ev.api.errors import (
    SmappeeAuthenticationError,
    SmappeeConnectionError,
    SmappeeProtocolError,
    SmappeeRateLimitError,
    SmappeeServerError,
)
from custom_components.smappee_ev.api.mqtt_gateway import SmappeeMqtt, redact_mqtt_topic
from custom_components.smappee_ev.const import DASHBOARD_REFRESH_INTERVAL, DOMAIN
from custom_components.smappee_ev.device_diagnostics import gateway_type, module_inventory
from custom_components.smappee_ev.diagnostics import (
    _diagnostic_topic,
    async_get_config_entry_diagnostics,
)
from custom_components.smappee_ev.helpers import site_device_identifier
from custom_components.smappee_ev.models.runtime_data import RuntimeMode
from custom_components.smappee_ev.runtime_devices import current_device_identifiers
from custom_components.smappee_ev.runtime_lifecycle import async_shutdown_runtime_resources
from custom_components.smappee_ev.switch import (
    PARALLEL_UPDATES,
    SmappeeChargingSwitch,
    async_setup_entry,
)
from tests.factories import (
    make_config_entry,
    make_runtime_data,
    make_site_runtime,
    make_station_runtime,
)
from tests.ha_common import MockConfigEntry


def module(serial="unit_A", first=False, second=False):
    """The second control maps to channel 1, which has type NONE."""
    return {
        "type": "OUTPUT_MODULE",
        "serialNumber": serial,
        "active": True,
        "firmware": {"current": "1.28"},
        "output": {
            "channels": [
                {"id": 1, "type": "NONE", "enabled": True},
                {"id": 2, "type": "OUTPUT", "enabled": True},
            ],
            "controls": [
                {
                    "id": cid,
                    "name": name,
                    "serialNumber": serial,
                    "active": True,
                    "channels": [channel],
                    "updateChannel": {
                        "protocol": "MQTT",
                        "name": f"servicelocation/site-uuid/outputmodule/{serial}",
                        "userName": "site-uuid",
                        "password": "site-uuid",
                    },
                    "configurations": [
                        {
                            "name": state,
                            "id": f"{cid}/{state}_{state}",
                            "current": on == (state == "ON"),
                            "channelStates": ["NOT_INCLUDED", state] if channel == 2 else [state],
                        }
                        for state in ("ON", "OFF")
                    ],
                }
                for cid, name, channel, on in [
                    (2, "Heat water", 2, first),
                    (3, "Block heating", 1, second),
                ]
            ],
        },
    }


@pytest.fixture
def entry():
    dashboard = SmappeeDashboardClient(
        username=None,
        password=None,
        refresh_token=None,
        session=MagicMock(),
        token_update_callback=MagicMock(),
    )
    dashboard._request = AsyncMock(return_value=[module()])
    site = make_site_runtime(
        site_location_id=42,
        control_location_ids=[81, 82],
        stations={
            key: make_station_runtime(station_uuid=key, serial=key, coordinator=None)
            for key in ("first", "second")
        },
    )
    return make_config_entry(runtime_data=make_runtime_data(dashboard=dashboard, sites={42: site}))


async def setup(hass, entry):
    add = MagicMock()
    await async_setup_entry(hass, entry, add)
    return add.call_args.args[0]


async def test_two_stations_share_modules(hass, entry):
    client = entry.runtime_data.dashboard
    client._request.return_value = [module(), module("unit_B", True), {"type": "POWERBOX"}]
    config = MockConfigEntry(domain=DOMAIN, data={})
    config.add_to_hass(hass)
    config.runtime_data = entry.runtime_data
    registry = dr.async_get(hass)
    parent = registry.async_get_or_create(
        config_entry_id=config.entry_id, identifiers={site_device_identifier(42)}
    )
    a, b, c, d = await setup(hass, config)
    client._request.assert_awaited_once_with(
        "GET", "v10/servicelocation/42/devices", return_json=True
    )
    assert a.coordinator.update_interval == timedelta(seconds=60)
    assert timedelta(minutes=30) == DASHBOARD_REFRESH_INTERVAL
    assert a.name == "Heat water"
    assert b.name == "Block heating"
    assert a.device_info == b.device_info
    assert c.device_info == d.device_info
    assert a.device_info.via_device_id == parent.id
    devices = [
        registry.async_get_or_create_from_info(
            config_entry_id=config.entry_id, device_info=entity.device_info
        )
        for entity in (a, b, c, d)
    ]
    assert len({device.id for device in devices}) == 2
    assert a.device_info.sw_version == "1.28"
    assert a.device_info.identifiers != c.device_info.identifiers
    assert len({x.unique_id for x in (a, b, c, d)}) == 4
    assert "output_module:42:unit_A" in current_device_identifiers(entry)
    assert [x.is_on for x in (a, b, c, d)] == [False, False, True, False]
    client._request.return_value = [module(second=True)]
    await a.coordinator.async_refresh()
    assert b.is_on
    assert not a.is_on
    assert not c.available
    await async_shutdown_runtime_resources(entry.runtime_data)
    assert not a.available
    assert not b.available


async def test_all_four_dashboard_commands(hass, entry):
    client = entry.runtime_data.dashboard
    a, b = await setup(hass, entry)
    for switch, cid in [(a, 2), (b, 3)]:
        for enabled, state in [(True, "ON"), (False, "OFF")]:
            client._request.reset_mock()
            client._request.side_effect = [
                True,
                [module(first=enabled and cid == 2, second=enabled and cid == 3)],
            ]
            if enabled:
                await switch.async_turn_on()
            else:
                await switch.async_turn_off()
            assert client._request.await_args_list == [
                call(
                    "PUT",
                    f"v10/servicelocation/42/homecontrol/output/unit_A/controls/{cid}/state",
                    json={"id": f"{cid}/{state}_{state}", "name": state},
                    expected=(200, 201, 204),
                ),
                call("GET", "v10/servicelocation/42/devices", return_json=True),
            ]
            assert switch.is_on is enabled
            assert (b if cid == 2 else a).is_on is False
    assert client.request_stats.write_summary()["by_operation"] == {"setOutputState": 4}


async def test_opaque_ids_and_no_optimistic_write(hass, entry, delay):
    data = module()
    configs = data["output"]["controls"][0]["configurations"]
    configs[0]["id"] = "custom/config"
    configs.reverse()
    request = entry.runtime_data.dashboard._request
    request.return_value = [data]
    a, b = await setup(hass, entry)
    request.side_effect = [True] + [[data]] * 5
    with pytest.raises(HomeAssistantError) as err:
        await a.async_turn_on()
    assert err.value.translation_key == "output_unconfirmed"
    assert delay.await_args_list == [call(n) for n in (1, 2, 4, 8)]
    assert [c.args[0] for c in request.await_args_list] == ["GET", "PUT"] + ["GET"] * 5
    assert a.coordinator.diagnostics()["commands"][0]["result"] == "unconfirmed"
    assert request.await_args_list[1].kwargs["json"] == {"id": "custom/config", "name": "ON"}
    assert not a.is_on
    assert not b.is_on


async def test_failed_reads_keep_outputs_usable_until_expiry(hass, entry, delay):
    entry.pref_disable_polling = False
    client = entry.runtime_data.dashboard
    a, b = await setup(hass, entry)
    c = a.coordinator
    last_read = c._last_read
    written = MagicMock()
    remove = c.async_add_listener(written)
    client._request.side_effect = [SmappeeProtocolError(), None, True, [module(first=True)]]
    with pytest.raises(HomeAssistantError):
        await b.async_turn_on()
    assert client.request_stats.write_summary()["failed"] == 1
    delay.assert_not_awaited()
    assert a.available
    assert a.is_on is False
    assert c._stale_timer.when() == last_read + 180
    await a.async_turn_on()  # Still usable, and a successful read cancels the expiry.
    assert a.is_on
    assert c._stale_timer is None

    client._request.side_effect = TimeoutError()
    await c.async_refresh()
    await c.async_refresh()
    timer = c._stale_timer
    assert timer.when() == c._last_read + 180
    assert a.is_on
    timer.cancel()
    written.reset_mock()
    c._expire()
    written.assert_called_once_with()
    assert not a.available
    assert c.diagnostics()["states_expired"]
    requests = client._request.await_count
    with pytest.raises(HomeAssistantError) as err:
        await a.async_turn_on()
    assert err.value.translation_key == "output_unavailable"
    assert client._request.await_count == requests

    client._request.side_effect = None
    await c.async_refresh()
    assert a.available
    client._request.side_effect = TimeoutError()
    await c.async_refresh()
    timer = c._stale_timer
    entry.runtime_data.mode = RuntimeMode.MQTT_ONLY
    assert not a.available
    remove()
    await c.async_shutdown()
    assert timer.cancelled()


async def test_retained_state_never_confirms(hass, entry, delay):
    """OFF is already the retained state, but every readback fails."""
    a, _ = await setup(hass, entry)
    client = entry.runtime_data.dashboard
    client._request.side_effect = [True] + [TimeoutError()] * 5
    with pytest.raises(HomeAssistantError) as err:
        await a.async_turn_off()
    assert err.value.translation_key == "output_unconfirmed"
    command = a.coordinator.diagnostics()["commands"][0]
    assert command["result"] == "unconfirmed"
    assert len(command["reads"]) == 5
    assert all(
        not read["success"] and set(read["states"].values()) == {None} for read in command["reads"]
    )
    assert a.available
    await a.coordinator.async_shutdown()


@pytest.mark.parametrize(
    ("failure", "seconds"),
    [
        (TimeoutError(), 15),
        (SmappeeServerError("HTTP 503"), 15),
        (SmappeeRateLimitError(), 60),
    ],
)
async def test_failed_read_retry_interval(hass, entry, failure, seconds):
    entry.pref_disable_polling = False
    a, _ = await setup(hass, entry)
    c = a.coordinator
    remove = c.async_add_listener(MagicMock())
    entry.runtime_data.dashboard._request.side_effect = failure
    with patch.object(hass.loop, "call_at", wraps=hass.loop.call_at) as call_at:

        async def next_read():
            call_at.reset_mock()
            now = hass.loop.time()
            await c.async_refresh()
            (when,) = [
                item.args[0]
                for item in call_at.call_args_list
                if "refresh interval" in str(item.args[-1])
            ]
            return when - now

        assert await next_read() == pytest.approx(seconds, abs=1.5, rel=0)
        c._stale_timer.cancel()
        c._expire()
        assert await next_read() == pytest.approx(60, abs=1.5, rel=0)
    remove()
    await c.async_shutdown()


@pytest.mark.parametrize("failure", [SmappeeAuthenticationError("denied"), ConfigEntryAuthFailed()])
@pytest.mark.parametrize("after_timeout", [False, True])
async def test_auth_failure_stops_polling_and_mqtt_reads(hass, entry, failure, after_timeout):
    entry.pref_disable_polling = False
    a, _ = await setup(hass, entry)
    c = a.coordinator
    listener = MagicMock()
    remove = c.async_add_listener(listener)
    request = entry.runtime_data.dashboard._request
    try:
        if after_timeout:
            request.side_effect = TimeoutError()
            await c.async_refresh()
            assert a.available
            listener.reset_mock()
        request.side_effect = failure
        await c.async_refresh()
        assert c.last_exception is failure
        entry.async_start_reauth_if_available.assert_called_once_with(hass)
        listener.assert_called_once_with()
        assert c._unsub_refresh is None
        assert c._stale_timer is None
        assert not a.available
        c.request_mqtt_read()
        assert c._mqtt_timer is None
    finally:
        remove()
        await c.async_shutdown()


async def test_auth_failure_skips_discovery_retries(hass, entry):
    entry.runtime_data.dashboard._request.side_effect = SmappeeAuthenticationError("denied")
    assert await setup(hass, entry) == []
    c = entry.runtime_data.sites[42].output_coordinator
    try:
        entry.async_start_reauth_if_available.assert_called_once_with(hass)
        assert not c._tasks
    finally:
        await c.async_shutdown()


@pytest.mark.parametrize("during_write", [True, False])
async def test_auth_failure_stops_command_readbacks(hass, entry, delay, during_write):
    a, _ = await setup(hass, entry)
    request = entry.runtime_data.dashboard._request
    request.reset_mock()
    failure = SmappeeAuthenticationError("denied")
    request.side_effect = [failure] if during_write else [True, failure]
    try:
        with pytest.raises(HomeAssistantError) as caught:
            await a.async_turn_on()
        assert caught.value.translation_key == "reauth_required"
        entry.async_start_reauth_if_available.assert_called_once_with(hass)
        assert request.await_count == (1 if during_write else 2)
        delay.assert_not_awaited()
        assert not a.available
    finally:
        await a.coordinator.async_shutdown()


async def test_queued_output_reports_reauth_when_first_write_is_denied(hass, entry):
    a, b = await setup(hass, entry)
    client = entry.runtime_data.dashboard
    started, release = asyncio.Event(), asyncio.Event()

    async def denied(*args):
        started.set()
        await release.wait()
        raise SmappeeAuthenticationError("denied")

    client.async_set_output_state = AsyncMock(side_effect=denied)
    async with asyncio.timeout(2):
        first = asyncio.create_task(a.async_turn_on())
        await started.wait()
        second = asyncio.create_task(b.async_turn_on())
        await asyncio.sleep(0)
        assert len(a.coordinator._pending) == 2
        release.set()
        results = await asyncio.gather(first, second, return_exceptions=True)

    for result in results:
        assert isinstance(result, HomeAssistantError)
        assert result.translation_key == "reauth_required"
    client.async_set_output_state.assert_awaited_once()
    entry.async_start_reauth_if_available.assert_called_once_with(hass)
    queued = a.coordinator.diagnostics()["commands"][-1]
    assert queued["put"] == "not_sent"
    assert queued["result"] == "unavailable"
    assert not a.coordinator._pending


async def test_poll_auth_failure_during_write_reports_reauth_before_readback(hass, entry):
    a, _ = await setup(hass, entry)
    client = entry.runtime_data.dashboard
    started, release = asyncio.Event(), asyncio.Event()

    async def accepted(*args):
        started.set()
        await release.wait()
        return True

    client.async_set_output_state = AsyncMock(side_effect=accepted)
    client.async_get_location_devices = AsyncMock(side_effect=SmappeeAuthenticationError("denied"))
    async with asyncio.timeout(2):
        pending = asyncio.create_task(a.async_turn_on())
        await started.wait()
        await a.coordinator.async_refresh()
        release.set()
        with pytest.raises(HomeAssistantError) as caught:
            await pending

    assert caught.value.translation_key == "reauth_required"
    client.async_get_location_devices.assert_awaited_once()
    client.async_set_output_state.assert_awaited_once()
    entry.async_start_reauth_if_available.assert_called_once_with(hass)
    command = a.coordinator.diagnostics()["commands"][-1]
    assert command["put"] == "accepted"
    assert command["result"] == "unconfirmed"
    assert not command["reads"]
    assert not a.coordinator._pending


async def test_skip_invalid_or_ambiguous_controls(hass, entry):
    data = module()
    rows = data["output"]["controls"]
    row = rows[0]
    rows.extend(
        [
            None,
            dict(row, id=4, active=False),
            dict(row, id=5, configurations=[]),
            dict(row, id=6, serialNumber="wrong"),
            dict(row, id="../4"),
            dict(row, id=7),
            dict(row, id=7),
            dict(row, id=8, configurations=[{"id": "a", "name": "ON"}, {"id": "a", "name": "OFF"}]),
        ]
    )
    rows[1]["configurations"][0]["current"] = True
    entry.runtime_data.dashboard._request.return_value = [
        None,
        module("bad/path"),
        module(True),
        dict(module("inactive"), active=False),
        module("dup"),
        module("dup"),
        data,
    ]
    a, b = await setup(hass, entry)
    assert a.available
    assert not b.available
    assert b.is_on is None
    with pytest.raises(HomeAssistantError):
        await b.async_turn_off()
    assert entry.runtime_data.dashboard._request.await_count == 1


@pytest.mark.parametrize("response", [[], None, TimeoutError()])
async def test_optional_inventory(hass, entry, response):
    client = entry.runtime_data.dashboard
    entry.runtime_data.mode = RuntimeMode.MQTT_ONLY
    assert await setup(hass, entry) == []
    client._request.assert_not_awaited()
    entry.runtime_data.mode = RuntimeMode.NORMAL
    client._request.side_effect = [response]
    assert await setup(hass, entry) == []
    assert client._request.await_count == 1
    coordinator = entry.runtime_data.sites[42].output_coordinator
    assert bool(coordinator._tasks) == (response != [])
    await coordinator.async_shutdown()


async def test_reject_unsafe_paths(entry):
    client = entry.runtime_data.dashboard
    with pytest.raises(SmappeeProtocolError):
        await client.async_set_output_state(42, "../test", "2", "config", True)
    client._request.assert_not_awaited()
    assert (
        endpoint_template(
            "PUT", "v10/servicelocation/42/homecontrol/output/unit/controls/test/state"
        )
        == "PUT v10/servicelocation/{}/homecontrol/output/{}/controls/{}/state"
    )
    assert gateway_type("SMAPPEE2") == "SMAPPEE2"
    assert module_inventory({"modules": [{"type": "SMAPPEE2"}]})["items"][0]["type"] == "SMAPPEE2"


@pytest.fixture
def delay(monkeypatch):
    mock = AsyncMock()
    monkeypatch.setattr(output_module, "_wait", mock)
    return mock


async def test_dashboard_lags_each_of_four_commands(hass, entry, delay):
    a, b = await setup(hass, entry)
    client = entry.runtime_data.dashboard
    before = module()
    for switch, enable, first, second in (
        (a, True, True, False),
        (b, True, True, True),
        (a, False, False, True),
        (b, False, False, False),
    ):
        after = module(first=first, second=second)
        client._request.reset_mock()
        client._request.side_effect = [True, [before], TimeoutError(), [after]]
        if enable:
            await switch.async_turn_on()
        else:
            await switch.async_turn_off()
        assert (a.is_on, b.is_on) == (first, second)
        assert [c.args[0] for c in client._request.await_args_list] == ["PUT", "GET", "GET", "GET"]
        before = after
    assert delay.await_args_list == [call(1), call(2)] * 4
    commands = a.coordinator.diagnostics()["commands"]
    assert [c["output"] for c in commands] == ["output_1", "output_2"] * 2
    assert all(c["result"] == "confirmed" and not c["other_changed"] for c in commands)
    assert commands[0]["reads"][1]["success"] is False


@pytest.mark.parametrize(
    "failure",
    [TimeoutError(), SmappeeConnectionError("lost reply"), SmappeeServerError("HTTP 504")],
)
async def test_lost_response_confirmed_and_other_change_recorded(hass, entry, failure):
    a, b = await setup(hass, entry)
    client = entry.runtime_data.dashboard
    client._request.side_effect = [failure, [module(first=True, second=True)]]
    await a.async_turn_on()
    assert a.is_on
    assert b.is_on
    assert client._request.await_count == 3
    command = a.coordinator.diagnostics()["commands"][0]
    assert command["put"] == "unknown"
    assert command["other_changed"]
    assert not command["other_commanded"]
    assert command["confirmed_after_s"] is not None
    assert command["reads"][0]["states"] == {"output_1": True, "output_2": True}


async def test_service_wait_does_not_hold_charger_or_other_output(hass, entry, delay):
    a, b = await setup(hass, entry)
    client = entry.runtime_data.dashboard
    started, resume = asyncio.Event(), asyncio.Event()

    async def hold(_seconds):
        started.set()
        await resume.wait()

    delay.side_effect = hold
    client._request.side_effect = [
        True,
        [module()],
        True,
        [module(second=True)],
        [module(first=True, second=True)],
    ]
    charger = object.__new__(SmappeeChargingSwitch)
    charger.parallel_updates = a.parallel_updates = b.parallel_updates = asyncio.Semaphore(
        PARALLEL_UPDATES
    )
    async with asyncio.timeout(2):
        pending = asyncio.create_task(a.async_request_call(a.async_turn_on()))
        await started.wait()
        assert not a.is_on
        assert not charger.parallel_updates.locked()
        action = AsyncMock()
        await charger.async_request_call(action())
        action.assert_awaited_once()
        await b.async_request_call(b.async_turn_on())
        assert b.is_on
        assert not pending.done()
        resume.set()
        await pending
        assert a.is_on


@pytest.mark.parametrize("shutdown", [False, True])
async def test_cancel_pending_check(hass, entry, delay, shutdown):
    a, _ = await setup(hass, entry)
    client = entry.runtime_data.dashboard
    client._request.side_effect = [True, [module()], True, [module()]]
    waiting = asyncio.Event()

    async def hold(_seconds):
        waiting.set()
        await asyncio.Event().wait()

    delay.side_effect = hold
    async with asyncio.timeout(2):
        first = asyncio.create_task(a.async_turn_on())
        await waiting.wait()
        if shutdown:
            await async_shutdown_runtime_resources(entry.runtime_data)
        else:
            await a.async_turn_off()
        await first
    history = a.coordinator.diagnostics()["commands"]
    assert history[0]["result"] == ("cancelled" if shutdown else "superseded")
    assert client._request.await_count == (3 if shutdown else 5)
    assert not a.coordinator._tasks


class LiveDashboard:
    """Apply PUTs to a model and optionally hold the first GET or the second PUT."""

    def __init__(self, client):
        self.states = {"2": False, "3": False}
        self.calls = []
        self.get_gate = asyncio.Event()
        self.put_gate = asyncio.Event()
        client._request.side_effect = self.respond

    async def respond(self, method, path, **kwargs):
        if method == "PUT":
            control, name = path.split("/")[-2], kwargs["json"]["name"]
            self.calls.append((control, name))
            if len(self.calls) == 2:
                await self.put_gate.wait()
            self.states[control] = name == "ON"
            return True
        await self.get_gate.wait()
        return [module(first=self.states["2"], second=self.states["3"])]


@pytest.mark.parametrize(
    "clicks",
    [
        [("2", "ON"), ("2", "OFF"), ("2", "ON")],
        [("2", "ON"), ("2", "OFF"), ("3", "ON")],
        [("2", "ON"), ("3", "ON"), ("2", "OFF")],
    ],
    ids=["same output", "other output", "queued behind other output"],
)
async def test_superseding_during_read_never_drops_a_command(hass, entry, clicks):
    """Cancelling a GET would make HA refuse the next click as unavailable."""
    switches = dict(zip(("2", "3"), await setup(hass, entry), strict=True))
    dashboard = LiveDashboard(entry.runtime_data.dashboard)
    tasks = []
    async with asyncio.timeout(2):
        for control, name in clicks:
            switch = switches[control]
            action = switch.async_turn_on if name == "ON" else switch.async_turn_off
            tasks.append(asyncio.create_task(action()))
            for _ in range(10):
                await asyncio.sleep(0)
            assert all(item.available for item in switches.values())
        dashboard.put_gate.set()
        dashboard.get_gate.set()
        await asyncio.gather(*tasks)
    assert dashboard.calls == clicks
    expected = {"2": False, "3": False} | {control: name == "ON" for control, name in clicks}
    assert {control: item.is_on for control, item in switches.items()} == expected


async def test_other_command_is_not_reported_as_side_effect(hass, entry):
    a, b = await setup(hass, entry)
    dashboard = LiveDashboard(entry.runtime_data.dashboard)
    dashboard.put_gate.set()
    async with asyncio.timeout(2):
        first = asyncio.create_task(a.async_turn_on())
        for _ in range(10):
            await asyncio.sleep(0)
        second = asyncio.create_task(b.async_turn_on())
        for _ in range(10):
            await asyncio.sleep(0)
        assert len(dashboard.calls) == 2
        dashboard.get_gate.set()
        await asyncio.gather(first, second)
    for command in a.coordinator.diagnostics()["commands"]:
        assert command["other_commanded"]
        assert not command["other_changed"]

    # A confirmed command does not explain a later change on that output.
    dashboard.states["3"] = False
    await a.async_turn_off()
    assert a.coordinator.diagnostics()["commands"][-1]["other_changed"]
    await b.async_turn_on()
    dashboard.states["2"] = True
    await a.coordinator.async_refresh()
    dashboard.states["2"] = False
    await b.async_turn_off()
    command = a.coordinator.diagnostics()["commands"][-1]
    assert command["other_changed"]
    assert not command["other_commanded"]


async def test_mqtt_message_gets_one_later_read(hass, entry):
    """The first read can precede the Dashboard update that the message announced."""
    a, _ = await setup(hass, entry)
    c = a.coordinator
    client = entry.runtime_data.dashboard
    client._request.reset_mock()
    client._request.side_effect = [[module()], [module(first=True)]]

    async def fire():
        c._mqtt_timer.cancel()
        c._mqtt_read()
        await asyncio.gather(*c._tasks)

    c.request_mqtt_read()
    await fire()
    assert not a.is_on
    assert c._mqtt_timer.when() == pytest.approx(hass.loop.time() + 10, abs=0.1, rel=0)
    await fire()
    assert a.is_on
    assert c._mqtt_timer is None
    assert client._request.await_count == 2


async def test_refresh_order_and_serial_puts(hass, entry):
    a, b = await setup(hass, entry)
    client = entry.runtime_data.dashboard
    put_started, allow_put, read_started, allow_read = (asyncio.Event() for _ in range(4))
    second_put = asyncio.Event()
    calls = []

    async def respond(method, *args, **kwargs):
        calls.append(method)
        if method == "PUT":
            if put_started.is_set():
                second_put.set()
            put_started.set()
            await allow_put.wait()
            return True
        if not read_started.is_set():
            read_started.set()
            await allow_read.wait()
            return [module()]
        return [module(first=True, second=True)]

    client._request.side_effect = respond
    async with asyncio.timeout(2):
        stale = asyncio.create_task(a.coordinator.async_refresh())
        await read_started.wait()
        first = asyncio.create_task(a.async_turn_on())
        await put_started.wait()
        second = asyncio.create_task(b.async_turn_on())
        await asyncio.sleep(0)
        assert calls == ["GET", "PUT"]
        allow_put.set()
        await second_put.wait()
        await asyncio.sleep(0)
        assert calls.count("GET") == 1
        allow_read.set()
        await asyncio.gather(stale, first, second)
    assert a.is_on
    assert b.is_on


async def test_initial_read_retries_then_adds_once(hass, entry, delay):
    entry.runtime_data.dashboard._request.side_effect = [
        None,
        TimeoutError(),
        [module()],
        [module()],
    ]
    added = MagicMock()
    await async_setup_entry(hass, entry, added)
    coordinator = entry.runtime_data.sites[42].output_coordinator
    await asyncio.gather(*coordinator._tasks)
    await coordinator.async_refresh()
    assert delay.await_args_list == [call(15), call(30)]
    entities = [entity for args in added.call_args_list for entity in args.args[0]]
    assert [entity.name for entity in entities] == ["Heat water", "Block heating"]
    assert not coordinator._tasks


async def test_history_keeps_only_last_ten(hass, entry):
    a, _ = await setup(hass, entry)
    entry.runtime_data.dashboard._request.side_effect = [True, [module(first=True)]] + [
        True,
        [module()],
    ] * 10
    await a.async_turn_on()
    for _ in range(10):
        await a.async_turn_off()
    commands = a.coordinator.diagnostics()["commands"]
    assert len(commands) == 10
    assert not any(command["requested"] for command in commands)


@pytest.fixture
def gateway(entry):
    gw = SmappeeMqtt(
        service_location_uuid="site-uuid",
        service_location_id=42,
        serial_number="station",
        client_id="normal",
        on_properties=MagicMock(),
    )
    entry.runtime_data.mqtt[42] = gw
    return gw


async def test_only_module_topics_added_on_connect_and_reconnect(hass, entry, gateway):
    """Discovery shares the gateway and subscribes once per module across refreshes."""
    client = AsyncMock()
    client.subscribe.return_value = (1,)
    await gateway._subscribe_all(client)
    original = client.subscribe.await_args_list.copy()
    entry.runtime_data.dashboard._request.return_value = [module(), module("unit_B")]
    first, *_ = await setup(hass, entry)
    await first.coordinator.async_refresh()
    assert not first.coordinator._tasks
    expected = [
        call(f"servicelocation/site-uuid/outputmodule/{serial}/#", qos=1)
        for serial in ("unit_A", "unit_B")
    ]
    for _ in range(2):
        client.subscribe.reset_mock()
        await gateway._subscribe_all(client)
        assert client.subscribe.await_args_list == original + expected
    await async_shutdown_runtime_resources(entry.runtime_data)


async def test_mqtt_refresh_bounded_and_anonymous(hass, entry, gateway):
    a, b = await setup(hass, entry)
    c = a.coordinator
    assert c._mqtt_timer is None
    channel = module()["output"]["controls"][0]["updateChannel"]
    topic = channel["name"]
    assert not gateway.register_output_topic("unit_A", dict(channel, userName="other"), MagicMock())
    assert not gateway.register_output_topic(
        "unit_A", dict(channel, name="servicelocation/site-uuid/#"), MagicMock()
    )
    assert not gateway.register_output_topic(
        "unit_A", dict(channel, name=topic.replace("site-uuid", "child")), MagicMock()
    )
    mqtt = AsyncMock()
    mqtt.subscribe.return_value = [SimpleNamespace(value=1)]
    await gateway._subscribe_all(mqtt)
    assert [c.args[0] for c in mqtt.subscribe.await_args_list].count(topic + "/#") == 1
    assert not gateway._dispatch_output(topic + "2", "{}")
    assert gateway._dispatch_output(topic, "not JSON")
    assert c.messages["unit_A"].stats.last_json is False
    timer = c._mqtt_timer
    assert timer.when() == pytest.approx(hass.loop.time() + 1, abs=0.1, rel=0)
    for _ in range(50):
        assert gateway._dispatch_output(
            topic + "/private", '{"state":true,"secret":"credentials","123456789":"hidden"}'
        )
    assert c._mqtt_timer is timer
    assert not a.is_on
    assert not b.is_on
    gateway._on_properties.assert_not_called()
    client = entry.runtime_data.dashboard
    timer.cancel()
    c._mqtt_read()
    gateway._dispatch_output(topic, "{}")
    await asyncio.sleep(0)
    assert client._request.await_count == 2
    assert c._mqtt_timer.when() == pytest.approx(hass.loop.time() + 10, abs=0.1, rel=0)
    assert not a.is_on
    gateway._dispatch_output(
        topic + "/private", '{"controls":[],"secret":"credentials","123456789":"hidden"}'
    )
    client._request.return_value = [module(first=True)]
    client.async_get_smart_devices = AsyncMock(return_value=[])
    client.async_get_controllable_nodes = AsyncMock(return_value=[])
    with patch(
        "custom_components.smappee_ev.diagnostics.async_get_integration", new_callable=AsyncMock
    ):
        report = await async_get_config_entry_diagnostics(hass, entry)
    detail = report["sites_detail"][0]
    info = detail["output_modules"]
    (sub,) = info["mqtt"]
    assert sub["registered"]
    assert sub["subscription"] == "accepted"
    assert sub["received"] == 53
    assert sub["last_json"]
    assert sub["last_received"]
    assert sub["last_fields"] == ("<other>", "controls")
    assert sub["last_topic"] == "servicelocation/<location>/outputmodule/<module>/<other>"
    assert "search" not in info
    item = detail["smart_devices"][0]["hardware_devices"]["items"][0]
    assert item["output_count"] == 2
    assert item["output_controls"][0]["is_on"] is True
    assert item["output_controls"][0]["ha_is_on"] is False
    assert item["output_controls"][0]["alias"] == sub["outputs"][0]
    assert not a.is_on
    export = json.dumps(
        [item, info, redact_mqtt_topic(topic + "/private"), _diagnostic_topic(topic + "/private")]
    )
    for secret in (
        "unit_A",
        "site-uuid",
        "Heat water",
        "Block heating",
        "secret",
        "private",
        "2/ON_ON",
        "credentials",
        "password",
        "123456789",
        "hidden",
    ):
        assert secret not in export
    pending = c._mqtt_timer
    await async_shutdown_runtime_resources(entry.runtime_data)
    assert pending.cancelled()


async def test_late_registration_and_refused_subscription(hass, entry, gateway, delay):
    entry.runtime_data.dashboard._request.side_effect = [TimeoutError(), [module()]]
    client = AsyncMock()
    client.subscribe.return_value = (128,)
    gateway._client = client
    await setup(hass, entry)
    c = entry.runtime_data.sites[42].output_coordinator
    await asyncio.gather(*c._tasks)
    await asyncio.gather(*gateway._output_tasks)
    client.subscribe.assert_awaited_once_with(
        "servicelocation/site-uuid/outputmodule/unit_A/#", qos=1
    )
    assert c.diagnostics()["mqtt"][0]["subscription"] == "rejected"
    charger = "servicelocation/site-uuid/etc/carcharger/acchargingcontroller/v1/devices/d/state"
    gateway._dispatch_message(charger, {"state": "ok"}, "")
    gateway._on_properties.assert_called_once_with(charger, {"state": "ok"})
    await async_shutdown_runtime_resources(entry.runtime_data)


async def test_output_routing_before_json_decode(gateway, monkeypatch):
    channel = module()["output"]["controls"][0]["updateChannel"]
    sub = output_mqtt.OutputSubscription(MagicMock())
    assert gateway.register_output_topic("unit_A", channel, sub)
    client = MagicMock()
    client.__aenter__.return_value = client
    client.subscribe = AsyncMock(return_value=(1,))
    client.publish = AsyncMock()

    async def messages():
        yield SimpleNamespace(topic=channel["name"], payload=b"binary")
        yield SimpleNamespace(topic=channel["name"] + "/state", payload=b'{"current":true}')
        gateway.begin_shutdown()

    client.messages = messages()
    monkeypatch.setattr(
        "custom_components.smappee_ev.api.mqtt_gateway.Client", MagicMock(return_value=client)
    )
    await gateway._runner_main(MagicMock())
    assert sub.stats.received == 2
    assert sub.notify.call_count == 2
    gateway._on_properties.assert_not_called()


async def test_optional_subscription_failures_are_isolated(hass, entry, gateway):
    a, _ = await setup(hass, entry)
    sub = a.coordinator.messages["unit_A"]
    client = AsyncMock()
    client.subscribe.side_effect = [None, TimeoutError(), (0,)]
    for expected in ["unknown", "unknown", "accepted"]:
        await sub.attach(client, "base")
        assert sub.subscription == expected
    assert a.available
    await async_shutdown_runtime_resources(entry.runtime_data)


async def test_rejected_command_cannot_explain_other_output_change(hass, entry):
    """A refused command must not hide a later unexpected relay change."""
    a, b = await setup(hass, entry)
    entry.runtime_data.dashboard._request.side_effect = [
        SmappeeProtocolError("HTTP 400"),
        [module()],
        True,
        [module(first=True, second=True)],
    ]
    with pytest.raises(HomeAssistantError):
        await b.async_turn_on()
    await a.async_turn_on()
    last = a.coordinator.diagnostics()["commands"][-1]
    assert last["other_changed"]
    assert not last["other_commanded"]


async def test_confirmation_records_its_own_read_before_another_refresh(hass, entry, delay):
    """A queued refresh may finish before the original verification task resumes."""
    a, _ = await setup(hass, entry)
    queued = []

    async def respond(method, *args, **kwargs):
        if method == "PUT":
            return True
        if not queued:
            queued.append(asyncio.create_task(a.coordinator.async_refresh()))
            return [module()]
        return [module(first=True)]

    entry.runtime_data.dashboard._request.side_effect = respond
    await a.async_turn_on()
    await asyncio.gather(*queued)
    reads = a.coordinator.diagnostics()["commands"][0]["reads"]
    assert [read["states"]["output_1"] for read in reads] == [False, True]
    delay.assert_awaited_once_with(1)
