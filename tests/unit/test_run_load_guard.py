"""Tests for the load guard wrapper: meter read, minute log, dry run."""

import importlib.util
import json
import time
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests

REPO = Path(__file__).resolve().parents[2]


def _wrapper():
    path = REPO / "run_load_guard.py"
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


guard = _wrapper()
STATUS = {
    "emeters": [
        {"power": 1000.0, "total": 5000.0, "total_returned": 100.0},
        {"power": 2000.0, "total": 6000.0, "total_returned": 0.0},
        {"power": -500.0, "total": 7000.0, "total_returned": 900.0},
    ]
}


@pytest.fixture
def data(tmp_path, monkeypatch):
    monkeypatch.setattr(guard, "MINUTE_LOG", tmp_path / "guard_minutes.json")
    monkeypatch.setattr(guard, "CAP_STATE", tmp_path / "power_cap_state.json")
    monkeypatch.setattr(guard, "GARAGE_STATE", tmp_path / "garage_state.json")
    monkeypatch.setattr(guard, "DATA", tmp_path)
    monkeypatch.setattr(guard, "OVERRIDES", tmp_path / "load_overrides.json")
    return tmp_path


def _response(body):
    return Mock(raise_for_status=Mock(), json=Mock(return_value=body))


def test_the_meter_gives_phase_power_and_the_net_counter():
    with patch.object(guard.requests, "get", return_value=_response(STATUS)):
        sample = guard.read_meter("http://em3", 100.0)
    assert sample.phase_kw == (1.0, 2.0, -0.5)
    assert sample.net_wh == pytest.approx(4900 + 6000 + 6100)
    assert sample.import_wh == pytest.approx(18000)


def test_a_meter_without_three_phases_is_refused():
    with patch.object(guard.requests, "get", return_value=_response({"emeters": []})):
        with pytest.raises(ValueError):
            guard.read_meter("http://em3", 100.0)


def test_the_minute_log_keeps_only_the_last_70_minutes(data):
    now = 1_800_000_000.0
    old = guard.lg.Sample(now - 71 * 60, (1.0, 1.0, 1.0), 10.0, 10.0)
    new = guard.lg.Sample(now - 60, (1.0, 1.0, 1.0), 20.0, 20.0)
    guard.save_minutes([old, new])
    assert guard.load_minutes(now) == [new]


def test_a_broken_minute_log_starts_empty(data):
    (data / "guard_minutes.json").write_text("{trunc")
    assert guard.load_minutes(1_800_000_000.0) == []


def _garage(data, on=True, age=60, reason="plan_heat", now=1_800_000_000.0):
    state = {"on": on, "t": now - age, "reason": reason}
    (data / "garage_state.json").write_text(json.dumps(state))


@pytest.mark.parametrize(
    "on, age, reason, expected",
    [
        (True, 60, "plan_heat", True),
        (True, 3600, "plan_heat", False),
        (False, 60, "plan_coast", False),
        (True, 60, "under_floor", False),
        (True, 60, "stale_reading", False),
    ],
)
def test_only_a_fresh_planned_heat_can_be_shed(data, monkeypatch, on, age, reason, expected):
    monkeypatch.setattr(guard, "OVERRIDES", data / "load_overrides.json")
    _garage(data, on, age, reason)
    assert guard.garage_sheddable(1_800_000_000.0) is expected


def test_a_held_garage_is_not_shed_again(data, monkeypatch):
    monkeypatch.setattr(guard, "OVERRIDES", data / "load_overrides.json")
    now = 1_800_000_000.0
    _garage(data)
    guard.lo.write_overrides(
        data / "load_overrides.json",
        [guard.lo.Override("garage_heater", "OFF", now - 60, now + 600, "x")],
        now,
    )
    assert not guard.garage_sheddable(now)


def test_the_pump_command_comes_from_its_state_file(data):
    (data / "pump_state.json").write_text(json.dumps({"last_command": "ON"}))
    assert guard.pump_command(data / "pump_state.json") == "ON"
    assert guard.pump_command(data / "none.json") is None


class TestMain:
    @pytest.fixture
    def run(self, data, monkeypatch):
        config = Mock(
            power_cap_section={
                "night_factor": 0.8,
                "night_start_hour": 22,
                "night_end_hour": 7,
                "month_floor_kw": 7.5,
                "plan_margin_kw": 0.3,
                "guard_margin_kw": 0.1,
                "tariff_eur_per_kw": 1.97,
                "max_import_kw": 34.5,
            }
        )
        config.load_guard_section = {"mode": "dry_run", "pump_ale_kw": 3.0}
        config.garage_section = {
            "relay_urls": ["http://r1/relay/0", "http://r2/relay/0"],
            "heater_kw": [1.07, 1.06],
            "sensor_name": "Autotalli",
            "sensor_status_file": "data/shelly_ht_status.json",
            "target_c": 5.0,
            "floor_c": 2.0,
            "stale_after_s": 10800,
            "off_timer_s": 4500,
            "loss_k_per_h_per_k": 0.010,
            "loss_k_per_h": 0.08,
            "heat_gross_k_per_h": 0.6,
        }
        config.shelly_em3_url = "http://em3"
        config.influxdb_bucket_load_control = "load_control"
        influx = Mock()
        monkeypatch.delenv("STAGING_MODE", raising=False)
        monkeypatch.setattr(guard, "get_config", lambda: config)
        monkeypatch.setattr(guard, "InfluxClient", lambda c, timeout_ms: influx)
        return influx

    def test_an_unreadable_meter_writes_nothing(self, run, monkeypatch):
        monkeypatch.setattr(
            guard.requests, "get", Mock(side_effect=requests.ConnectionError("down"))
        )
        assert guard.main(guard.Watchdog(60)) == 1
        run.write_api.write.assert_not_called()

    def test_a_reading_goes_to_the_minute_log_and_a_point_is_written(self, run, data, monkeypatch):
        monkeypatch.setattr(guard.requests, "get", Mock(return_value=_response(STATUS)))
        assert guard.main(guard.Watchdog(60)) == 0
        assert len(json.loads((data / "guard_minutes.json").read_text())) == 1
        point = run.write_api.write.call_args.kwargs["record"]
        assert point.to_line_protocol().startswith("load_guard,data_type=dry_run")

    def test_a_failed_write_still_ends_well(self, run, monkeypatch):
        monkeypatch.setattr(guard.requests, "get", Mock(return_value=_response(STATUS)))
        run.write_api.write = Mock(side_effect=RuntimeError("influx down"))
        assert guard.main(guard.Watchdog(60)) == 0

    def test_a_full_disk_does_not_stop_the_guard(self, run, monkeypatch):
        monkeypatch.setattr(guard.requests, "get", Mock(return_value=_response(STATUS)))
        monkeypatch.setattr(guard, "save_minutes", Mock(side_effect=OSError("no space")))
        assert guard.main(guard.Watchdog(60)) == 0
        run.write_api.write.assert_called_once()

    def test_the_test_limit_replaces_the_cap(self, run, monkeypatch):
        monkeypatch.setattr(guard.requests, "get", Mock(return_value=_response(STATUS)))
        monkeypatch.setenv("LOAD_GUARD_TEST_LIMIT_KW", "1.5")
        assert guard.main(guard.Watchdog(60)) == 0
        line = run.write_api.write.call_args.kwargs["record"].to_line_protocol()
        assert "limit_kw=1.5" in line

    @pytest.mark.parametrize(
        "age_s, earlier_s, blocked, after",
        [
            # One minute after a shed no reading shows it yet: nothing more is shed
            (60, None, True, True),
            # The earlier reading is before the shed shows: one is not enough
            (130, 60, True, True),
            # Two readings after the shed: they alone give the power
            (200, 60, False, True),
            (guard.SETTLE_S + 60, None, False, False),
        ],
    )
    def test_after_a_shed_only_the_later_readings_count(
        self, run, data, monkeypatch, age_s, earlier_s, blocked, after
    ):
        monkeypatch.setattr(guard.requests, "get", Mock(return_value=_response(STATUS)))
        now = time.time()
        (data / "pump_state.json").write_text(json.dumps({"last_command": "ALE"}))
        _garage(data, now=now)
        if earlier_s is not None:
            row = [now - earlier_s, 2.0, 2.0, 2.0, 16990.0, 17990.0]
            (data / "guard_minutes.json").write_text(json.dumps([row]))
        hold = guard.lo.Override("geothermal_pump", "ALE", now - age_s, now + 900, "x", "ON")
        guard.lo.write_overrides(data / "load_overrides.json", [hold], now)
        judge = Mock(wraps=guard.lg.judge)
        monkeypatch.setattr(guard.lg, "judge", judge)
        assert guard.main(guard.Watchdog(60)) == 0
        available, power_after = judge.call_args.args[4], judge.call_args.args[5]
        assert (available == []) is blocked
        assert (power_after is not None) is after
        if after:
            assert power_after == pytest.approx(now - age_s + guard.SHED_DELAY_S, abs=1)
        line = run.write_api.write.call_args.kwargs["record"].to_line_protocol()
        assert f"waiting={'true' if blocked else 'false'}" in line

    def _shed(self, run, monkeypatch, done):
        monkeypatch.setattr(guard.requests, "get", Mock(return_value=_response(STATUS)))
        guard.get_config().load_guard_section = {"mode": "act", "pump_ale_kw": 3.0}
        sheds = (guard.lg.Shed("pump_ale", 3.0),)
        verdict = guard.lg.Verdict(0.0, 9.0, 9.0, 7.4, "two_phase", sheds, True)
        monkeypatch.setattr(guard.lg, "judge", lambda *args: verdict)
        monkeypatch.setattr(guard, "_act", lambda *args: done)
        assert guard.main(guard.Watchdog(60)) == 0
        return [c.kwargs["record"].to_line_protocol() for c in run.write_api.write.call_args_list]

    def test_a_pump_shed_is_written_as_an_actual_ale_beside_the_guard_point(self, run, monkeypatch):
        lines = self._shed(run, monkeypatch, ["pump_ale"])
        assert len(lines) == 2 and lines[1].startswith("load_guard,data_type=actual")
        assert lines[0].startswith("load_control,data_type=actual,load_id=geothermal_pump")
        assert 'command="ALE"' in lines[0] and 'reason="cap_guard_two_phase"' in lines[0]

    def test_a_failed_pump_point_write_still_writes_the_guard_point(self, run, monkeypatch):
        run.write_api.write = Mock(side_effect=[RuntimeError("timeout"), None])
        lines = self._shed(run, monkeypatch, ["pump_ale"])
        assert lines[1].startswith("load_guard,data_type=actual")

    @pytest.mark.parametrize("done", [[], ["garage_off"]])
    def test_a_shed_that_did_not_switch_the_pump_writes_no_actual_point(
        self, run, monkeypatch, done
    ):
        assert len(self._shed(run, monkeypatch, done)) == 1

    def test_staging_reads_the_mock_pump_state(self, run, data, monkeypatch):
        monkeypatch.setattr(guard.requests, "get", Mock(return_value=_response(STATUS)))
        monkeypatch.setenv("STAGING_MODE", "true")
        seen = []
        monkeypatch.setattr(guard, "pump_command", lambda path: seen.append(path.name))
        assert guard.main(guard.Watchdog(60)) == 0
        assert seen == ["pump_state_dry_run.json"]


@pytest.mark.parametrize(
    "section",
    [
        {"mode": "act"},
        {"mode": "live", "pump_ale_kw": 3.0},
    ],
)
def test_a_bad_guard_section_is_refused(section):
    with pytest.raises(ValueError):
        guard.guard_settings(section, 2.13)


class TestAct:
    NOW = 1_800_000_000.0 - 1_800_000_000.0 % 3600 + 1200

    def _verdict(self, loads):
        sheds = tuple(guard.lg.Shed(name, 1.0) for name in loads)
        return guard.lg.Verdict(
            guard.lg.hour_start(self.NOW), 9.0, 9.0, 7.9, "car_5kw", sheds, True
        )

    def _pump(self, last="ON", ok=True):
        pump = Mock(last_command=last)
        pump.execute_command = Mock(return_value={"success": ok, "error": None if ok else "i2c"})
        return pump

    def test_a_shed_switches_the_load_and_holds_it_to_the_hour_end(self, data, monkeypatch):
        path = data / "load_overrides.json"
        monkeypatch.setattr(guard, "OVERRIDES", path)
        relays = [guard.MockGarageRelay("a", ison=True), guard.MockGarageRelay("b", ison=True)]
        pump = self._pump()
        seen = []

        def command(cmd, scheduled, actual):
            seen.append(guard.lo.active_override(path, "geothermal_pump", self.NOW))
            return {"success": True}

        pump.execute_command = Mock(side_effect=command)
        done = guard.act(
            self._verdict(["garage_off", "pump_ale"]), self.NOW, relays, 4500, lambda: pump
        )
        assert done == ["garage_off", "pump_ale"]
        assert all(r.commands == [(False, 4500)] for r in relays)
        assert seen[0] is not None, "the hold must be written before the pump switches"
        held = guard.lo.read_overrides(path)
        assert {o.load_id for o in held} == {"garage_heater", "geothermal_pump"}
        assert all(o.until == guard.lg.hour_start(self.NOW) + 3600 for o in held)
        assert [o.restore_to for o in held if o.load_id == "geothermal_pump"] == ["ON"]

    def test_a_pump_already_in_ale_is_left(self, data):
        pump = self._pump()
        verdict = self._verdict(["pump_ale"])
        assert guard.act(verdict, self.NOW, [], 4500, lambda: pump) == ["pump_ale"]
        pump.last_command = "ALE"
        assert guard.act(verdict, self.NOW + 60, [], 4500, lambda: pump) == []
        assert pump.execute_command.call_count == 1

    @pytest.mark.parametrize("last", ["EVU", "ALE", None])
    def test_only_a_pump_that_is_on_is_shed(self, data, last):
        """A program EVU or ALE written after the verdict stays as it is."""
        pump = self._pump(last=last)
        assert guard.act(self._verdict(["pump_ale"]), self.NOW, [], 4500, lambda: pump) == []
        pump.execute_command.assert_not_called()
        assert guard.lo.read_overrides(data / "load_overrides.json") == []

    @pytest.mark.parametrize("last", ["ON", "ALE"])
    def test_the_guard_never_sends_evu(self, data, last):
        pump = self._pump(last=last)
        assert guard.act(self._verdict(["pump_evu"]), self.NOW, [], 4500, lambda: pump) == []
        pump.execute_command.assert_not_called()
        assert guard.lo.read_overrides(data / "load_overrides.json") == []

    def test_a_failed_pump_command_leaves_no_hold(self, data, monkeypatch):
        monkeypatch.setattr(guard, "OVERRIDES", data / "load_overrides.json")
        pump = self._pump(ok=False)
        assert guard.act(self._verdict(["pump_ale"]), self.NOW, [], 4500, lambda: pump) == []
        assert guard.lo.read_overrides(data / "load_overrides.json") == []

    def test_a_failed_relay_leaves_no_hold(self, data, monkeypatch):
        monkeypatch.setattr(guard, "OVERRIDES", data / "load_overrides.json")
        dead = Mock(set=Mock(return_value=None))
        good = guard.MockGarageRelay("b", ison=True)
        verdict = self._verdict(["garage_off"])
        assert guard.act(verdict, self.NOW, [dead, good], 4500, lambda: Mock()) == []
        assert guard.lo.read_overrides(data / "load_overrides.json") == []

    def test_an_unwritable_hold_switches_nothing(self, data, monkeypatch):
        monkeypatch.setattr(guard, "OVERRIDES", data / "load_overrides.json")
        monkeypatch.setattr(guard.lo, "write_overrides", Mock(side_effect=OSError("read-only")))
        pump = self._pump()
        with pytest.raises(OSError):
            guard.act(self._verdict(["pump_ale"]), self.NOW, [], 4500, lambda: pump)
        pump.execute_command.assert_not_called()

    def test_a_busy_lock_sheds_nothing(self, data, monkeypatch):
        monkeypatch.setattr(guard, "OVERRIDES", data / "load_overrides.json")
        pump = self._pump()
        with guard.control_lock(0):
            with pytest.raises(guard.ControlLockTimeout):
                guard.act(self._verdict(["pump_ale"]), self.NOW, [], 4500, lambda: pump)
        pump.execute_command.assert_not_called()

    def test_each_shed_stage_is_marked(self, data, monkeypatch):
        monkeypatch.setattr(guard, "OVERRIDES", data / "load_overrides.json")
        stages = []
        guard.act(self._verdict(["pump_ale"]), self.NOW, [], 4500, self._pump, stages.append)
        assert stages == ["control lock", "garage relays", "pump"]


def test_the_guard_makes_one_short_try_per_relay():
    relays = guard._relays(["http://r1/relay/0"], staging=False)
    assert relays[0].tries == 1 and relays[0].timeout_s == guard.RELAY_TIMEOUT_S
    assert isinstance(guard._relays(["http://r1/relay/0"], staging=True)[0], guard.MockGarageRelay)


NOW = 1_800_000_000.0


@pytest.mark.parametrize(
    "holds, expected",
    [
        ([("garage_heater", -60, 600)], NOW - 60),
        ([("garage_heater", -guard.SETTLE_S + 5, 600)], NOW - guard.SETTLE_S + 5),
        ([("garage_heater", -guard.SETTLE_S - 5, 600)], None),
        # An ended hold and a hold not yet begun settle nothing
        ([("garage_heater", -1200, -60)], None),
        ([("garage_heater", 60, 600)], None),
        # The newest fresh hold counts
        ([("garage_heater", -300, 600), ("geothermal_pump", -120, 600)], NOW - 120),
    ],
)
def test_the_fresh_shed_is_the_newest_running_hold_within_settle(data, holds, expected):
    overrides = [
        guard.lo.Override(load, "OFF" if load == "garage_heater" else "ALE", NOW + s, NOW + u, "x")
        for load, s, u in holds
    ]
    guard.lo.write_overrides(data / "load_overrides.json", overrides, NOW)
    assert guard.fresh_shed(NOW) == expected


def test_the_minute_log_goes_to_the_runtime_directory(monkeypatch, tmp_path):
    monkeypatch.setenv("RUNTIME_DIRECTORY", str(tmp_path))
    assert _wrapper().MINUTE_LOG == tmp_path / "guard_minutes.json"
    monkeypatch.delenv("RUNTIME_DIRECTORY")
    assert _wrapper().MINUTE_LOG == guard.DATA / "guard_minutes.json"


def test_run_gives_main_the_deadline(monkeypatch):
    seen = []
    monkeypatch.setattr(guard, "main", lambda watchdog: seen.append(watchdog.limit_s) or 0)
    assert guard.run() == 0
    assert seen == [guard.DEADLINE_S]
