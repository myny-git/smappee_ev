"""A new charging session is queried promptly, whatever happened just before it."""

from datetime import UTC, datetime

import pytest

from custom_components.smappee_ev.sensor import ConnectorSessionRfidSensor
from tests import test_mqtt_bootstrap as bootstrap
from tests.test_session_transitions import CHARGING_STATE_TOPIC, CONNECTOR

entry = bootstrap.entry
online = bootstrap.online

MODULE = "custom_components.smappee_ev.coordinators.session_tracking"
EPOCH = 1_798_800_000


class _Timeline:
    """Run the real session tracking against a virtual clock and session list."""

    def __init__(self, online, monkeypatch):
        bucket = online.sites[1].stations["station-1"]
        self.coord = bucket.station_coordinator
        self.coord.cancel_delayed_refreshes()
        self.coord._shutting_down = False
        self.coord._session_tracking_started = True
        self.coord._last_session_api_attempt = 0
        self.coord.data.recent_sessions = []
        self.sensor = ConnectorSessionRfidSensor(
            self.coord, bucket.connectors[CONNECTOR].connector_client, 1, "station-1", CONNECTOR
        )
        self.now = 0
        self.timers: list[list] = []
        self.queries: list[int] = []
        self.sessions: list[tuple[int, dict]] = []
        monkeypatch.setattr(f"{MODULE}._now", lambda: float(EPOCH + self.now))
        monkeypatch.setattr(f"{MODULE}.async_call_later", lambda _h, d, cb: self._add(d, cb, None))
        monkeypatch.setattr(
            f"{MODULE}.async_track_time_interval",
            lambda _h, cb, i: self._add(i.total_seconds(), cb, i.total_seconds()),
        )
        monkeypatch.setattr(self.coord, "_async_get_recent_sessions", self._query)

    def _add(self, delay, callback, repeat):
        timer = [self.now + delay, callback, repeat]
        self.timers.append(timer)
        return lambda: self.timers.remove(timer) if timer in self.timers else None

    async def _query(self):
        self.queries.append(self.now)
        return [dict(session) for listed_at, session in self.sessions if listed_at <= self.now]

    def list_session(self, card: str, start: int, *, listed_at: int, end: int | None = None):
        """Let the Dashboard list a session from ``listed_at`` on."""
        session = {
            "id": start,
            "connectorUuid": CONNECTOR,
            "rfid": card,
            "from": (EPOCH + start) * 1000,
            "status": "STOPPED" if end else "STARTED",
        }
        if end:
            session["to"] = (EPOCH + end) * 1000
        self.sessions.append((listed_at, session))

    def mqtt(self, state: str) -> None:
        self.coord.apply_mqtt_properties(CHARGING_STATE_TOPIC, {"chargingState": state})

    async def run_until(self, end: int) -> None:
        while due := min((t for t in self.timers if t[0] <= end), key=lambda t: t[0], default=None):
            self.now = due[0]
            if due[2]:
                due[0] += due[2]
            else:
                self.timers.remove(due)
            await due[1](datetime.fromtimestamp(EPOCH + self.now, tz=UTC))
        self.now = end


@pytest.fixture
def timeline(online, monkeypatch):
    return _Timeline(online, monkeypatch)


async def _finish_first_session(timeline) -> None:
    """End a session at 0 and let its last final refresh run at 300."""
    timeline.coord.data.connectors[CONNECTOR].session_state = "Started"
    timeline.list_session("CARD1", -600, listed_at=-600, end=0)
    timeline.mqtt("Stopped")
    await timeline.run_until(350)
    assert timeline.queries == [30, 120, 300]
    assert timeline.sensor.native_value is None


async def test_second_car_right_after_the_first_shows_its_own_card(timeline):
    """Discussion #382: the previous session's final refresh delayed the new card."""
    await _finish_first_session(timeline)
    timeline.list_session("CARD2", 350, listed_at=350)
    timeline.mqtt("Started")
    await timeline.run_until(370)
    assert timeline.queries[3:] == [370]
    assert timeline.sensor.native_value == "CARD2"
    # Found: no further queries until the regular interval.
    await timeline.run_until(649)
    assert timeline.queries[3:] == [370]


async def test_late_dashboard_is_queried_again_but_not_endlessly(timeline):
    await _finish_first_session(timeline)
    timeline.list_session("CARD2", 350, listed_at=400)
    timeline.mqtt("Started")
    await timeline.run_until(649)
    assert timeline.queries[3:] == [370, 410]
    assert timeline.sensor.native_value == "CARD2"


async def test_session_that_never_appears_stops_after_three_queries(timeline):
    await _finish_first_session(timeline)
    timeline.mqtt("Started")
    await timeline.run_until(649)
    assert timeline.queries[3:] == [370, 410, 470]
    assert timeline.coord._session_start_refresh_unsubs == {}


async def test_previous_session_still_listed_as_running_is_not_the_new_one(timeline):
    timeline.coord.data.connectors[CONNECTOR].session_state = "Started"
    timeline.list_session("CARD1", -600, listed_at=-600)
    timeline.coord.data.recent_sessions = await timeline._query()
    timeline.queries.clear()
    timeline.mqtt("Stopped")
    timeline.mqtt("Started")
    timeline.list_session("CARD2", 1, listed_at=50)
    await timeline.run_until(200)
    assert timeline.queries == [20, 60]
    assert timeline.sensor.native_value == "CARD2"


async def test_card_swiped_long_after_plugging_in_is_found(timeline):
    """A charger can report a pause before the session itself begins."""
    timeline.mqtt("Suspended")
    await timeline.run_until(600)
    assert timeline.queries == [20, 60, 120]
    timeline.list_session("CARD2", 600, listed_at=600)
    timeline.mqtt("Started")
    await timeline.run_until(620)
    assert timeline.sensor.native_value == "CARD2"


async def test_pauses_in_a_known_session_do_not_cause_extra_queries(timeline):
    timeline.list_session("CARD1", 0, listed_at=0)
    timeline.mqtt("Started")
    await timeline.run_until(20)
    for second in range(30, 250, 20):
        timeline.mqtt("Suspended")
        await timeline.run_until(second)
        timeline.mqtt("Started")
    await timeline.run_until(270)
    assert timeline.queries == [20]


@pytest.mark.parametrize("stop", ["session end", "shutdown"])
async def test_pending_start_queries_are_cancelled(timeline, stop):
    timeline.mqtt("Started")
    await timeline.run_until(20)
    if stop == "shutdown":
        timeline.coord.cancel_delayed_refreshes()
        expected = []
    else:
        timeline.mqtt("Stopped")
        expected = [50, 140, 320]
    await timeline.run_until(1000)
    assert timeline.queries == [20, *expected]
