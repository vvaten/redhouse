"""Tests for the smoke hold in the AirVisual Outdoor logger (dry_run). A fake
clock drives the loop; nothing reaches the network, InfluxDB, or a relay."""

import asyncio
import copy
import dataclasses
import datetime
import json
import logging
import re
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

from src.control import program_influx
from src.control import smoke_detector as detector
from src.control import smoke_hold as hold
from src.data_collection import airvisual_outdoor as outdoor
from src.data_collection import airvisual_schedule as sched
from src.data_collection import airvisual_smoke as smoke
from src.data_collection.airvisual_outdoor import FetchResult, OutdoorLogger
from tests.unit.test_airvisual_outdoor import (
    HEADERS,
    REPLY_TIME_S,
    Harness,
    body,
    config_for,
    failed,
)

UTC = datetime.timezone.utc
MINUTE = datetime.timedelta(minutes=1)
REPO = Path(__file__).parents[2]
START = datetime.datetime.fromtimestamp(REPLY_TIME_S, UTC).replace(second=0, microsecond=0)
PLUME_FROM_S = (START + 8 * MINUTE).timestamp()
PLUME_UNTIL_S = (START + 14 * MINUTE).timestamp()
QUIET = 5.0
PLUME = 60.0
SMOKE_SECTION = {
    "mode": "dry_run",
    "state_file": "data/smoke_hold.json",
    "min_hold_minutes": 15,
    "release_minutes": 10,
    "near_base_ug": 5.0,
}


def plume_at(minute_s):
    return PLUME if PLUME_FROM_S <= minute_s < PLUME_UNTIL_S else QUIET


def reply_at(now_s, pm25_at, humidity=50):
    """A good reply: 60 readings, the newest stamp the last :49 second before `now_s`."""
    newest = (now_s - 49) // 60 * 60 + 49
    instant = []
    for number in range(60):
        stamp = newest - 60 * number
        instant.append(
            {
                "ts": datetime.datetime.fromtimestamp(stamp, UTC).strftime(
                    "%Y-%m-%dT%H:%M:%S.000Z"
                ),
                "pm1": 3,
                "pr": 103900,
                "hm": humidity,
                "tp": 1.0,
                "pm25": {"aqius": 20, "aqicn": 20, "conc": pm25_at(stamp // 60 * 60)},
                "pm10": {"aqius": 9, "aqicn": 9, "conc": 9},
            }
        )
    reply = body(1)
    reply["historical"]["instant"] = instant
    return FetchResult(200, {**HEADERS, "x-ratelimit-remaining": "20"}, reply, None, 100.0)


def quiet_history(minutes=190, until=START):
    return [
        detector.Reading(ts=until - i * MINUTE, pm25=QUIET, humidity=50.0)
        for i in range(minutes, 0, -1)
    ]


def parse_point(point):
    head, field_text, _ = point.to_line_protocol().split(" ")
    tags = dict(item.split("=") for item in head.split(",")[1:])
    fields = {}
    for item in field_text.split(","):
        name, value = item.split("=")
        if value in ("true", "false"):
            fields[name] = 1.0 if value == "true" else 0.0
        elif value.startswith('"'):
            fields[name] = value.strip('"')
        else:
            fields[name] = float(value.rstrip("i"))
    return tags, fields


class SmokeHarness(Harness):
    """The logger with a smoke stage whose outside calls are fakes."""

    def __init__(
        self,
        results="live",
        pm25_at=plume_at,
        history=None,
        state=None,
        mode="dry_run",
        relay_on=None,
        **settings,
    ):
        super().__init__(results, **settings)
        self.pm25_at = pm25_at
        self.points = []
        self.hold_saves = []
        self.relay_reads = 0
        self.relay_on = relay_on
        self.history = quiet_history() if history is None else history
        self.history_error = None
        self.write_point = self.points.append
        smoke_io = smoke.SmokeIo(
            write_point=lambda point: self.write_point(point),
            save_hold=lambda saved: self.hold_saves.append(copy.deepcopy(saved)),
            mail=self.mail,
            load_history=self.read_history,
            read_relay_on=self.read_relay,
        )
        self.stage = smoke.SmokeStage(
            mode, hold.HoldSettings(), state or hold.HoldState(), smoke_io, self.settings
        )
        self.logger = OutdoorLogger(self.settings, sched.initial_state(), self.io(), self.stage)

    def read_history(self):
        if self.history_error is not None:
            raise self.history_error
        return self.history

    def read_relay(self):
        self.relay_reads += 1
        if isinstance(self.relay_on, Exception):
            raise self.relay_on
        return self.relay_on

    def live(self, number=1):
        return reply_at(self.now, self.pm25_at)

    async def sleep(self, seconds):
        # Real tasks end within milliseconds; the tests wait for them at each sleep
        await asyncio.gather(*self.stage.tasks, return_exceptions=True)
        await super().sleep(seconds)

    def decisions(self):
        return [parse_point(point) for point in self.points]

    def subjects(self):
        return [subject for _, subject, _ in self.mails]


class TestHoldInTheLogger:
    def test_a_plume_starts_a_would_hold_with_one_mail_and_a_decision_point(self):
        harness = SmokeHarness()
        harness.run(6)
        assert harness.logger.hold is True
        assert harness.stage.state.active is True
        assert harness.subjects() == [smoke.SUBJECT + "would stop the AC"]
        assert "Dry run: the AC was not touched." in harness.mails[0][2]
        started = [f for _, f in harness.decisions() if f["would_off"] == 1.0]
        assert len(started) == 1
        assert started[0]["trigger"] == 1.0
        assert started[0]["state"] == 1.0
        assert started[0]["excess"] > 20
        assert harness.hold_saves[-1]["active"] is True

    @pytest.mark.parametrize(
        ("pm25", "minutes", "starts"),
        [(40.0, 1, False), (50.0, 1, True), (40.0, 2, True)],
        ids=["small-one-minute-puff", "big-one-minute-puff", "small-two-minute-plume"],
    )
    def test_a_small_rise_needs_a_second_minute(self, pm25, minutes, starts):
        until_s = PLUME_FROM_S + 60 * minutes
        harness = SmokeHarness(
            pm25_at=lambda minute_s: pm25 if PLUME_FROM_S <= minute_s < until_s else QUIET
        )
        harness.run(6)
        assert harness.stage.state.active is starts
        started = [f for _, f in harness.decisions() if f["would_off"] == 1.0]
        assert len(started) == int(starts)
        if starts:
            assert started[0]["excess"] == pm25 - QUIET

    def test_a_plume_outside_the_day_window_starts_no_hold(self):
        # The polls come from 11:23 Helsinki time; here the day starts at 16:00. The smoke
        # persists, so the 50-minute night poll still sees it fresh
        harness = SmokeHarness(
            pm25_at=lambda minute_s: PLUME if minute_s >= PLUME_FROM_S else QUIET,
            day_start_local="16:00",
        )
        harness.run(3)
        assert harness.stage.state.active is False
        assert harness.logger.hold is False
        assert harness.mails == []
        fields = [f for _, f in harness.decisions()]
        assert any(f["trigger"] == 1.0 for f in fields)
        assert all(f["would_off"] == 0.0 for f in fields)

    def test_every_evaluation_writes_one_ac_smoke_point_that_switches_nothing(self):
        harness = SmokeHarness()
        harness.run(6)
        assert len(harness.points) == 6
        for tags, fields in harness.decisions():
            assert tags["load_id"] == "ac_smoke"
            assert tags["data_type"] == "actual"
            assert fields["command"] == "NONE"
            assert fields["switched_off"] == 0.0
            assert fields["mode"] == "dry_run"
            assert fields["success"] == 1.0

    def test_the_end_of_the_loop_waits_for_the_smoke_writes_and_mails(self):
        harness = SmokeHarness()

        async def pending_after_an_evaluation():
            harness.stage.evaluate([], REPLY_TIME_S)
            pending = harness.logger._background_tasks()
            await asyncio.gather(*pending)
            return pending, set(harness.stage.tasks)

        pending, _ = asyncio.run(pending_after_an_evaluation())
        assert len(pending) >= 1
        assert len(harness.points) == 1

    def test_the_smoke_io_has_no_way_to_switch_anything(self):
        names = {field.name for field in dataclasses.fields(smoke.SmokeIo)}
        assert names == {"write_point", "save_hold", "mail", "load_history", "read_relay_on"}

    def test_the_hold_ends_when_the_air_is_clean_with_a_cleared_mail(self):
        harness = SmokeHarness()
        harness.run(16)
        assert harness.stage.state.active is False
        assert harness.logger.hold is False
        assert harness.subjects() == [
            smoke.SUBJECT + "would stop the AC",
            smoke.SUBJECT + "smoke cleared",
        ]
        assert harness.hold_saves[-1]["active"] is False

    def test_the_poll_points_show_the_hold_cadence_from_the_hold_on(self):
        harness = SmokeHarness()
        harness.run(8)
        cadence = []
        for batch in harness.written:
            for point in batch:
                line = point.to_line_protocol()
                if line.startswith("airvisual_poll"):
                    cadence.append(parse_point(point)[1]["cadence"])
        assert cadence[0] != 2.0
        assert cadence[-1] == 2.0

    def test_a_restart_in_a_hold_keeps_the_hold(self):
        saved = hold.HoldState(True, START, QUIET)
        harness = SmokeHarness(state=saved)
        assert harness.logger.hold is True

    def test_a_failed_fetch_still_evaluates_and_a_stale_hold_mails_once(self):
        saved = hold.HoldState(True, START, QUIET)
        harness = SmokeHarness([failed("timeout")], state=saved, history=quiet_history())
        harness.run(8)
        assert len(harness.points) == 8
        # The logger's own stale mail is a separate one
        hold_mails = [s for s in harness.subjects() if s.startswith(smoke.SUBJECT)]
        assert hold_mails == [smoke.SUBJECT + "no fresh reading"]
        assert harness.stage.state.active is True
        stale_points = [f for _, f in harness.decisions() if f["stale"] == 1.0]
        assert stale_points

    def test_the_relay_state_is_logged_and_never_decides_in_a_dry_run(self):
        harness = SmokeHarness(relay_on=True)
        harness.run(8)
        relay = [f["relay_on"] for _, f in harness.decisions()]
        assert relay[0] == -1.0
        assert relay[-1] == 1.0
        # The relay is on in a dry run, so the hold is not a manual end
        assert harness.stage.state.active is True

    def test_a_relay_read_that_fails_is_logged_as_unknown(self, caplog):
        harness = SmokeHarness(relay_on=OSError("influx down"))
        with caplog.at_level(logging.ERROR):
            harness.run(3)
        assert "Cannot read the relay state" in caplog.text
        assert all(f["relay_on"] == -1.0 for _, f in harness.decisions())

    def test_a_thin_history_gives_no_hold(self):
        harness = SmokeHarness(history=[])
        harness.run(6)
        # 60 readings come with the first reply: under the 90 the baseline needs
        assert harness.stage.state.active is False
        assert harness.mails == []

    def test_a_history_that_cannot_be_read_is_logged_and_polling_goes_on(self, caplog):
        harness = SmokeHarness()
        harness.history_error = OSError("influx down")
        with caplog.at_level(logging.ERROR):
            harness.run(3)
        assert "Cannot seed the smoke buffer" in caplog.text
        assert len(harness.fetch_starts) == 3

    def test_off_means_no_stage_and_no_decision_point(self):
        harness = SmokeHarness(mode="off")
        harness.run(6)
        assert harness.points == []
        assert harness.mails == []
        assert harness.logger.hold is False


class TestErrorsStayInsideTheStage:
    def test_a_detector_error_is_logged_and_mailed_once_and_polling_goes_on(self, caplog):
        harness = SmokeHarness()
        with patch.object(detector, "evaluate", side_effect=RuntimeError("boom")):
            with caplog.at_level(logging.ERROR):
                harness.run(4)
        assert len(harness.fetch_starts) == 4
        assert caplog.text.count("The smoke hold failed: RuntimeError: boom") == 4
        assert harness.subjects() == [smoke.SUBJECT + "evaluation failed"]
        assert harness.points == []
        # The readings are still stored
        assert len(harness.written) == 4

    def test_a_hold_machine_error_is_logged_and_mailed_and_polling_goes_on(self, caplog):
        harness = SmokeHarness()
        with patch.object(hold, "step", side_effect=ValueError("bad state")):
            with caplog.at_level(logging.ERROR):
                harness.run(3)
        assert len(harness.fetch_starts) == 3
        assert "The smoke hold failed: ValueError: bad state" in caplog.text
        assert harness.subjects() == [smoke.SUBJECT + "evaluation failed"]
        assert harness.stage.state == hold.HoldState()

    def test_the_error_mail_repeats_after_6_hours_and_not_before(self):
        harness = SmokeHarness()
        stage = harness.stage

        async def evaluate_at(*times):
            with patch.object(detector, "evaluate", side_effect=RuntimeError("boom")):
                for now_s in times:
                    stage.evaluate([], now_s)
            await asyncio.gather(*stage.tasks)

        asyncio.run(evaluate_at(1000.0, 1000.0 + 6 * 3600 - 1, 1000.0 + 6 * 3600))
        assert harness.subjects() == [smoke.SUBJECT + "evaluation failed"] * 2

    def test_an_error_after_the_step_leaves_the_hold_state_as_it_was(self):
        harness = SmokeHarness()
        stage = harness.stage

        async def evaluate_a_plume():
            # The history ends in a plume minute that is fresh at `now`
            stage.buffer = quiet_history(until=START) + [
                detector.Reading(ts=START, pm25=PLUME, humidity=50.0)
            ]
            with patch.object(stage, "_send_mails", side_effect=RuntimeError("boom")):
                stage.evaluate([], REPLY_TIME_S)
            await asyncio.gather(*stage.tasks)

        asyncio.run(evaluate_a_plume())
        assert stage.state == hold.HoldState()
        assert harness.subjects() == [smoke.SUBJECT + "evaluation failed"]

    def test_a_mail_that_raises_does_not_stop_the_loop(self, caplog):
        harness = SmokeHarness()

        def broken_mail(subject, text):
            raise OSError("no network")

        harness.stage.io = dataclasses.replace(harness.stage.io, mail=broken_mail)
        with caplog.at_level(logging.ERROR):
            harness.run(6)
        assert "Cannot send the smoke mail" in caplog.text
        assert len(harness.fetch_starts) == 6

    def test_a_point_write_that_raises_is_logged_and_polling_goes_on(self, caplog):
        harness = SmokeHarness()

        def failing(point):
            raise OSError("influx down")

        harness.write_point = failing
        with caplog.at_level(logging.ERROR):
            harness.run(3)
        assert "Cannot write the smoke decision" in caplog.text
        assert len(harness.fetch_starts) == 3

    def test_a_state_save_that_raises_is_logged_and_the_hold_stays_in_memory(self, caplog):
        harness = SmokeHarness()

        def failing(saved):
            raise OSError("disk full")

        harness.stage.io = dataclasses.replace(harness.stage.io, save_hold=failing)
        with caplog.at_level(logging.ERROR):
            harness.run(6)
        assert "Cannot save the smoke hold state" in caplog.text
        assert harness.stage.state.active is True

    def test_a_blocked_decision_write_does_not_delay_the_next_poll_slot(self):
        release = threading.Event()
        released = []

        def blocking_write(point):
            # A hang guard only: the second poll must release the writer
            released.append(release.wait(timeout=20))

        harness = SmokeHarness()
        harness.settle_writes = False
        harness.write_point = blocking_write
        original = harness.fetch

        async def fetch():
            result = await original()
            if len(harness.fetch_starts) == 2:
                release.set()
            return result

        async def sleep(seconds):
            harness.sleeps.append(seconds)
            harness.now += seconds
            harness.mono += seconds
            await asyncio.sleep(0)

        harness.fetch = fetch
        harness.sleep = sleep
        harness.logger.io = dataclasses.replace(harness.logger.io, fetch=fetch, sleep=sleep)
        harness.run(2)
        assert released and released[0] is True
        assert harness.fetch_starts[1] == harness.logger.state["calls"][1]


class TestSection:
    def test_a_good_section_passes(self):
        assert smoke.validate_smoke_hold_section(SMOKE_SECTION) == SMOKE_SECTION

    @pytest.mark.parametrize("key", list(SMOKE_SECTION))
    def test_a_missing_key_is_an_error(self, key):
        section = {k: v for k, v in SMOKE_SECTION.items() if k != key}
        with pytest.raises(ValueError, match=f"smoke_hold.{key}"):
            smoke.validate_smoke_hold_section(section)

    @pytest.mark.parametrize("mode", ["act_off_only", "act", "on", ""])
    def test_a_mode_other_than_off_and_dry_run_is_refused(self, mode):
        with pytest.raises(ValueError, match="mode"):
            smoke.validate_smoke_hold_section({**SMOKE_SECTION, "mode": mode})

    def test_a_bad_hold_value_is_refused(self):
        with pytest.raises(ValueError, match="release_minutes"):
            smoke.validate_smoke_hold_section({**SMOKE_SECTION, "release_minutes": 0})

    def test_the_shipped_section_passes(self):
        data = yaml.safe_load((REPO / "config" / "config.yaml").read_text(encoding="utf-8"))
        smoke.validate_smoke_hold_section(data["smoke_hold"])

    def test_off_clears_a_saved_hold_so_it_cannot_come_back_later(self, tmp_path):
        path = tmp_path / "hold.json"
        path.write_text(json.dumps(hold.state_to_json(hold.HoldState(True, START, 4.0))))
        section = {**SMOKE_SECTION, "mode": "off", "state_file": str(path)}
        assert smoke.build_smoke_stage(MagicMock(), section, {}, False, None) is None
        assert smoke.load_hold_state(path) == hold.HoldState()

    def test_off_with_a_bad_hold_file_still_starts_and_resets_the_file(self, tmp_path):
        path = tmp_path / "hold.json"
        path.write_text("{", encoding="utf-8")
        section = {**SMOKE_SECTION, "mode": "off", "state_file": str(path)}
        assert smoke.build_smoke_stage(MagicMock(), section, {}, False, None) is None
        assert smoke.load_hold_state(path) == hold.HoldState()

    def test_an_unreadable_hold_file_is_a_value_error_with_the_path(self, tmp_path):
        # A directory in its place: open() raises an OSError
        (tmp_path / "hold.json").mkdir()
        with pytest.raises(ValueError, match="hold.json"):
            smoke.load_hold_state(tmp_path / "hold.json")

    def test_off_in_a_dry_run_start_leaves_the_saved_hold_alone(self, tmp_path):
        path = tmp_path / "hold.json"
        saved = hold.HoldState(True, START, 4.0)
        path.write_text(json.dumps(hold.state_to_json(saved)))
        section = {**SMOKE_SECTION, "mode": "off", "state_file": str(path)}
        smoke.build_smoke_stage(MagicMock(), section, {}, True, None)
        assert smoke.load_hold_state(path) == saved

    def test_off_builds_no_stage(self):
        assert (
            smoke.build_smoke_stage(MagicMock(), {**SMOKE_SECTION, "mode": "off"}, {}, True, None)
            is None
        )


class TestSavedHold:
    def test_no_file_is_an_idle_start(self, tmp_path):
        assert smoke.load_hold_state(tmp_path / "none.json") == hold.HoldState()

    def test_a_saved_hold_is_read_back(self, tmp_path):
        path = tmp_path / "hold.json"
        state = hold.HoldState(True, START, 5.0, False, True)
        path.write_text(json.dumps(hold.state_to_json(state)), encoding="utf-8")
        assert smoke.load_hold_state(path) == state

    def test_a_bad_file_stops_the_start_with_the_path(self, tmp_path):
        path = tmp_path / "hold.json"
        path.write_text(json.dumps({"active": True}), encoding="utf-8")
        with pytest.raises(ValueError, match="hold.json"):
            smoke.load_hold_state(path)

    def test_a_file_that_is_not_json_is_an_error(self, tmp_path):
        path = tmp_path / "hold.json"
        path.write_text("{", encoding="utf-8")
        with pytest.raises(ValueError, match="hold.json"):
            smoke.load_hold_state(path)

    def test_the_saver_writes_the_state_and_a_dry_run_writes_nothing(self, tmp_path):
        path = tmp_path / "data" / "hold.json"
        smoke.make_state_saver(path, dry_run=True)({"active": False})
        assert not path.exists()
        smoke.make_state_saver(path, dry_run=False)({"active": False})
        assert json.loads(path.read_text(encoding="utf-8")) == {"active": False}


class TestBuffer:
    def reading(self, offset, pm25):
        return detector.Reading(ts=START + offset * MINUTE, pm25=pm25)

    def test_one_reading_per_minute_and_the_later_one_wins(self):
        merged = smoke.merge_buffer(
            [self.reading(0, 1.0)], [self.reading(0, 2.0), self.reading(1, 3.0)]
        )
        assert [(r.ts, r.pm25) for r in merged] == [(START, 2.0), (START + MINUTE, 3.0)]

    def test_the_result_is_sorted(self):
        merged = smoke.merge_buffer(
            [self.reading(5, 1.0)], [self.reading(1, 1.0), self.reading(3, 1.0)]
        )
        assert [r.ts for r in merged] == sorted(r.ts for r in merged)

    def test_readings_older_than_the_window_are_dropped(self):
        old = self.reading(-1, 1.0)
        edge = self.reading(0, 1.0)
        newest = self.reading(smoke.BUFFER_MINUTES, 1.0)
        merged = smoke.merge_buffer([old, edge], [newest])
        assert [r.ts for r in merged] == [edge.ts, newest.ts]

    def test_an_empty_merge_is_empty(self):
        assert smoke.merge_buffer([], []) == []


class TestPoint:
    def point(self, **changes):
        now = START + 10 * MINUTE
        readings = [detector.Reading(ts=START + i * MINUTE, pm25=QUIET) for i in range(120)]
        decision = detector.evaluate(readings, readings[-1].ts, detector.SmokeSettings())
        step = hold.HoldStep(hold.HoldState(), hold.EVENT_NONE, "below_threshold")
        return smoke.decision_point(now, "dry_run", decision, step, changes.get("relay_on"))

    def test_the_point_is_a_load_control_point_of_ac_smoke(self):
        tags, fields = parse_point(self.point())
        assert tags == {
            "program_date": "2026-11-28",
            "load_id": "ac_smoke",
            "data_type": "actual",
        }
        assert fields["command"] == "NONE"
        assert fields["relay_on"] == -1.0

    def test_the_point_has_no_is_on_field_that_the_program_check_counts(self):
        _, fields = parse_point(self.point())
        assert "is_on" not in fields

    def test_the_program_date_is_the_local_day(self):
        now = datetime.datetime(2026, 11, 28, 22, 30, tzinfo=UTC)
        readings = [detector.Reading(ts=START, pm25=QUIET)]
        decision = detector.evaluate(readings, START, detector.SmokeSettings())
        step = hold.HoldStep(hold.HoldState(), hold.EVENT_NONE, "x")
        tags, _ = parse_point(smoke.decision_point(now, "dry_run", decision, step, True))
        assert tags["program_date"] == "2026-11-29"


class TestExistingQueriesIgnoreIt:
    def test_every_dashboard_query_on_the_load_control_measurement_filters_load_id(self):
        checked = 0
        for path in (REPO / "grafana").rglob("*.json"):
            text = path.read_text(encoding="utf-8")
            for query in _queries(json.loads(text)):
                if re.search(r'_measurement"?\]?\s*==\s*"load_control"', query):
                    checked += 1
                    assert "load_id" in query, query[:120]
        assert checked >= 4

    def test_the_program_replace_delete_never_matches_an_actual_point(self):
        predicate = program_influx.series_predicate("2026-11-28", "plan")
        assert 'data_type="plan"' in predicate
        assert "actual" not in program_influx.REPLACED_TYPES

    def test_the_program_check_counts_only_is_on_points(self):
        source = (REPO / "src" / "monitoring" / "program_check.py").read_text(encoding="utf-8")
        assert 'r._field == "is_on"' in source


def _queries(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("query", "rawQuery") and isinstance(value, str):
                yield value
            else:
                yield from _queries(value)
    elif isinstance(node, list):
        for value in node:
            yield from _queries(value)


class FakeRecord:
    def __init__(self, ts, values):
        self._ts = ts
        self.values = values

    def get_time(self):
        return self._ts

    def get_value(self):
        return self.values["_value"]


class TestInfluxReaders:
    def config(self):
        config = MagicMock()
        config.influxdb_bucket_air_quality = "air_quality"
        config.influxdb_bucket_shelly_em3_raw = "em3"
        config.influxdb_bucket_load_control = "load_control"
        return config

    def client_returning(self, records):
        client = MagicMock()
        client.query_with_retry.return_value = [MagicMock(records=records)]
        return client

    def test_the_history_reader_returns_sorted_readings_and_skips_a_null_pm25(self):
        records = [
            FakeRecord(START + MINUTE, {"pm25": 7.0, "humidity": 90.0}),
            FakeRecord(START, {"pm25": 6.0}),
            FakeRecord(START + 2 * MINUTE, {"pm25": None, "humidity": 80.0}),
        ]
        client = self.client_returning(records)
        with patch.object(smoke, "InfluxClient", return_value=client):
            readings = smoke.make_history_reader(self.config())()
        assert [(r.ts, r.pm25, r.humidity) for r in readings] == [
            (START, 6.0, None),
            (START + MINUTE, 7.0, 90.0),
        ]
        query = client.query_with_retry.call_args[0][0]
        assert "air_quality" in query and "pivot" in query
        client.client.close.assert_called_once()

    def test_the_relay_reader_maps_the_value_and_no_record_to_none(self):
        for value, expected in ((1.0, True), (0.0, False)):
            client = self.client_returning([FakeRecord(START, {"_value": value})])
            with patch.object(smoke, "InfluxClient", return_value=client):
                assert smoke.make_relay_reader(self.config())() is expected
        client = self.client_returning([])
        with patch.object(smoke, "InfluxClient", return_value=client):
            assert smoke.make_relay_reader(self.config())() is None

    def test_a_dry_run_point_write_opens_no_connection(self):
        with patch.object(smoke, "InfluxClient", side_effect=AssertionError("no client")):
            smoke.make_point_writer(self.config(), dry_run=True)(MagicMock())

    def test_a_real_point_write_goes_to_the_load_control_bucket(self):
        client = MagicMock()
        point = MagicMock()
        with patch.object(smoke, "InfluxClient", return_value=client):
            with patch.object(smoke.ConfigValidator, "validate_write", return_value=None):
                smoke.make_point_writer(self.config(), dry_run=False)(point)
        kwargs = client.write_with_retry.call_args.kwargs
        assert kwargs["bucket"] == "load_control"
        assert kwargs["record"] is point
        client.client.close.assert_called_once()


class TestMain:
    """main() with the smoke hold on, in a temporary directory."""

    @pytest.fixture(autouse=True)
    def _monkeypatch(self, monkeypatch):
        self.monkeypatch = monkeypatch

    def config(self, tmp_path, **changes):
        shared = tmp_path / "shared"
        config = config_for(str(shared))
        config.smoke_hold_section = {
            **SMOKE_SECTION,
            "state_file": str(tmp_path / "hold.json"),
            **changes,
        }
        return config

    def run_main(self, config, *arguments):
        # The JSON log goes to a relative directory
        self.monkeypatch.chdir(Path(config.smoke_hold_section["state_file"]).parent)
        fetch = MagicMock(side_effect=lambda: asyncio.sleep(0, reply_at(REPLY_TIME_S, plume_at)))
        client = MagicMock()
        client.query_with_retry.return_value = []
        with patch.object(outdoor, "get_config", return_value=config):
            with patch.object(outdoor, "make_http_fetch", return_value=fetch):
                with patch.object(smoke, "InfluxClient", return_value=client):
                    return outdoor.main(["--once", *arguments]), client

    def test_a_dry_run_start_with_the_hold_on_reads_only_and_saves_no_hold(self, tmp_path, caplog):
        with caplog.at_level(logging.DEBUG):
            code, client = self.run_main(self.config(tmp_path), "--dry-run")
        assert code == 0
        assert "DRY RUN: would write a ac_smoke point to load_control_test" in caplog.text
        assert not (tmp_path / "hold.json").exists()
        client.write_with_retry.assert_not_called()

    def test_a_bad_smoke_section_stops_the_start_before_any_call(self, tmp_path, caplog):
        config = self.config(tmp_path, mode="act_off_only")
        with caplog.at_level(logging.ERROR):
            code, _ = self.run_main(config, "--dry-run")
        assert code == 1
        assert "Cannot start" in caplog.text and "act_off_only" in caplog.text

    def test_a_bad_saved_hold_stops_the_start_before_any_call(self, tmp_path, caplog):
        (tmp_path / "hold.json").write_text('{"active": true}', encoding="utf-8")
        with caplog.at_level(logging.ERROR):
            code, _ = self.run_main(self.config(tmp_path), "--dry-run")
        assert code == 1
        assert "hold.json" in caplog.text
