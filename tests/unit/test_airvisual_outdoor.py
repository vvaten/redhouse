"""Tests for the AirVisual Outdoor logger loop. A fake clock drives it: no test
sleeps, and no call reaches the network or InfluxDB."""

import asyncio
import copy
import datetime
import json
import logging
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import aiohttp
import pytest
import pytz
from multidict import CIMultiDict

from src.common.control_lock import control_lock
from src.common.json_logger import JSONDataLogger
from src.data_collection import airvisual_alerts as alerts
from src.data_collection import airvisual_http as http
from src.data_collection import airvisual_outdoor as outdoor
from src.data_collection import airvisual_schedule as sched
from src.data_collection.airvisual_config import validate_air_quality_section
from src.data_collection.airvisual_outdoor import FetchResult, Io, OutdoorLogger

FIXTURES = Path(__file__).parent / "fixtures" / "airvisual"
HELSINKI = pytz.timezone("Europe/Helsinki")
# Not a real device URL; every log line and file is searched for it
URL = "https://example.invalid/v2/secret-device-token-xyzzy"
SECRET = "secret-device-token-xyzzy"
SMOKE_HOLD_OFF = {
    "mode": "off",
    "state_file": "unused",
    "min_hold_minutes": 15,
    "release_minutes": 10,
    "near_base_ug": 5.0,
}
SECTION = {
    "day_start_local": "07:00",
    "day_end_local": "22:00",
    "day_interval_s": 120,
    "night_interval_s": 3000,
    "sweep_interval_s": 125,
    "phase_mode": "sweep",
    "poll_second": 20,
    "timestamp_offset_s": 20,
    "backoff_429_s": [900, 1800, 3600],
    "error_streak": 3,
    "error_wait_s": 600,
    "stale_alert_s": 600,
    "http_timeout_s": 20,
    "shared_dir": "/var/lib/redhouse-shared/airvisual_outdoor",
    "locations": [{"from_utc": "2025-11-01T00:00:00Z", "location": "main_entrance"}],
}
# A reply of 2026-11-28 09:23 UTC; the clock of the tests sits at that time
REPLY_TIME_S = datetime.datetime(2026, 11, 28, 9, 23, 39, tzinfo=datetime.timezone.utc).timestamp()
NIGHT_START_S = HELSINKI.localize(datetime.datetime(2026, 11, 28, 23, 0)).timestamp()
HEADERS = {"date": "Sat, 28 Nov 2026 09:23:39 GMT", "x-ratelimit-limit": "30"}
SIX_HOURS_S = 6 * 3600
HOUR_S = 3600


def body(number=1):
    return json.loads((FIXTURES / f"device_{number}.json").read_text(encoding="utf-8"))


def good(number=1, remaining="29", fetch_ms=150.0):
    headers = {**HEADERS, "x-ratelimit-remaining": remaining}
    return FetchResult(200, headers, body(number), None, fetch_ms)


def later(seconds, newest_only=False):
    """A good reply whose readings, or only its newest, are `seconds` after those of device_1."""
    shifted = body(1)
    instant = shifted["historical"]["instant"]
    for reading in instant[:1] if newest_only else instant:
        moved = datetime.datetime.fromisoformat(reading["ts"].replace("Z", "+00:00"))
        reading["ts"] = (moved + datetime.timedelta(seconds=seconds)).strftime(
            "%Y-%m-%dT%H:%M:%S.000Z"
        )
    return FetchResult(200, {**HEADERS, "x-ratelimit-remaining": "29"}, shifted, None, 150.0)


def failed(error, status=0, headers=None):
    return FetchResult(status, headers or {}, None, error, 20000.0)


class Harness:
    """The logger with every outside call replaced and a clock that only the
    fake fetch and the fake sleep move."""

    def __init__(
        self, results, start_s=REPLY_TIME_S, fetch_s=1.7, overshoot_s=0.0, state=None, **settings
    ):
        self.now = start_s
        self.fetch_s = fetch_s
        self.overshoot_s = overshoot_s
        self.results = results if results == "live" else list(results)
        self.fetch_starts = []
        self.written = []
        self.json_logs = []
        self.saved = []
        self.mails = []
        self.mail_result = True
        self.sleeps = []
        # The monotonic clock moves with sleeps and fetches, never with a wall clock jump
        self.mono = 1000.0
        self.mono_starts = []
        self.synced = True
        self.sync_checks = 0
        # Real writes end within milliseconds; the blocked-writer test turns this off
        self.settle_writes = True
        self.jumps = {}
        self.newest_stored = None
        self.settings = validate_air_quality_section({**SECTION, **settings})
        self.logger = OutdoorLogger(self.settings, state or sched.initial_state(), self.io())

    def io(self):
        return Io(
            fetch=self.fetch,
            clock=lambda: self.now,
            sleep=self.sleep,
            write_points=self.written.append,
            json_log=lambda data, meta: self.json_logs.append((data, meta)),
            save_state=lambda state: self.saved.append(copy.deepcopy(state)),
            mail=self.mail,
            newest_stored=self.read_newest,
            monotonic=lambda: self.mono,
            clock_synced=self.check_synced,
        )

    def check_synced(self):
        self.sync_checks += 1
        if isinstance(self.synced, Exception):
            raise self.synced
        if callable(self.synced):
            return self.synced(self)
        return self.synced

    def read_newest(self):
        if isinstance(self.newest_stored, Exception):
            raise self.newest_stored
        return self.newest_stored

    async def fetch(self):
        self.fetch_starts.append(self.now)
        self.mono_starts.append(self.mono)
        self.now += self.fetch_s
        self.mono += self.fetch_s
        if self.results == "live":
            return self.live()
        return self.results.pop(0) if len(self.results) > 1 else self.results[0]

    async def sleep(self, seconds):
        # A real sleep wakes a little late, and the wall clock may jump meanwhile
        self.sleeps.append(seconds)
        # The loop sleeps in steps of 60 s: 20000 of them is over 13 days of fake time
        assert len(self.sleeps) < 20000, "the loop sleeps and never calls"
        if self.settle_writes:
            pending = [*self.logger._writes]
            if self.logger._mail_task is not None:
                pending.append(self.logger._mail_task)
            await asyncio.gather(*pending, return_exceptions=True)
        self.now += seconds + self.overshoot_s + self.jumps.get(len(self.sleeps), 0.0)
        self.mono += seconds + self.overshoot_s
        await asyncio.sleep(0)

    def live(self, number=1):
        """A good reply whose newest reading is the last :49 stamp before the clock."""
        newest = datetime.datetime.fromisoformat(
            body(number)["historical"]["instant"][0]["ts"].replace("Z", "+00:00")
        ).timestamp()
        shift = (self.now - newest) // 60 * 60
        shifted = body(number)
        for reading in shifted["historical"]["instant"]:
            moved = datetime.datetime.fromisoformat(reading["ts"].replace("Z", "+00:00"))
            moved += datetime.timedelta(seconds=shift)
            reading["ts"] = moved.strftime("%Y-%m-%dT%H:%M:%S.000Z")
        return FetchResult(200, HEADERS, shifted, None, 100.0)

    def mail(self, subject, body_text):
        self.mails.append((self.now, subject, body_text))
        return self.mail_result

    def run(self, polls, refuse_wait=False):
        """Run the loop. A loop that never calls fails after 10 s instead of spinning."""

        async def bounded():
            return await asyncio.wait_for(self.logger.run(polls, refuse_wait=refuse_wait), 10)

        return asyncio.run(bounded())

    def lines(self, batch=-1):
        return [point.to_line_protocol() for point in self.written[batch]]


class TestOnePoll:
    def test_a_good_reply_writes_60_readings_and_one_poll_point(self):
        harness = Harness([good()])
        assert harness.run(1) == 0
        assert len(harness.written) == 1
        lines = harness.lines()
        assert [line.split(",")[0] for line in lines].count("airvisual_outdoor") == 60
        poll = [line for line in lines if line.startswith("airvisual_poll")]
        assert len(poll) == 1 and "phase_mode=sweep" in poll[0]

    def test_the_poll_point_records_the_call(self):
        harness = Harness([good(remaining="29", fetch_ms=150.0)])
        harness.run(1)
        poll = [p for p in harness.written[0] if p.to_line_protocol().startswith("airvisual_poll")]
        fields = dict(poll[0]._fields)
        assert fields["http_status"] == 200
        assert (fields["rate_limit"], fields["rate_remaining"]) == (30, 29)
        assert (fields["n_readings"], fields["n_new"], fields["got_new_minute"]) == (60, 60, 1)
        assert fields["fetch_ms"] == 150.0
        # The call began 50 s after the newest stamp of 09:22:49 (clock at 09:23:39)
        assert fields["newest_age_s"] == pytest.approx(50.0)
        assert (fields["delay_lo_s"], fields["delay_hi_s"]) == pytest.approx((-10.0, 50.0))
        # Server date 09:23:39, the reply ended 1.7 s later by the Pi clock
        assert fields["clock_skew_s"] == pytest.approx(-1.7)
        assert (fields["cadence"], fields["interval_s"]) == (sched.CADENCE_DAY, 125)
        assert fields["slot_error_s"] == pytest.approx(0.0)
        assert fields["poll_second"] == int(REPLY_TIME_S) % 120

    def test_a_second_reply_with_the_same_newest_minute_counts_no_new_minute(self):
        harness = Harness([good(1), good(1)])
        harness.run(2)
        poll = [p for p in harness.written[1] if p.to_line_protocol().startswith("airvisual_poll")]
        fields = dict(poll[0]._fields)
        assert (fields["n_new"], fields["got_new_minute"]) == (0, 0)

    def test_a_later_reply_counts_its_new_minutes(self):
        harness = Harness([good(1), good(2)])
        harness.run(2)
        poll = [p for p in harness.written[1] if p.to_line_protocol().startswith("airvisual_poll")]
        assert dict(poll[0]._fields)["n_new"] == 1

    def test_the_json_log_keeps_current_and_instant_only_with_no_url(self):
        harness = Harness([good()])
        harness.run(1)
        data, meta = harness.json_logs[0]
        assert sorted(data) == ["current", "historical"]
        assert sorted(data["historical"]) == ["instant"]
        assert len(data["historical"]["instant"]) == 60
        assert SECRET not in json.dumps([data, meta])

    def test_the_json_log_file_holds_no_url(self, tmp_path):
        harness = Harness([good()])
        json_logger = JSONDataLogger("airvisual_outdoor", log_dir=str(tmp_path))
        harness.logger.io = Io(**{**harness.logger.io.__dict__, "json_log": json_logger.log_data})
        harness.run(1)
        files = list((tmp_path / "airvisual_outdoor").glob("*.json"))
        assert len(files) == 1
        assert SECRET not in files[0].read_text(encoding="utf-8")


class TestRateState:
    def test_the_log_holds_slot_times_whatever_the_fetch_took(self):
        harness = Harness([good()], fetch_s=1.7, overshoot_s=0.8)
        harness.run(4)
        calls = harness.logger.state["calls"]
        assert calls[0] == REPLY_TIME_S
        # Later calls sit on the 125 s sweep grid at second 20, not at the fetch times
        assert all((later - 20) % 125 == 0 for later in calls[1:])
        assert [b - a for a, b in zip(calls[1:], calls[2:])] == [125, 125]
        assert harness.fetch_starts[2] == pytest.approx(calls[2] + 0.8)
        poll = dict(harness.written[2][-1]._fields)
        assert poll["slot_error_s"] == pytest.approx(0.8)

    def test_the_state_is_saved_after_every_call(self):
        harness = Harness([good()])
        harness.run(3)
        assert [len(state["calls"]) for state in harness.saved][-1] == 3
        assert harness.saved[-1] == harness.logger.state

    def test_the_call_is_in_the_saved_state_before_the_call_goes_out(self):
        harness = Harness([good()])
        seen = []
        original = harness.fetch

        async def fetch():
            seen.append(len(harness.saved[-1]["calls"]) if harness.saved else 0)
            return await original()

        harness.logger.io = Io(**{**harness.logger.io.__dict__, "fetch": fetch})
        harness.run(2)
        assert seen == [1, 2]

    def test_a_state_that_cannot_be_saved_stops_the_logger_before_the_call(self):
        harness = Harness([good()])

        def failing_save(state):
            raise OSError("disk full")

        harness.logger.io = Io(**{**harness.logger.io.__dict__, "save_state": failing_save})
        with pytest.raises(OSError):
            harness.run(2)
        assert harness.fetch_starts == []

    def test_a_server_error_with_remaining_0_waits_ten_minutes(self):
        zero = failed("http_503", 503, {**HEADERS, "x-ratelimit-remaining": "0"})
        harness = Harness([zero, good()])
        harness.run(2)
        assert harness.fetch_starts[1] - harness.fetch_starts[0] >= 600

    def test_a_retry_after_of_infinity_does_not_stop_the_logger_for_ever(self):
        limited = failed("http_429", 429, {**HEADERS, "retry-after": "inf"})
        harness = Harness([limited, good()])
        harness.run(2)
        assert len(harness.fetch_starts) == 2

    def test_a_429_with_retry_after_holds_the_next_call_back(self):
        limited = failed("http_429", 429, {**HEADERS, "retry-after": "1800"})
        harness = Harness([limited, good()])
        harness.run(2)
        assert harness.fetch_starts[1] - harness.fetch_starts[0] >= 1800
        assert harness.fetch_starts[1] - harness.fetch_starts[0] < 1800 + 125 + 5
        fields = dict(harness.written[0][-1]._fields)
        assert (fields["http_status"], fields["retry_after_s"]) == (429, 1800.0)
        assert not [p for p in harness.written[0] if "airvisual_outdoor" in p.to_line_protocol()]

    def test_a_server_error_gets_no_retry_and_the_next_regular_slot_is_used(self):
        harness = Harness([failed("http_503", 503), good()])
        harness.run(2)
        first_slot = (harness.fetch_starts[0] + 120 - 20) // 125 * 125 + 125 + 20
        assert harness.fetch_starts[1] == first_slot
        assert dict(harness.written[0][-1]._fields)["http_status"] == 503

    def test_three_errors_in_a_row_wait_ten_minutes(self):
        harness = Harness([failed("timeout")] * 3 + [good()])
        harness.run(4)
        assert harness.fetch_starts[3] - harness.fetch_starts[2] >= 600

    def test_a_reply_that_cannot_be_parsed_counts_as_an_error(self):
        broken = body()
        del broken["historical"]["instant"][3]["pm25"]
        harness = Harness([FetchResult(200, HEADERS, broken, None, 10.0)])
        harness.run(1)
        assert harness.logger.state["error_streak"] == 1
        # Only the poll point is stored: the whole call is rejected
        assert [line.split(",")[0] for line in harness.lines()] == ["airvisual_poll"]

    def test_a_low_count_does_not_hold_the_next_call_back(self):
        harness = Harness([good(remaining="1"), good()])
        harness.run(2)
        assert harness.fetch_starts[1] - harness.fetch_starts[0] < 300

    def test_at_0_the_next_call_waits_for_the_window_end_and_says_so(self, caplog):
        harness = Harness([good(remaining="29"), good(remaining="0"), good()])
        harness.run(3)
        wait_end_s = sched.budget_wait_end(harness.fetch_starts[1] + harness.fetch_s)
        assert wait_end_s <= harness.fetch_starts[2] < wait_end_s + 125 + 5
        assert "No IQAir call left in this window" in caplog.text

    def test_once_refuses_a_call_the_rate_rules_hold_back(self):
        state = {**sched.initial_state(), "not_before": REPLY_TIME_S + 900}
        harness = Harness([good()], state=state)
        assert harness.run(1, refuse_wait=True) == 1
        assert harness.fetch_starts == []

    def test_a_restart_waits_for_the_120_s_gap_after_the_last_call(self):
        state = {**sched.initial_state(), "calls": [REPLY_TIME_S - 30]}
        harness = Harness([good()], state=state)
        harness.run(1)
        assert harness.fetch_starts[0] == REPLY_TIME_S + 90


class TestTimestampPhase:
    """device_1's newest reading is at :49, so with the 20 s offset the poll is at :09."""

    def test_the_next_poll_is_20_s_after_the_newest_reading_timestamp(self, caplog):
        caplog.set_level(logging.INFO)
        harness = Harness([good(), good()], phase_mode="timestamp")
        harness.run(2)
        assert harness.fetch_starts[1] % 60 == 9
        assert "The poll second follows the reading timestamps: now :09" in caplog.text

    def test_a_moved_timestamp_moves_the_poll(self):
        harness = Harness([good(), later(5), good()], phase_mode="timestamp")
        harness.run(3)
        assert [start % 60 for start in harness.fetch_starts[1:]] == [9, 14]

    def test_the_poll_follows_the_newest_reading_not_the_older_ones(self):
        harness = Harness([good(), later(5, newest_only=True), good()], phase_mode="timestamp")
        harness.run(3)
        assert harness.fetch_starts[2] % 60 == 14

    def test_a_reply_without_readings_keeps_the_poll_second(self):
        harness = Harness([good(), failed("timeout"), good()], phase_mode="timestamp")
        harness.run(3)
        assert [start % 60 for start in harness.fetch_starts[1:]] == [9, 9]

    def test_the_fixed_mode_keeps_the_configured_poll_second(self):
        harness = Harness([good(), good()], phase_mode="fixed")
        harness.run(2)
        assert harness.fetch_starts[1] % 60 == 20


class TestLostCall:
    """A stop (SIGTERM at a deploy) may end the logger before its background writes
    land. The next reply carries 60 min of readings, so no handler is needed."""

    @staticmethod
    def minutes(line_batch):
        return {
            line.rsplit(" ", 1)[1] for line in line_batch if line.startswith("airvisual_outdoor,")
        }

    def test_the_next_reply_rewrites_the_minutes_of_a_call_that_was_never_stored(self):
        harness = Harness("live")
        harness.run(2)
        lost, next_call = self.minutes(harness.lines(0)), self.minutes(harness.lines(1))
        assert len(lost) == 60
        # Only the minutes older than the 60 min window of the next reply are gone
        gap_minutes = len(next_call - lost)
        assert 0 < gap_minutes <= 5
        assert len(lost - next_call) == gap_minutes


class TestBlockingWriter:
    def test_a_blocked_influxdb_write_does_not_delay_the_next_poll_slot(self):
        release = threading.Event()
        second_fetch_began = threading.Event()
        released_by_second_poll = []

        def blocking_write(points):
            # A hang guard only: the second poll must release the writer
            released_by_second_poll.append(release.wait(timeout=20))

        harness = Harness([good(1), good(2)])
        harness.settle_writes = False
        original = harness.fetch

        async def fetch():
            result = await original()
            if len(harness.fetch_starts) == 2:
                second_fetch_began.set()
                release.set()
            return result

        harness.logger.io = Io(
            **{**harness.logger.io.__dict__, "fetch": fetch, "write_points": blocking_write}
        )
        harness.run(2)
        assert second_fetch_began.is_set()
        assert released_by_second_poll[0] is True
        slot = harness.logger.state["calls"][1]
        assert harness.fetch_starts[1] == slot

    def test_a_failed_write_is_logged_and_polling_goes_on(self, caplog):
        harness = Harness([good(1), good(2)])

        def failing_write(points):
            raise OSError("influx down")

        harness.logger.io = Io(**{**harness.logger.io.__dict__, "write_points": failing_write})
        with caplog.at_level(logging.ERROR):
            harness.run(2)
        assert len(harness.fetch_starts) == 2
        assert "Cannot write to InfluxDB" in caplog.text
        assert harness.logger.newest_stored_s is None


class TestStaleAlert:
    def test_no_stored_reading_for_10_minutes_in_the_day_mails_once(self):
        harness = Harness([failed("timeout")])
        harness.run(5)
        assert len(harness.mails) == 1
        assert harness.mails[0][1].startswith("[RedHouse WARNING] AirVisual Outdoor")
        assert harness.mails[0][0] - REPLY_TIME_S > 600

    def test_the_mail_repeats_after_6_hours_not_before(self):
        harness = Harness([failed("timeout")])
        harness.run(60)
        times = [when for when, _, _ in harness.mails]
        assert len(times) == 2
        assert times[1] - times[0] >= SIX_HOURS_S

    def test_a_failed_mail_is_tried_again_but_not_more_often_than_every_10_minutes(self):
        harness = Harness([failed("timeout")])
        harness.mail_result = False
        harness.run(12)
        times = [when for when, _, _ in harness.mails]
        assert len(times) >= 2
        assert min(b - a for a, b in zip(times, times[1:])) >= 600
        assert "stale" not in harness.logger.state["alerts_sent"]

    def test_a_mail_that_raises_is_logged_by_type_and_the_loop_goes_on(self, caplog):
        harness = Harness([failed("timeout")])

        def broken_mail(subject, body_text):
            raise RuntimeError("mail server down")

        harness.logger.io = Io(**{**harness.logger.io.__dict__, "mail": broken_mail})
        with caplog.at_level(logging.ERROR):
            harness.run(8)
        assert len(harness.fetch_starts) == 8
        assert "Cannot send the stale mail: RuntimeError" in caplog.text

    def test_a_stale_check_that_raises_does_not_stop_the_loop(self, caplog):
        harness = Harness([failed("timeout")])
        harness.logger.stale_limit_s = None
        with caplog.at_level(logging.ERROR):
            harness.run(3)
        assert len(harness.fetch_starts) == 3
        assert "The stale check failed: TypeError" in caplog.text

    def test_a_slow_mail_does_not_delay_a_due_poll(self):
        release = threading.Event()
        released_by_poll = []
        harness = Harness([failed("timeout")])
        harness.settle_writes = False
        original = harness.fetch

        def slow_mail(subject, body_text):
            released_by_poll.append(release.wait(timeout=20))
            return True

        async def fetch():
            result = await original()
            if harness.mails_started:
                release.set()
            return result

        harness.mails_started = False
        harness.logger.io = Io(**{**harness.logger.io.__dict__, "fetch": fetch, "mail": slow_mail})
        real_alert = harness.logger._alert_if_stale

        def alert(now_s):
            before = harness.logger._mail_task
            real_alert(now_s)
            harness.mails_started |= harness.logger._mail_task is not before

        harness.logger._alert_if_stale = alert
        harness.run(8)
        # The first poll after the mail started saw the writer still blocked, and freed it
        assert released_by_poll == [True]

    def test_the_first_day_poll_after_the_night_sends_no_mail(self):
        """The newest stored reading is from the night slot, up to 50 min old."""
        morning = HELSINKI.localize(datetime.datetime(2026, 11, 28, 6, 0)).timestamp()
        harness = Harness("live", start_s=morning)
        harness.run(6)
        assert any(sched.is_day(t, harness.settings) for t in harness.fetch_starts)
        assert any(not sched.is_day(t, harness.settings) for t in harness.fetch_starts)
        assert harness.mails == []

    def test_fresh_readings_send_no_mail(self):
        harness = Harness("live")
        harness.run(120)
        assert harness.mails == []

    def test_at_night_the_limit_is_the_night_interval_plus_10_minutes(self):
        harness = Harness([failed("timeout")], start_s=NIGHT_START_S)
        harness.run(2)
        assert harness.mails == []
        longer = Harness([failed("timeout")], start_s=NIGHT_START_S)
        longer.run(4)
        assert len(longer.mails) >= 1
        assert longer.mails[0][0] - NIGHT_START_S > 3600


def session_that(behavior):
    """A stand-in for trusted_session: `behavior(url)` returns a response or raises."""

    class Reply:
        def __init__(self, status, headers, raw):
            self.status, self.headers, self._raw = status, CIMultiDict(headers), raw

        async def read(self):
            return self._raw

    class Get:
        def __init__(self, url):
            self.url = url

        async def __aenter__(self):
            return behavior(self.url)

        async def __aexit__(self, *exc):
            return False

    class Session:
        def get(self, url, timeout=None):
            return Get(url)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    return Session, Reply


def error_cases():
    leaky = f"Cannot connect to host {URL} ssl:default"
    _, Reply = session_that(lambda url: None)
    full = json.dumps(body()).encode()
    return {
        "connect error": lambda url: (_ for _ in ()).throw(aiohttp.ClientConnectionError(leaky)),
        "timeout": lambda url: (_ for _ in ()).throw(asyncio.TimeoutError()),
        "http 500": lambda url: Reply(500, {"Date": HEADERS["date"]}, f"oops {URL}".encode()),
        "http 429": lambda url: Reply(429, {"Retry-After": "60"}, f"slow {URL}".encode()),
        "http 403": lambda url: Reply(403, {}, f"no {URL}".encode()),
        "bad json": lambda url: Reply(200, {}, f"{{not json {URL}".encode()),
        "no pm25": lambda url: Reply(
            200,
            {},
            json.dumps({"historical": {"instant": [{"ts": "2026-11-28T09:22:49.000Z"}]}}).encode(),
        ),
        "good": lambda url: Reply(200, {"Date": HEADERS["date"]}, full),
    }


class TestRealFetchNeverLogsTheUrl:
    @pytest.mark.parametrize("case", list(error_cases()))
    def test_no_log_line_file_or_point_holds_the_url(self, case, caplog, tmp_path):
        behavior = error_cases()[case]
        Session, _ = session_that(behavior)
        fetch = outdoor.make_http_fetch(URL, 20)
        harness = Harness([good()])
        json_logger = JSONDataLogger("airvisual_outdoor", log_dir=str(tmp_path))
        harness.logger.io = Io(
            **{**harness.logger.io.__dict__, "fetch": fetch, "json_log": json_logger.log_data}
        )
        with caplog.at_level(logging.DEBUG):
            with patch.object(http, "trusted_session", Session):
                harness.run(1)
        text = caplog.text + json.dumps(harness.json_logs, default=str)
        text += "".join(point.to_line_protocol() for batch in harness.written for point in batch)
        text += json.dumps(harness.logger.state)
        for path in tmp_path.rglob("*.json"):
            text += path.read_text(encoding="utf-8")
        assert SECRET not in text
        assert URL not in text


class TestHttpFetch:
    def fetch_with(self, behavior):
        Session, _ = session_that(behavior)
        with patch.object(http, "trusted_session", Session):
            return asyncio.run(outdoor.make_http_fetch(URL, 20)())

    def test_the_status_the_headers_and_the_body_come_back(self):
        result = self.fetch_with(error_cases()["good"])
        assert (result.http_status, result.error) == (200, None)
        assert len(result.body["historical"]["instant"]) == 60
        assert result.headers == {"date": HEADERS["date"]}

    @pytest.mark.parametrize(
        "case, status, error",
        [
            ("connect error", 0, "ClientConnectionError"),
            ("timeout", 0, "timeout"),
            ("http 500", 500, "http_500"),
            ("http 429", 429, "http_429"),
            ("bad json", 200, "bad_json"),
        ],
    )
    def test_a_failure_is_named_by_kind_and_never_retried(self, case, status, error):
        calls = []
        behavior = error_cases()[case]

        def counting(url):
            calls.append(url)
            return behavior(url)

        result = self.fetch_with(counting)
        assert (result.http_status, result.error, result.body) == (status, error, None)
        assert len(calls) == 1


class TestStartup:
    def test_a_missing_state_file_is_a_first_start(self, tmp_path):
        assert outdoor.load_state(tmp_path / "outdoor_state.json") == sched.initial_state()

    def test_a_present_file_missing_a_key_aborts_the_start(self, tmp_path):
        path = tmp_path / "outdoor_state.json"
        state = sched.initial_state()
        del state["not_before"]
        path.write_text(json.dumps(state), encoding="utf-8")
        with pytest.raises(ValueError, match="not_before"):
            outdoor.load_state(path)

    def test_a_file_that_is_not_json_aborts_the_start(self, tmp_path):
        path = tmp_path / "outdoor_state.json"
        path.write_text("{", encoding="utf-8")
        with pytest.raises(ValueError):
            outdoor.load_state(path)

    def test_a_saved_state_loads_back(self, tmp_path):
        path = tmp_path / "outdoor_state.json"
        state = {**sched.initial_state(), "calls": [1.0, 2.0], "error_streak": 1}
        path.write_text(json.dumps(state), encoding="utf-8")
        assert outdoor.load_state(path) == state


def config_for(shared_dir):
    return SimpleNamespace(
        air_quality_section={**SECTION, "shared_dir": shared_dir},
        smoke_hold_section={**SMOKE_HOLD_OFF, "state_file": str(Path(shared_dir) / "hold.json")},
        influxdb_bucket_air_quality="air_quality_test",
        influxdb_bucket_load_control="load_control_test",
        influxdb_bucket_shelly_em3_raw="shelly_em3_raw_test",
        influxdb_org="org",
        airvisual_outdoor_device_api=URL,
    )


class TestMain:
    def test_a_relative_shared_dir_is_refused_and_nothing_is_created(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        with patch.object(outdoor, "get_config", return_value=config_for("relative/dir")):
            with patch.object(outdoor, "make_http_fetch", side_effect=AssertionError("called")):
                assert outdoor.main(["--once"]) == 1
        assert list(tmp_path.iterdir()) == []

    def test_a_second_instance_exits_on_the_lock_and_makes_no_call(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        shared = tmp_path / "shared"
        with control_lock(timeout_s=0, path=shared / outdoor.LOCK_NAME):
            with patch.object(outdoor, "get_config", return_value=config_for(str(shared))):
                with patch.object(outdoor, "make_http_fetch", side_effect=AssertionError("called")):
                    assert outdoor.main(["--once", "--dry-run"]) == 1
        assert not (shared / outdoor.STATE_NAME).exists()

    def test_the_lock_is_free_again_after_the_logger_ends(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        shared = tmp_path / "shared"
        fetch = MagicMock(side_effect=lambda: asyncio.sleep(0, good()))
        with patch.object(outdoor, "get_config", return_value=config_for(str(shared))):
            with patch.object(outdoor, "make_http_fetch", return_value=fetch):
                assert outdoor.main(["--once", "--dry-run"]) == 0
        with control_lock(timeout_s=0, path=shared / outdoor.LOCK_NAME):
            pass

    def test_a_state_file_with_a_key_missing_aborts_the_start_before_any_call(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.chdir(tmp_path)
        shared = tmp_path / "shared"
        shared.mkdir()
        (shared / outdoor.STATE_NAME).write_text('{"calls": []}', encoding="utf-8")
        with patch.object(outdoor, "get_config", return_value=config_for(str(shared))):
            with patch.object(outdoor, "make_http_fetch", side_effect=AssertionError("called")):
                assert outdoor.main(["--once", "--dry-run"]) == 1

    def test_once_dry_run_calls_the_api_saves_the_rate_state_and_writes_no_point(
        self, tmp_path, monkeypatch, caplog
    ):
        monkeypatch.chdir(tmp_path)
        shared = tmp_path / "shared"
        fetch = MagicMock(side_effect=lambda: asyncio.sleep(0, good()))
        influx = MagicMock(side_effect=AssertionError("InfluxDB was used in a dry run"))
        with patch.object(outdoor, "get_config", return_value=config_for(str(shared))):
            with patch.object(outdoor, "make_http_fetch", return_value=fetch) as make:
                with patch.object(outdoor, "InfluxClient", influx):
                    with caplog.at_level(logging.DEBUG):
                        assert outdoor.main(["--once", "--dry-run"]) == 0
        assert make.call_args.args == (URL, 20)
        state = json.loads((shared / outdoor.STATE_NAME).read_text(encoding="utf-8"))
        assert len(state["calls"]) == 1
        assert "DRY RUN: would write 61 points to air_quality_test" in caplog.text
        assert SECRET not in caplog.text


class TestInfluxWriter:
    def test_the_points_go_to_the_air_quality_bucket(self):
        config = config_for("/x")
        influx = MagicMock()
        with patch.object(outdoor, "InfluxClient", return_value=influx):
            outdoor.make_influx_writer(config, False)(["point"])
        influx.write_with_retry.assert_called_once_with(
            bucket="air_quality_test", org="org", record=["point"]
        )
        influx.client.close.assert_called_once_with()

    def test_the_client_is_closed_when_the_write_fails(self):
        influx = MagicMock()
        influx.write_with_retry.side_effect = OSError("down")
        with patch.object(outdoor, "InfluxClient", return_value=influx):
            with pytest.raises(OSError):
                outdoor.make_influx_writer(config_for("/x"), False)(["point"])
        influx.client.close.assert_called_once_with()

    def test_staging_cannot_write_to_the_production_bucket(self, monkeypatch):
        monkeypatch.setenv("STAGING_MODE", "true")
        config = config_for("/x")
        config.influxdb_bucket_air_quality = "air_quality"
        with patch.object(outdoor, "InfluxClient", side_effect=AssertionError("connected")):
            with pytest.raises(Exception, match="staging|production"):
                outdoor.make_influx_writer(config, False)(["point"])


class TestWallClockAndWaits:
    def test_no_sleep_is_longer_than_60_s(self):
        harness = Harness([good()])
        harness.run(3)
        assert harness.sleeps and max(harness.sleeps) <= outdoor.MAX_SLEEP_S

    def test_a_clock_that_jumps_forward_in_a_wait_is_picked_up_at_the_next_wake(self):
        """The Pi has no RTC: NTP sets the clock during the wait."""
        state = {**sched.initial_state(), "not_before": REPLY_TIME_S + 3000}
        harness = Harness([good()], state=state)
        harness.jumps = {1: 5000.0}
        harness.run(1)
        assert harness.fetch_starts == [REPLY_TIME_S + 60 + 5000]
        assert len(harness.sleeps) == 1

    def test_a_clock_that_jumps_back_a_little_delays_the_call_until_the_clock_reaches_it(self):
        state = {**sched.initial_state(), "calls": [REPLY_TIME_S - 30]}
        harness = Harness([good()], state=state)
        harness.jumps = {1: -50.0}
        harness.run(1)
        assert harness.fetch_starts[0] >= REPLY_TIME_S + 90

    def test_a_clock_that_jumps_back_over_an_hour_drops_the_entries_in_its_future(self, caplog):
        state = {**sched.initial_state(), "calls": [REPLY_TIME_S - 30]}
        harness = Harness([good()], state=state)
        harness.jumps = {1: -5000.0}
        with caplog.at_level(logging.WARNING):
            harness.run(1)
        # Without the drop the call waits for the clock to get back to REPLY_TIME_S + 90
        assert harness.fetch_starts == [REPLY_TIME_S + 60 - 5000]
        assert caplog.text.count("Dropped 1 rate state entries") == 1

    def test_a_late_call_is_logged_at_its_real_time_so_the_next_gap_is_120_s(self):
        """A forward clock step in a wait makes the slot late by thousands of seconds."""
        state = {**sched.initial_state(), "not_before": REPLY_TIME_S + 3000}
        harness = Harness([good()], state=state)
        harness.jumps = {1: 5003.0}
        harness.run(2)
        first, second = harness.fetch_starts
        assert harness.logger.state["calls"][0] == first
        assert second - first >= 120

    def test_a_call_within_the_jitter_of_its_slot_is_logged_at_the_slot(self):
        harness = Harness([good()], overshoot_s=0.2)
        harness.run(3)
        calls = harness.logger.state["calls"]
        assert (calls[2] - 20) % 125 == 0
        assert 0 < harness.fetch_starts[2] - calls[2] <= outdoor.LATE_SLOT_S

    def test_a_call_more_than_a_second_after_its_slot_is_logged_at_its_real_time(self):
        harness = Harness([good()], overshoot_s=3.0)
        harness.run(3)
        assert harness.logger.state["calls"][1:] == harness.fetch_starts[1:]

    def test_a_slot_passed_while_waking_is_still_taken(self):
        harness = Harness([good()], overshoot_s=3.0)
        harness.run(3)
        # A skipped slot would make this 250 s
        assert 125 <= harness.fetch_starts[2] - harness.fetch_starts[1] < 200

    def test_entries_more_than_an_hour_ahead_are_dropped_at_start_with_a_warning(self, caplog):
        future = REPLY_TIME_S + 7200
        state = {
            **sched.initial_state(),
            "calls": [future, REPLY_TIME_S - 500],
            "not_before": REPLY_TIME_S + 200000,
        }
        harness = Harness([good()], state=state)
        with caplog.at_level(logging.WARNING):
            harness.run(1)
        assert harness.fetch_starts == [REPLY_TIME_S]
        assert harness.logger.state["calls"] == [REPLY_TIME_S - 500, REPLY_TIME_S]
        assert harness.logger.state["not_before"] == 0.0
        assert caplog.text.count("Dropped 2 rate state entries") == 1

    def test_a_two_hour_wait_is_a_real_back_off_and_is_kept(self):
        state = {**sched.initial_state(), "not_before": REPLY_TIME_S + 7200}
        harness = Harness([good()], state=state)
        harness.run(1)
        assert harness.fetch_starts == [REPLY_TIME_S + 7200]

    def test_normal_entries_are_kept_at_start(self):
        state = {
            **sched.initial_state(),
            "calls": [REPLY_TIME_S - 30],
            "not_before": REPLY_TIME_S + 600,
        }
        harness = Harness([good()], state=state)
        harness.run(1)
        assert harness.fetch_starts == [REPLY_TIME_S + 600]


class TestFutureDropWaitsForTheClock:
    def test_a_clock_far_behind_at_start_costs_no_log_entry_once_it_is_set(self, caplog):
        """fake-hwclock can start the Pi hours behind: every entry then looks like the future."""
        state = {
            **sched.initial_state(),
            "calls": [REPLY_TIME_S - 30],
            "not_before": REPLY_TIME_S + 400,
        }
        harness = Harness([good()], state=state, start_s=REPLY_TIME_S - 100000)
        harness.synced = lambda h: len(h.sleeps) >= 2
        harness.jumps = {2: 100000.0 - 120.0}
        with caplog.at_level(logging.WARNING):
            harness.run(1)
        assert REPLY_TIME_S - 30 in harness.logger.state["calls"]
        assert harness.fetch_starts == [REPLY_TIME_S + 400]
        assert "Dropped" not in caplog.text

    def test_a_clock_that_is_not_synchronized_drops_nothing_on_a_wake(self):
        state = {**sched.initial_state(), "calls": [REPLY_TIME_S + 100000]}
        harness = Harness([good()], state=state)
        harness.synced = lambda h: len(h.sleeps) >= 3
        harness.run(1)
        # Dropped only when the gate opened, not on the three waits before it
        assert harness.sleeps == [60.0, 60.0, 60.0]
        assert harness.logger.state["calls"] == [harness.fetch_starts[0]]


class TestStaleOnEveryWake:
    def test_a_long_retry_after_wait_still_mails_while_it_lasts(self):
        limited = failed("http_429", 429, {**HEADERS, "retry-after": "7200"})
        harness = Harness([limited, good()])
        harness.run(2)
        assert len(harness.mails) == 1
        # Sent during the wait, not after the next call at 2 h
        assert harness.mails[0][0] < harness.fetch_starts[1] - 3000

    def test_the_newest_stored_reading_is_read_at_start(self):
        """A wait before the first call lets the stale rule see the old reading."""
        state = {**sched.initial_state(), "not_before": REPLY_TIME_S + 600}
        harness = Harness([good()], state=state)
        harness.newest_stored = REPLY_TIME_S - 3000
        harness.run(1)
        assert len(harness.mails) == 1
        assert harness.mails[0][0] < harness.fetch_starts[0]

    def test_a_good_poll_after_downtime_sends_no_stale_mail(self):
        harness = Harness([good()])
        harness.newest_stored = REPLY_TIME_S - 3000
        harness.run(1)
        assert harness.mails == []

    def test_a_poll_whose_store_fails_still_lets_the_alert_fire_later(self):
        harness = Harness("live")

        def failing_write(points):
            raise OSError("influx down")

        harness.logger.io = Io(**{**harness.logger.io.__dict__, "write_points": failing_write})
        harness.run(10)
        assert len(harness.mails) >= 1

    def test_the_stale_reference_restarts_when_the_gate_opens_on_a_clock_that_was_wrong(self):
        state = {**sched.initial_state(), "not_before": REPLY_TIME_S + 400}
        harness = Harness([good()], state=state, start_s=REPLY_TIME_S - 100000)
        harness.synced = lambda h: len(h.sleeps) >= 2
        harness.jumps = {2: 100000.0 - 120.0}
        harness.run(1)
        assert harness.fetch_starts[0] == REPLY_TIME_S + 400
        assert harness.mails == []

    def test_an_alert_time_in_the_future_does_not_hold_back_the_mail(self):
        state = {
            **sched.initial_state(),
            "not_before": REPLY_TIME_S + 600,
            "alerts_sent": {"stale": REPLY_TIME_S + 7200},
        }
        harness = Harness([good()], state=state)
        harness.newest_stored = REPLY_TIME_S - 3000
        harness.run(1)
        assert len(harness.mails) == 1

    def test_a_recent_stored_reading_at_start_sends_no_mail(self):
        harness = Harness([failed("timeout")] * 2)
        harness.newest_stored = REPLY_TIME_S - 60
        harness.run(1)
        assert harness.mails == []

    def test_a_failed_query_is_logged_and_the_start_time_is_used(self, caplog):
        harness = Harness([failed("timeout")])
        harness.newest_stored = OSError("influx down")
        with caplog.at_level(logging.ERROR):
            harness.run(1)
        assert "Cannot read the newest stored reading: OSError" in caplog.text
        assert harness.logger.newest_stored_s is None
        assert harness.mails == []

    def test_the_newest_reader_asks_for_the_last_pm25_point_of_the_bucket(self):
        record = SimpleNamespace(
            get_time=lambda: datetime.datetime(2026, 11, 28, 9, 22, tzinfo=datetime.timezone.utc)
        )
        influx = MagicMock()
        influx.query_with_retry.return_value = [SimpleNamespace(records=[record])]
        with patch.object(http, "InfluxClient", return_value=influx):
            newest = outdoor.make_newest_reader(config_for("/x"))()
        assert (
            newest
            == datetime.datetime(2026, 11, 28, 9, 22, tzinfo=datetime.timezone.utc).timestamp()
        )
        query = influx.query_with_retry.call_args.args[0]
        assert 'from(bucket: "air_quality_test")' in query and '"airvisual_outdoor"' in query
        influx.client.close.assert_called_once_with()

    def test_no_stored_point_gives_none(self):
        influx = MagicMock()
        influx.query_with_retry.return_value = []
        with patch.object(http, "InfluxClient", return_value=influx):
            assert outdoor.make_newest_reader(config_for("/x"))() is None


class TestMonotonicGuard:
    """No call starts less than 119 s after the last one of the process by the
    monotonic clock, whatever the wall clock does."""

    # Written out, so a changed constant fails the test
    GAP = 119.0

    def gaps(self, harness):
        return [b - a for a, b in zip(harness.mono_starts, harness.mono_starts[1:])]

    def test_a_forward_clock_step_between_two_calls_keeps_the_gap(self):
        harness = Harness([good()], phase_mode="fixed")
        harness.jumps = {1: 5000.0}
        harness.run(3)
        assert min(self.gaps(harness)) >= self.GAP

    def test_a_backward_clock_step_between_two_calls_keeps_the_gap(self):
        """The step drops the logged call as a future entry, so only the guard holds."""
        harness = Harness([good()], phase_mode="fixed")
        harness.jumps = {1: -5000.0}
        harness.run(3)
        assert min(self.gaps(harness)) >= self.GAP

    def test_without_a_step_the_regular_slots_are_not_delayed(self):
        harness = Harness([good()], phase_mode="fixed", overshoot_s=0.2)
        harness.run(5)
        assert max(self.gaps(harness)[1:]) <= 120.5


class TestClockGate:
    def test_no_call_is_made_until_the_clock_is_synchronized(self):
        harness = Harness([good()])
        harness.synced = lambda h: h.now >= REPLY_TIME_S + 300
        harness.run(1)
        assert harness.fetch_starts[0] >= REPLY_TIME_S + 300
        assert harness.fetch_starts[0] < REPLY_TIME_S + 300 + 120
        assert harness.sync_checks >= 5
        assert max(harness.sleeps) <= outdoor.MAX_SLEEP_S

    def test_no_stale_mail_and_no_alert_stamp_while_the_gate_holds(self):
        # The clock is not trusted: its age of the newest reading means nothing
        harness = Harness([good()])
        harness.newest_stored = REPLY_TIME_S - 3000
        harness.synced = lambda h: h.mono >= 1000.0 + 300
        harness.run(1)
        assert harness.fetch_starts[0] >= REPLY_TIME_S + 300
        assert harness.mails == []
        assert all(state["alerts_sent"] == {} for state in harness.saved)

    def test_a_gate_closed_for_10_minutes_mails_once_on_the_monotonic_clock(self):
        harness = Harness("live")
        harness.synced = lambda h: h.mono >= 1000.0 + 3600
        harness.run(1)
        assert len(harness.mails) == 1
        assert harness.mails[0][1] == alerts.GATE_SUBJECT
        # The wall clock is not trusted, so the monotonic wait is what counts
        assert 600 <= harness.mails[0][0] - REPLY_TIME_S < 600 + outdoor.MAX_SLEEP_S + 1
        assert all(state["alerts_sent"] == {} for state in harness.saved)

    def test_a_gate_that_stays_closed_mails_again_after_6_hours_not_before(self):
        harness = Harness("live")
        harness.synced = lambda h: h.mono >= 1000.0 + 7 * 3600
        harness.run(1)
        times = [when for when, _, _ in harness.mails]
        assert len(times) == 2
        assert SIX_HOURS_S <= times[1] - times[0] < SIX_HOURS_S + outdoor.MAX_SLEEP_S + 1

    def test_a_gate_mail_that_fails_is_tried_again_every_10_minutes(self):
        harness = Harness("live")
        harness.mail_result = False
        harness.synced = lambda h: h.mono >= 1000.0 + 1800
        harness.run(1)
        times = [when for when, _, _ in harness.mails]
        assert len(times) >= 2
        assert all(b - a >= alerts.MAIL_RETRY_S for a, b in zip(times, times[1:]))

    def test_the_gate_logs_once_when_it_waits_and_once_when_it_opens(self, caplog):
        harness = Harness([good()])
        harness.synced = lambda h: h.now >= REPLY_TIME_S + 300
        with caplog.at_level(logging.INFO):
            harness.run(1)
        assert caplog.text.count("no call until it is") == 1
        assert caplog.text.count("The clock is synchronized") == 1

    def test_the_poll_is_computed_again_when_the_gate_opens_on_a_clock_that_was_set_back(self):
        state = {**sched.initial_state(), "calls": [REPLY_TIME_S - 30]}
        harness = Harness([good()], state=state)
        harness.synced = lambda h: len(h.sleeps) >= 3
        harness.jumps = {3: -4000.0}
        harness.run(1)
        # At once when the gate opens; without the new poll it waits one more step
        assert harness.fetch_starts[0] == REPLY_TIME_S + 3 * 60 - 4000

    def test_the_gate_is_checked_only_until_it_has_opened(self):
        harness = Harness([good()])
        harness.run(3)
        assert harness.sync_checks == 1

    def test_a_check_that_fails_counts_as_synced(self, caplog):
        harness = Harness([good()])
        harness.synced = OSError("no timedatectl")
        with caplog.at_level(logging.ERROR):
            harness.run(1)
        assert harness.fetch_starts == [REPLY_TIME_S]
        assert "Cannot check the clock: OSError" in caplog.text

    def test_once_refuses_while_the_clock_is_not_synchronized(self):
        harness = Harness([good()])
        harness.synced = False
        assert harness.run(1, refuse_wait=True) == 1
        assert harness.fetch_starts == []


class TestTimedatectlCheck:
    def run_with(self, **kwargs):
        with patch.object(http.subprocess, "run", **kwargs) as run:
            return http.timedatectl_synced(), run

    @pytest.mark.parametrize("answer, expected", [("yes\n", True), ("no\n", False), ("", False)])
    def test_the_answer_is_read_from_ntpsynchronized(self, answer, expected):
        synced, run = self.run_with(return_value=SimpleNamespace(stdout=answer))
        assert synced is expected
        assert run.call_args.args[0] == ["timedatectl", "show", "-p", "NTPSynchronized", "--value"]

    @pytest.mark.parametrize("error", [FileNotFoundError("timedatectl"), OSError("x")])
    def test_a_box_without_timedatectl_counts_as_synced_with_one_log_line(self, error, caplog):
        http._timedatectl_warned = False
        with caplog.at_level(logging.WARNING):
            first, _ = self.run_with(side_effect=error)
            second, _ = self.run_with(side_effect=error)
        assert first is True and second is True
        assert caplog.text.count("Cannot run timedatectl") == 1

    def test_a_failing_command_counts_as_synced(self):
        import subprocess

        http._timedatectl_warned = True
        synced, _ = self.run_with(side_effect=subprocess.CalledProcessError(1, "timedatectl"))
        assert synced is True


class TestSaveOrder:
    def test_a_newer_state_is_never_overwritten_by_an_older_snapshot(self):
        harness = Harness([good()])
        entered = threading.Event()
        release = threading.Event()
        written = []

        def blocking_save(state):
            if not written:
                entered.set()
                release.wait(timeout=20)
            written.append(state["error_streak"])

        harness.logger.io = Io(**{**harness.logger.io.__dict__, "save_state": blocking_save})

        async def scenario():
            logger_ = harness.logger
            logger_.state = {**logger_.state, "error_streak": 1}
            first = asyncio.ensure_future(logger_._save_state())
            await asyncio.to_thread(entered.wait, 20)
            logger_.state = {**logger_.state, "error_streak": 2}
            second = asyncio.ensure_future(logger_._save_state())
            for _ in range(5):
                await asyncio.sleep(0)
            release.set()
            await asyncio.gather(first, second)

        asyncio.run(scenario())
        assert written == [1, 2]
