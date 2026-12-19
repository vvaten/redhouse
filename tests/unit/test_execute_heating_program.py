"""Tests for the program of the day before in the executor wrapper."""

import datetime
import importlib.util
import json
import pathlib
import sys
from unittest.mock import Mock, patch

import pytest

from src.common import control_lock
from src.control import load_overrides as lo
from src.control.hardware_implementations import MockHardwareInterface
from src.control.pump_controller import PumpController
from src.monitoring.program_check import program_path

REPO_ROOT = pathlib.Path(__file__).parent.parent.parent
PROGRAM = {"version": "2.0.0", "program_date": "2026-10-11", "loads": {}}


def _load_wrapper():
    path = REPO_ROOT / "execute_heating_program_v2.py"
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


wrapper = _load_wrapper()


@pytest.fixture(autouse=True)
def no_live_holds(tmp_path, monkeypatch):
    """On the Pi, data/load_overrides.json holds the live load guard holds; a test
    that read it would stop at a real hold, and with it the deploy."""
    monkeypatch.setattr(wrapper, "OVERRIDES", tmp_path / "no_holds.json")


def _write_previous(base, text):
    path = program_path(datetime.date(2026, 10, 11), str(base))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


class TestLoadPreviousProgram:
    """A bad program of the day before must not stop today's run."""

    def test_loads_the_day_before(self, tmp_path):
        _write_previous(tmp_path, json.dumps(PROGRAM))
        assert wrapper._load_previous_program("2026-10-12", str(tmp_path)) == PROGRAM

    def test_missing_or_unusable_gives_none(self, tmp_path):
        assert wrapper._load_previous_program("2026-10-12", str(tmp_path)) is None
        for text in ("", "{trunc", "null", "[]", json.dumps({"version": "2.0.0"})):
            _write_previous(tmp_path, text)
            assert wrapper._load_previous_program("2026-10-12", str(tmp_path)) is None, text


class TestDayTransition:
    def _at(self, hour, minute):
        now = Mock()
        now.hour, now.minute = hour, minute
        clock = Mock()
        clock.datetime.now = Mock(return_value=now)
        return patch.object(wrapper, "datetime", clock)

    def test_merges_in_the_first_quarter_hour(self):
        executor = Mock()
        executor.handle_day_transition = Mock(return_value="merged")
        with self._at(0, 5):
            assert wrapper._handle_day_transition_if_needed(executor, "today", "y") == "merged"
        executor.handle_day_transition.assert_called_once_with("today", "y")

    def test_no_merge_without_the_previous_program_or_later(self):
        executor = Mock()
        with self._at(0, 5):
            assert wrapper._handle_day_transition_if_needed(executor, "today", None) == "today"
        with self._at(0, 15):
            assert wrapper._handle_day_transition_if_needed(executor, "today", "y") == "today"
        executor.handle_day_transition.assert_not_called()


class TestMainPassesThePreviousProgram:
    """The midnight pulse guard needs yesterday's program in every path."""

    @pytest.fixture
    def executor(self, tmp_path, monkeypatch):
        _write_previous(tmp_path, json.dumps(PROGRAM))
        fake = Mock()
        fake.handle_day_transition = Mock(side_effect=lambda program, previous: program)
        fake.execute_program = Mock(
            return_value={
                "executed_count": 0,
                "skipped_count": 0,
                "failed_count": 0,
                "next_execution_time": None,
            }
        )
        monkeypatch.setattr(wrapper, "HeatingProgramExecutor", lambda dry_run: fake)
        monkeypatch.setattr(sys, "argv", ["x", "--date", "2026-10-12", "--base-dir", str(tmp_path)])
        return fake

    def test_to_the_program_run(self, executor):
        executor.load_program = Mock(return_value={"version": "2.0.0", "loads": {}})
        assert wrapper.main() == 0
        assert executor.execute_program.call_args.kwargs["previous_program"] == PROGRAM

    def test_to_the_pulse_check_without_a_program(self, executor):
        executor.load_program = Mock(side_effect=FileNotFoundError("missing"))
        assert wrapper.main() == 1
        assert executor.run_periodic_pulse.call_args.kwargs["previous_program"] == PROGRAM

    def test_to_the_pulse_check_with_a_broken_program(self, executor):
        """A broken file for today must still leave the pulse check running."""
        broken = [
            TypeError("null"),
            OSError("EIO from the SD card"),
            {"version": "2.0.0", "loads": {"x": {"schedule": None}}},
        ]
        for result in broken:
            executor.run_periodic_pulse.reset_mock()
            if isinstance(result, Exception):
                executor.load_program = Mock(side_effect=result)
            else:
                executor.load_program = Mock(return_value=result)
            assert wrapper.main() == 1
            executor.run_periodic_pulse.assert_called_once()
            executor.execute_program.assert_not_called()


class TestControlLock:
    """The executor commands the pump only while it holds the control lock."""

    @pytest.fixture
    def executor(self, tmp_path, monkeypatch):
        fake = Mock()
        fake.execute_program = Mock(
            return_value={
                "executed_count": 0,
                "skipped_count": 0,
                "failed_count": 0,
                "next_execution_time": None,
            }
        )
        fake.load_program = Mock(return_value={"version": "2.0.0", "loads": {}})
        monkeypatch.setattr(wrapper, "HeatingProgramExecutor", lambda dry_run: fake)
        monkeypatch.setattr(sys, "argv", ["x", "--date", "2026-10-12", "--base-dir", str(tmp_path)])
        return fake

    def test_the_run_holds_the_lock(self, executor):
        def try_lock(*args, **kwargs):
            with pytest.raises(control_lock.ControlLockTimeout):
                with control_lock.control_lock(0):
                    pass
            return {
                "executed_count": 0,
                "skipped_count": 0,
                "failed_count": 0,
                "next_execution_time": None,
            }

        executor.execute_program = Mock(side_effect=try_lock)
        assert wrapper.main() == 0
        executor.execute_program.assert_called_once()

    def test_a_taken_lock_stops_the_run_with_an_error(self, executor, monkeypatch):
        monkeypatch.setattr(wrapper, "LOCK_TIMEOUT_S", 0)
        with control_lock.control_lock(0):
            assert wrapper.main() == 1
        executor.execute_program.assert_not_called()
        executor.run_periodic_pulse.assert_not_called()


class TestGuardHold:
    """While the load guard holds the pump the program waits, then resumes."""

    def _hold(self, path, since, until, command="ALE", restore_to=None):
        entry = {
            "load_id": "geothermal_pump",
            "command": command,
            "since": since,
            "until": until,
            "reason": "cap_guard_car_5kw",
            "restore_to": restore_to,
        }
        path.write_text(json.dumps({"overrides": [entry]}))

    def test_only_the_pulse_check_runs_while_the_hold_runs(self, tmp_path, monkeypatch):
        now = int(datetime.datetime.now().timestamp())
        self._hold(tmp_path / "o.json", now - 60, now + 600)
        monkeypatch.setattr(wrapper, "OVERRIDES", tmp_path / "o.json")
        fake = Mock()
        fake.load_program = Mock(return_value={"version": "2.0.0", "loads": {}})
        monkeypatch.setattr(wrapper, "HeatingProgramExecutor", lambda dry_run: fake)
        monkeypatch.setattr(sys, "argv", ["x", "--base-dir", str(tmp_path)])
        assert wrapper.main() == 0
        fake.execute_program.assert_not_called()
        fake.run_periodic_pulse.assert_called_once()

    def _executor(self, last_command="ALE", last_time=1500, due=True):
        pump = Mock(last_command_time=last_time, last_command=last_command)
        pump.execute_command = Mock(return_value={"success": True})
        executor = Mock()
        executor.load_controller.pump_controller = pump
        entry = {"command": "ON", "timestamp": 100} if due else None
        executor.due_pump_entry = Mock(return_value=entry)
        return executor, pump

    def test_after_the_hold_the_due_state_is_applied(self, tmp_path, monkeypatch):
        self._hold(tmp_path / "o.json", 1000, 2000)
        monkeypatch.setattr(wrapper, "OVERRIDES", tmp_path / "o.json")
        executor, pump = self._executor()
        wrapper._restore_after_override(executor, [], 2005)
        pump.execute_command.assert_called_once_with("ON", 100, 2005)

    def test_the_command_after_the_hold_is_written_to_the_history(self, tmp_path, monkeypatch):
        self._hold(tmp_path / "o.json", 1000, 2000)
        monkeypatch.setattr(wrapper, "OVERRIDES", tmp_path / "o.json")
        executor, pump = self._executor()
        wrapper._restore_after_override(executor, ["today"], 2005)
        executor.record_pump_command.assert_called_once_with(
            ["today"], "ON", {"success": True}, "guard_hold_over", executor.due_pump_entry()
        )

    def test_a_failed_command_after_the_hold_is_not_written(self, tmp_path, monkeypatch):
        self._hold(tmp_path / "o.json", 1000, 2000)
        monkeypatch.setattr(wrapper, "OVERRIDES", tmp_path / "o.json")
        executor, pump = self._executor()
        pump.execute_command = Mock(return_value={"success": False, "error": "i2c"})
        wrapper._restore_after_override(executor, ["today"], 2005)
        executor.record_pump_command.assert_not_called()

    def test_after_a_reboot_the_hold_is_still_handed_back(self, tmp_path, monkeypatch):
        """The boot restore re-applies the hold's ALE with a time after the hold."""
        self._hold(tmp_path / "o.json", 1000, 2000)
        monkeypatch.setattr(wrapper, "OVERRIDES", tmp_path / "o.json")
        executor, pump = self._executor(last_time=2500)
        wrapper._restore_after_override(executor, [], 2600)
        pump.execute_command.assert_called_once_with("ON", 100, 2600)

    def test_without_a_due_entry_the_state_before_the_hold_returns(self, tmp_path, monkeypatch):
        self._hold(tmp_path / "o.json", 1000, 2000, command="ALE", restore_to="ON")
        monkeypatch.setattr(wrapper, "OVERRIDES", tmp_path / "o.json")
        executor, pump = self._executor(last_command="ALE", due=False)
        wrapper._restore_after_override(executor, [], 2005)
        pump.execute_command.assert_called_once_with("ON", 2005, 2005)

    def test_an_evu_hold_in_the_file_is_ignored(self, tmp_path, monkeypatch):
        """The guard never holds the pump in EVU, so such an entry drives nothing."""
        now = int(datetime.datetime.now().timestamp())
        self._hold(tmp_path / "o.json", now - 60, now + 600, command="EVU", restore_to="ON")
        monkeypatch.setattr(wrapper, "OVERRIDES", tmp_path / "o.json")
        assert wrapper.active_override(tmp_path / "o.json", wrapper.PUMP_LOAD, now) is None
        executor, pump = self._executor(last_command="EVU")
        wrapper._restore_after_override(executor, [], now + 700)
        pump.execute_command.assert_not_called()

    def test_a_pump_that_left_the_holds_state_is_left_alone(self, tmp_path, monkeypatch):
        self._hold(tmp_path / "o.json", 1000, 2000)
        monkeypatch.setattr(wrapper, "OVERRIDES", tmp_path / "o.json")
        executor, pump = self._executor(last_command="ON")
        wrapper._restore_after_override(executor, [], 2005)
        pump.execute_command.assert_not_called()

    def test_an_old_hold_is_not_handed_back_again(self, tmp_path, monkeypatch):
        self._hold(tmp_path / "o.json", 1000, 2000)
        monkeypatch.setattr(wrapper, "OVERRIDES", tmp_path / "o.json")
        executor, pump = self._executor()
        wrapper._restore_after_override(executor, [], 2000 + lo.RESTORE_WINDOW_S + 1)
        pump.execute_command.assert_not_called()


class TestPrePulse:
    """--pre-pulse pulses before a coming ON, under the lock, outside holds."""

    @pytest.fixture
    def pump(self, tmp_path, monkeypatch):
        now = int(datetime.datetime.now().timestamp())
        program = {
            "version": "2.0.0",
            "loads": {
                "geothermal_pump": {
                    "schedule": [
                        {"timestamp": now - 600, "local_time": "a", "command": "ALE"},
                        {"timestamp": now + 30, "local_time": "b", "command": "ON"},
                    ]
                }
            },
        }
        path = program_path(wrapper.helsinki_date(), str(tmp_path))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(program))
        real = PumpController(hardware=MockHardwareInterface(), state_file=str(tmp_path / "s"))
        real.last_command = "ALE"
        fake = Mock()
        fake.load_controller.pump_controller = real
        monkeypatch.setattr(wrapper, "HeatingProgramExecutor", lambda dry_run: fake)
        monkeypatch.setattr(wrapper, "OVERRIDES", tmp_path / "o.json")
        monkeypatch.setattr(sys, "argv", ["x", "--pre-pulse", "--base-dir", str(tmp_path)])
        return real

    def test_pulses_and_releases_to_ale(self, pump):
        assert wrapper.main() == 0
        assert pump.hardware.commands_executed == ["EVU", "ALE"]

    def test_a_guard_hold_blocks_it(self, pump, tmp_path):
        now = int(datetime.datetime.now().timestamp())
        TestGuardHold()._hold(tmp_path / "o.json", now - 60, now + 600)
        assert wrapper.main() == 0
        assert pump.hardware.commands_executed == []

    def test_a_taken_lock_skips_it_without_a_failure(self, pump):
        """The ON pulses by itself, so the unit must not show as failed."""
        with control_lock.control_lock(0):
            with patch.object(wrapper, "PRE_PULSE_LOCK_TIMEOUT_S", 0):
                assert wrapper.main() == 0
        assert pump.hardware.commands_executed == []

    def test_it_runs_on_now_only(self, monkeypatch):
        monkeypatch.setattr(sys, "argv", ["x", "--pre-pulse", "--date", "2026-10-12"])
        with pytest.raises(SystemExit):
            wrapper.parse_args()
