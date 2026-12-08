"""Tests for the shell logic in the deploy scripts."""

import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from src.control import pump_restore
from src.control.pump_controller import PumpController

REPO = Path(__file__).parents[2]
# The request timeout of the timedatectl call
TIMEDATECTL_TIMEOUT = 10
PRODUCTION_DEPLOY = REPO / "deployment" / "deploy_production.sh"
STAGING_DEPLOY = REPO / "deployment" / "deploy_staging.sh"
INSTALL = REPO / "deployment" / "deploy_install.sh"
WAS_RUNNING_TEST = REPO / "tests" / "shell" / "was_running.sh"
ALWAYS_ON_TEST = REPO / "tests" / "shell" / "is_always_on.sh"

# Resolve the executable, never the bare name. Windows resolves "bash"
# to System32\bash.exe, which is WSL and cannot see C:\Projects, so
# every one of these tests exited 127 without asserting anything.
BASH = shutil.which("bash")


@pytest.mark.skipif(BASH is None, reason="bash not available")
class TestWasRunningMatcher:
    def test_shell_assertions_pass(self):
        """Guards the whitespace bug that disabled every timer.

        RUNNING_TIMERS comes from a pipeline, so it is newline separated,
        while was_running compares on surrounding spaces. Without the tr
        normalisation nothing matches and the deploy disables everything.
        """
        result = subprocess.run(
            [BASH, str(WAS_RUNNING_TEST)], capture_output=True, text=True, timeout=60
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "FAIL" not in result.stdout

    def test_always_on_matcher_executes(self):
        """The matcher that keeps the watchdog enabled through a deploy."""
        result = subprocess.run(
            [BASH, str(ALWAYS_ON_TEST), str(PRODUCTION_DEPLOY)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "FAIL" not in result.stdout


class TestCaptureNormalisesWhitespace:
    """The capture must produce a space separated list, not newlines."""

    def test_production_capture_pipes_through_tr(self):
        text = PRODUCTION_DEPLOY.read_text(encoding="utf-8")
        match = re.search(r"RUNNING_TIMERS=\$\((.*?)\)\n", text, re.S)
        assert match, "RUNNING_TIMERS assignment not found"
        assert "tr '\\n' ' '" in match.group(1), "capture must normalise newlines"

    def test_production_matcher_is_space_based(self):
        text = PRODUCTION_DEPLOY.read_text(encoding="utf-8")
        assert '*" $1 "*)' in text, "was_running should match on surrounding spaces"


@pytest.mark.skipif(BASH is None, reason="bash not available")
class TestScriptsParse:
    @pytest.mark.parametrize("script", [PRODUCTION_DEPLOY, STAGING_DEPLOY])
    def test_syntax_is_valid(self, script):
        result = subprocess.run(
            [BASH, "-n", str(script)], capture_output=True, text=True, timeout=60
        )
        assert result.returncode == 0, result.stderr


def _timezone_gate(script: Path) -> tuple[str, int]:
    text = script.read_text(encoding="utf-8")
    match = re.search(r"HOST_TIMEZONE=.*?\nfi\n", text, re.S)
    assert match, f"no timezone gate in {script.name}"
    return match.group(0), match.start()


class TestTimezoneGate:
    """The local-time timers are only right on a host on Helsinki time."""

    @pytest.mark.parametrize("script", [PRODUCTION_DEPLOY, STAGING_DEPLOY, INSTALL])
    def test_gate_runs_before_any_timer_is_touched(self, script):
        _, start = _timezone_gate(script)
        assert start < script.read_text(encoding="utf-8").index("systemctl")

    @pytest.mark.skipif(BASH is None, reason="bash not available")
    @pytest.mark.parametrize("script", [PRODUCTION_DEPLOY, STAGING_DEPLOY, INSTALL])
    @pytest.mark.parametrize("zone, code", [("Europe/Helsinki", 0), ("UTC", 1), ("", 1)])
    def test_gate_refuses_any_other_zone(self, script, zone, code):
        gate, _ = _timezone_gate(script)
        stub = f"timedatectl() {{ echo '{zone}'; }}\n"
        result = subprocess.run([BASH, "-c", stub + gate], capture_output=True, timeout=60)
        assert result.returncode == code


class TestBothScriptsRestoreOnExit:
    """A failed deploy must not leave an environment stopped."""

    @pytest.mark.parametrize("script", [PRODUCTION_DEPLOY, STAGING_DEPLOY])
    def test_trap_on_exit_present(self, script):
        text = script.read_text(encoding="utf-8")
        assert "trap restore_timers EXIT" in text


class TestHealthCheckUnit:
    """Warnings must not put the unit into failed state."""

    UNIT = REPO / "deployment" / "systemd" / "redhouse-health-check.service"

    def test_warning_exit_code_counts_as_success(self):
        """run_health_check returns 2 for warnings, which are mailed already.

        Without this the unit flaps failed on every warning and
        systemctl --failed stops meaning anything for it.
        """
        text = self.UNIT.read_text(encoding="utf-8")
        assert "SuccessExitStatus=2" in text

    def test_failures_still_fail_the_unit(self):
        """Exit 1 is a real failure and must not be whitelisted too."""
        text = self.UNIT.read_text(encoding="utf-8")
        for line in text.splitlines():
            if line.startswith("SuccessExitStatus="):
                assert line.split("=", 1)[1].split() == ["2"]


def _health_check_minute(timer_text: str) -> int:
    match = re.search(r"^OnCalendar=\*:(\d{1,2})/15( UTC)?$", timer_text, re.M)
    assert match, "health check OnCalendar not found"
    return int(match.group(1))


def _deploy_windows() -> list:
    deploy = PRODUCTION_DEPLOY.read_text(encoding="utf-8")
    match = re.search(r"OPTIMAL_WINDOWS=\(([0-9 ]+)\)", deploy)
    assert match, "OPTIMAL_WINDOWS not found"
    return [int(x) for x in match.group(1).split()]


@pytest.mark.skipif(BASH is None, reason="bash not available")
class TestStagingScheduleDoesNotCollide:
    """Staging must not fire its health check with production's."""

    GENERATOR = REPO / "deployment" / "generate_staging_systemd.sh"
    PROD_TIMER = REPO / "deployment" / "systemd" / "redhouse-health-check.timer"

    def _staging_minute(self, tmp_path) -> int:
        """Run the generator's own sed, so the assertion is behavioural.

        Asserting the string appears in the script passed while the
        pattern matched nothing, which is how the offset could break.
        """
        text = self.GENERATOR.read_text(encoding="utf-8")
        expr = re.search(r"sed -i -E '([^']+)'", text)
        assert expr, "generator sed expression not found"
        target = tmp_path / "staging.timer"
        target.write_text(self.PROD_TIMER.read_text(encoding="utf-8"), encoding="utf-8")
        result = subprocess.run(
            [BASH, "-c", f"sed -i -E '{expr.group(1)}' '{target.as_posix()}'"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stderr
        return _health_check_minute(target.read_text(encoding="utf-8"))

    def test_generator_actually_rewrites_the_minute(self, tmp_path):
        """The sed must fire against whatever production currently uses."""
        prod = _health_check_minute(self.PROD_TIMER.read_text(encoding="utf-8"))
        assert self._staging_minute(tmp_path) != prod

    def test_both_minutes_avoid_the_deploy_windows(self, tmp_path):
        """A run inside a deploy window would race the deploy."""
        prod = _health_check_minute(self.PROD_TIMER.read_text(encoding="utf-8"))
        staging = self._staging_minute(tmp_path)
        for start in _deploy_windows():
            for label, minute in [("production", prod), ("staging", staging)]:
                for m in range(minute, 60, 15):
                    assert not start <= m <= start + 2, f"{label} :{m} in window {start}"

    def test_production_is_off_the_quarter_hour(self):
        """Every read timeout in 7 days landed on :00, :15, :30 or :45."""
        prod = _health_check_minute(self.PROD_TIMER.read_text(encoding="utf-8"))
        assert prod % 15 != 0, "health check is back on the quarter hour"


GUARD_UNIT = REPO / "deployment" / "systemd" / "redhouse-load-guard.service"


def test_the_guard_keeps_its_minute_log_in_ram_between_runs():
    """Without Preserve systemd empties the folder after each run, and the
    guard could never confirm an hour over the limit."""
    text = GUARD_UNIT.read_text(encoding="utf-8")
    assert _values(text, "RuntimeDirectory") == ["redhouse-load-guard"]
    assert _values(text, "RuntimeDirectoryPreserve") == ["yes"]


@pytest.mark.skipif(BASH is None, reason="bash not available")
def test_staging_gets_its_own_runtime_directory(tmp_path):
    """A shared RAM folder would let staging and production write one minute log."""
    text = (REPO / "deployment" / "generate_staging_systemd.sh").read_text(encoding="utf-8")
    block = re.search(r"    sed \\\n(.*?)\"\$src_file\"", text, re.DOTALL)
    assert block, "generator sed block not found"
    exprs = re.findall(r"-e '([^']+)'", block.group(1))
    target = tmp_path / "guard.service"
    target.write_text(GUARD_UNIT.read_text(encoding="utf-8"), encoding="utf-8")
    args = " ".join(f"-e '{e}'" for e in exprs)
    result = subprocess.run(
        [BASH, "-c", f"sed -i {args} '{target.as_posix()}'"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    staging = _values(target.read_text(encoding="utf-8"), "RuntimeDirectory")
    assert staging == ["redhouse-staging-load-guard"]


class TestStagingTimersScript:
    SCRIPT = REPO / "deployment" / "staging_timers.sh"

    @pytest.mark.parametrize(
        "timer",
        [
            "temperature",
            "health-check",
            "program-check",
            "program-fallback",
            "pinglogger",
        ],
    )
    def test_is_not_auto_started(self, timer):
        """These do nothing useful in staging, three of them by email."""
        text = self.SCRIPT.read_text(encoding="utf-8")
        match = re.search(r"NO_AUTO_START=\((.*?)^\)", text, re.S | re.M)
        assert match, "NO_AUTO_START not found"
        assert f'"{timer}"' in match.group(1)

    def test_the_network_summary_runs_in_staging(self):
        """It reads the production ping data and writes network_1hour_staging."""
        text = self.SCRIPT.read_text(encoding="utf-8")
        timers = re.search(r"^TIMERS=\((.*?)^\)", text, re.S | re.M)
        skipped = re.search(r"NO_AUTO_START=\((.*?)^\)", text, re.S | re.M)
        assert timers and skipped
        assert '"aggregate-network-1hour"' in timers.group(1)
        assert '"aggregate-network-1hour"' not in skipped.group(1)

    def test_temperature_is_still_startable_by_name(self):
        """Skipping it from start-all must not make the name invalid."""
        text = self.SCRIPT.read_text(encoding="utf-8")
        match = re.search(r"^TIMERS=\((.*?)^\)", text, re.S | re.M)
        assert match, "TIMERS not found"
        assert '"temperature"' in match.group(1)


class TestHeatingControlUnits:
    """The units that drive the heat pump and generate its program."""

    EXECUTE = REPO / "deployment" / "systemd" / "redhouse-execute-program.service"
    GENERATE = REPO / "deployment" / "systemd" / "redhouse-generate-program.timer"

    def test_pump_restore_drives_the_pump(self):
        """Since the cutover, redhouse, not wibatemp's cron line 27, restores at boot."""
        unit = REPO / "deployment" / "systemd" / "redhouse-pump-restore.service"
        exec_start = _values(unit.read_text(encoding="utf-8"), "ExecStart")
        assert len(exec_start) == 1 and "--dry-run" not in exec_start[0]

    def test_executor_and_restore_hand_over_together(self):
        """Both units drive the pump: one live and one dry-run is never right."""
        restore = REPO / "deployment" / "systemd" / "redhouse-pump-restore.service"
        dry = [
            "--dry-run" in _values(unit.read_text(encoding="utf-8"), "ExecStart")[0]
            for unit in (self.EXECUTE, restore)
        ]
        assert dry[0] == dry[1]

    def test_restore_runs_before_the_executor_with_room_to_finish(self):
        restore = REPO / "deployment" / "systemd" / "redhouse-pump-restore.service"
        text = restore.read_text(encoding="utf-8")
        assert "redhouse-execute-program.service" in " ".join(_values(text, "Before"))
        pc = PumpController
        relays = 2 * (pc.RELAY_ATTEMPTS - 1) * pc.RELAY_RETRY_WAIT
        waits = pump_restore.CLOCK_SYNC_TIMEOUT + pump_restore.LATE_SYNC_TIMEOUT
        overshoot = 2 * (pump_restore.CLOCK_SYNC_POLL + TIMEDATECTL_TIMEOUT)
        budget = waits + overshoot + 2 * (pc.EVU_CYCLE_DURATION + relays)
        assert int(_values(text, "TimeoutStartSec")[0]) >= budget

    def test_boot_units_follow_the_executor_and_are_never_started(self):
        """A rollback that stopped the executor must not get a live boot restore back."""
        text = PRODUCTION_DEPLOY.read_text(encoding="utf-8")
        units = _list(text, "BOOT_UNITS")
        assert units == ["redhouse-pump-restore"]
        for unit in units:
            assert (REPO / "deployment" / "systemd" / f"{unit}.service").is_file()
            assert not (REPO / "deployment" / "systemd" / f"{unit}.timer").exists()
        assert text.count('if should_run "redhouse-execute-program"; then') >= 2
        assert 'systemctl "$action" "$unit.service"' in text
        assert 'systemctl restart "$unit' not in text and 'systemctl start "$unit' not in text
        assert "verify_boot_units || STATES_OK=false" in text

    def test_executor_drives_the_pump(self):
        """Adding --dry-run back hands pump control away from redhouse, so it
        must be deliberate: change this test in the same commit."""
        text = self.EXECUTE.read_text(encoding="utf-8")
        exec_start = [ln for ln in text.splitlines() if ln.startswith("ExecStart=")]
        assert len(exec_start) == 1, exec_start
        assert "--dry-run" not in exec_start[0]

    FALLBACK = REPO / "deployment" / "systemd" / "redhouse-program-fallback.timer"
    SCHEDULE = re.compile(r"^\*-\*-\* (\d{2})\.\.(\d{2}):(\d{2}):00$")

    def _generate_schedule(self) -> tuple:
        """(first hour, last hour, minute) of the hourly retries."""
        schedules = _values(self.GENERATE.read_text(encoding="utf-8"), "OnCalendar")
        assert len(schedules) == 1, schedules
        match = self.SCHEDULE.match(schedules[0])
        assert match, f"not an hourly retry range: {schedules[0]}"
        return int(match.group(1)), int(match.group(2)), int(match.group(3))

    def test_generate_starts_at_15_06(self):
        first, _, minute = self._generate_schedule()
        assert (first, minute) == (15, 6)

    def test_generate_retries_until_late_evening_without_catchup(self):
        """A boot-time catch-up before the prices publish only fails."""
        first, last, _ = self._generate_schedule()
        assert (first, last) == (15, 23)
        assert not _has_catchup(self.GENERATE.read_text(encoding="utf-8"))

    def test_generate_skips_a_program_it_already_made(self):
        service = self.GENERATE.with_suffix(".service").read_text(encoding="utf-8")
        assert "--if-missing" in _values(service, "ExecStart")[0]

    def test_fallback_runs_after_the_last_retry(self):
        _, last, minute = self._generate_schedule()
        text = self.FALLBACK.read_text(encoding="utf-8")
        assert _values(text, "OnCalendar") == ["*-*-* 23:50:00"]
        assert (23, 50) > (last, minute)
        assert _has_catchup(text)

    def test_generate_avoids_the_deploy_windows(self):
        """A run inside a deploy window would race the deploy."""
        _, _, minute = self._generate_schedule()
        deploy = PRODUCTION_DEPLOY.read_text(encoding="utf-8")
        win = re.search(r"OPTIMAL_WINDOWS=\(([0-9 ]+)\)", deploy)
        assert win, "OPTIMAL_WINDOWS not found"
        for start in (int(x) for x in win.group(1).split()):
            assert not start <= minute <= start + 2, f"{minute} is inside window {start}"


class TestTimerSchedulesAreNotUnioned:
    """systemd unions OnCalendar lines, it does not replace them.

    Three collectors carried OnCalendar=hourly next to an offset entry,
    so each ran twice an hour and all three converged on :00.
    """

    SHORTHAND = {"minutely", "hourly", "daily", "weekly", "monthly", "yearly", "annually"}
    UNITS = sorted((REPO / "deployment" / "systemd").glob("*.timer"))

    def test_units_exist(self):
        assert self.UNITS, "no timer units found"

    def test_no_shorthand_beside_an_explicit_schedule(self):
        offenders = []
        for unit in self.UNITS:
            lines = [
                ln.split("=", 1)[1].strip()
                for ln in unit.read_text(encoding="utf-8").splitlines()
                if ln.startswith("OnCalendar=")
            ]
            if len(lines) > 1 and any(v.lower() in self.SHORTHAND for v in lines):
                offenders.append(f"{unit.name}: {lines}")
        assert not offenders, "shorthand unions with explicit times: " + "; ".join(offenders)


class TestMonitoringTimersSurviveADeploy:
    """The deploy disables anything that was not already running.

    redhouse-program-check was installed by the very deploy that then
    disabled it, and health_check skips disabled timers, so nothing
    reported the silence.
    """

    UNITS = REPO / "deployment" / "systemd"

    def test_production_deploy_has_an_always_on_list(self):
        text = PRODUCTION_DEPLOY.read_text(encoding="utf-8")
        match = re.search(r"ALWAYS_ON=\((.*?)^\)", text, re.S | re.M)
        assert match, "ALWAYS_ON not found"
        assert '"redhouse-program-check"' in match.group(1)

    def test_always_on_bypasses_the_was_running_gate(self):
        text = PRODUCTION_DEPLOY.read_text(encoding="utf-8")
        assert 'was_running "$1.timer" || is_always_on "$1"' in text
        assert text.count('if should_run "$timer"; then') == 2, "install and verify loops"

    def test_every_always_on_timer_exists(self):
        text = PRODUCTION_DEPLOY.read_text(encoding="utf-8")
        match = re.search(r"ALWAYS_ON=\((.*?)^\)", text, re.S | re.M)
        assert match
        for name in re.findall(r'"([^"]+)"', match.group(1)):
            assert (self.UNITS / f"{name}.timer").is_file(), name


TRIGGER_KEYS = (
    "OnCalendar",
    "OnBootSec",
    "OnStartupSec",
    "OnActiveSec",
    "OnUnitActiveSec",
    "OnUnitInactiveSec",
)


def _effective(text: str) -> dict:
    """Values of each live directive in order, as systemd reads them.
    Comments start with # or ;. An empty value resets that list, and an
    empty trigger resets every trigger."""
    values: dict = {}
    for ln in text.splitlines():
        if "=" in ln and not ln.lstrip().startswith(("#", ";")):
            key, value = (part.strip() for part in ln.split("=", 1))
            if not value and key in TRIGGER_KEYS:
                for trigger in TRIGGER_KEYS:
                    values[trigger] = []
            elif not value:
                values[key] = []
            elif key in values:
                values[key].append(value)
            else:
                values[key] = [value]
    return values


def _values(text: str, key: str) -> list:
    effective = _effective(text)
    return effective[key] if key in effective else []


def _directives(text: str) -> set:
    """Keys that still carry a value."""
    return {k for k, v in _effective(text).items() if v}


DAILY = re.compile(r"^(daily|(\*-\*-\* )?\d{1,2}:\d{2}(:\d{2})?)$")


def _daily_schedules(text: str) -> list:
    return [s for s in _values(text, "OnCalendar") if DAILY.match(s)]


def _has_catchup(text: str) -> bool:
    """A single-valued setting: the last assignment wins."""
    persistent = _values(text, "Persistent")
    return bool(persistent) and persistent[-1].lower() in {"1", "yes", "y", "true", "t", "on"}


class TestDailyTimersCatchUp:
    """A once-a-day timer without catch-up skips a day on reboot.

    One has none on purpose: a boot-time run before prices publish fails.
    """

    UNITS = sorted((REPO / "deployment" / "systemd").glob("*.timer"))
    # spot-prices already retries six times across the publishing window.
    NO_CATCHUP_BY_DESIGN = {
        "redhouse-spot-prices.timer",
    }

    def test_daily_timers_are_persistent(self):
        offenders = [
            u.name
            for u in self.UNITS
            if u.name not in self.NO_CATCHUP_BY_DESIGN
            and _daily_schedules(u.read_text(encoding="utf-8"))
            and not _has_catchup(u.read_text(encoding="utf-8"))
        ]
        assert not offenders, f"daily timers with no catch-up: {offenders}"

    def test_the_exemptions_are_still_daily_and_still_bare(self):
        """Stops the exemption list rotting into a silent excuse."""
        for name in self.NO_CATCHUP_BY_DESIGN:
            text = (REPO / "deployment" / "systemd" / name).read_text(encoding="utf-8")
            assert _daily_schedules(text), f"{name} is no longer a daily timer"
            assert not _has_catchup(text), f"{name} gained a catch-up; revisit the exemption"


class TestNoTriggerFiresOnRestart:
    """A deploy restarts timers, and these then fire off schedule:
    OnBootSec and OnStartupSec at once, OnActiveSec at its offset."""

    UNITS = sorted((REPO / "deployment" / "systemd").glob("*.timer"))
    ALLOWED = {"redhouse-temperature.timer"}
    FIRES_ON_RESTART = {"OnBootSec", "OnStartupSec", "OnActiveSec"}

    def test_units_exist(self):
        assert self.UNITS

    def test_only_temperature_has_one(self):
        offenders = [
            u.name
            for u in self.UNITS
            if u.name not in self.ALLOWED
            and self.FIRES_ON_RESTART & _directives(u.read_text(encoding="utf-8"))
        ]
        assert not offenders, f"restart-firing trigger reintroduced: {offenders}"

    def test_temperature_still_has_it(self):
        """OnBootSec is its only trigger that fires without an earlier run."""
        text = (REPO / "deployment" / "systemd" / "redhouse-temperature.timer").read_text(
            encoding="utf-8"
        )
        keys = _directives(text)
        assert "OnBootSec" in keys
        assert "OnUnitActiveSec" in keys
        assert "OnCalendar" not in keys


class TestEveryTimerFires:
    """A timer with no trigger that can fire first never runs its job."""

    UNITS = sorted((REPO / "deployment" / "systemd").glob("*.timer"))
    # OnUnitActiveSec and OnUnitInactiveSec need an earlier run first.
    FIRST_TRIGGERS = {"OnCalendar", "OnBootSec", "OnStartupSec", "OnActiveSec"}

    def test_units_exist(self):
        assert self.UNITS

    def test_every_timer_has_a_first_trigger(self):
        offenders = [
            u.name
            for u in self.UNITS
            if not self.FIRST_TRIGGERS & _directives(u.read_text(encoding="utf-8"))
        ]
        assert not offenders, f"timers that never fire: {offenders}"

    def test_a_commented_or_empty_trigger_does_not_count(self):
        text = "#OnBootSec=1min\n; OnCalendar=daily\nOnCalendar=\nOnUnitActiveSec=1min\n"
        assert not self.FIRST_TRIGGERS & _directives(text)

    def test_spaced_directives_are_parsed(self):
        assert "OnBootSec" in _directives("  OnBootSec = 5min\n")
        assert _has_catchup("Persistent = yes\n")
        assert _daily_schedules(" OnCalendar = *-*-* 16:06:00\n") == ["*-*-* 16:06:00"]

    def test_order_is_kept(self):
        assert "OnCalendar" not in _directives("OnCalendar=daily\nOnCalendar=\n")
        assert not set(TRIGGER_KEYS) & _directives("OnCalendar=daily\nOnBootSec=\n")
        assert "OnBootSec" in _directives("OnCalendar=\nOnBootSec=1min\n")
        assert not _has_catchup("Persistent=true\nPersistent=false\n")

    def test_short_daily_forms_are_daily(self):
        for form in ("daily", "16:06", "*-*-* 16:06", "*-*-* 16:06:00"):
            assert _daily_schedules(f"OnCalendar={form}\n") == [form], form
        assert _daily_schedules("OnCalendar=*:14/15\n") == []


def _list(text: str, name: str) -> list:
    match = re.search(rf"^{name}=\((.*?)^\)", text, re.S | re.M)
    assert match, f"{name} not found"
    return re.findall(r'"([^"]+)"', match.group(1))


class TestTimersStartNothing:
    """A dependency on the service starts it whenever the timer starts,
    and every deploy restarts the timers. A timer finds its same-named
    service without one."""

    UNITS = sorted((REPO / "deployment" / "systemd").glob("*.timer"))
    STARTS_UNITS = {"Requires", "Wants", "BindsTo", "Requisite", "PartOf", "Upholds"}

    def test_no_timer_depends_on_a_unit(self):
        offenders = {
            u.name: sorted(self.STARTS_UNITS & _directives(u.read_text(encoding="utf-8")))
            for u in self.UNITS
        }
        assert not {k: v for k, v in offenders.items() if v}

    def test_every_timer_has_a_same_named_service(self):
        for unit in self.UNITS:
            assert unit.with_suffix(".service").is_file(), unit.name
            assert "Unit" not in _directives(unit.read_text(encoding="utf-8")), unit.name

    def test_the_exit_trap_starts_only_stopped_timers(self):
        text = PRODUCTION_DEPLOY.read_text(encoding="utf-8")
        match = re.search(r"^restore_timers\(\) \{(.*?)^\}", text, re.S | re.M)
        assert match, "restore_timers not found"
        assert 'if ! systemctl is-active -q "$timer"; then' in match.group(1)

    def test_restart_exemptions_agree(self):
        """The deploy check exempts exactly the timers allowed to fire on restart."""
        allowed = {Path(n).stem for n in TestNoTriggerFiresOnRestart.ALLOWED}
        assert set(_list(PRODUCTION_DEPLOY.read_text(encoding="utf-8"), "FIRES_ON_RESTART")) == (
            allowed
        )


class TestEveryTimerIsDeployed:
    """A timer missing from a list is installed but never started."""

    NAMES = sorted(p.stem for p in (REPO / "deployment" / "systemd").glob("*.timer"))

    def test_production_deploy_lists_every_timer(self):
        assert sorted(_list(PRODUCTION_DEPLOY.read_text(encoding="utf-8"), "TIMERS")) == self.NAMES

    def test_install_lists_every_timer(self):
        text = (REPO / "deployment" / "deploy_install.sh").read_text(encoding="utf-8")
        assert sorted(_list(text, "TIMERS")) == self.NAMES

    def test_staging_lists_every_timer(self):
        text = (REPO / "deployment" / "staging_timers.sh").read_text(encoding="utf-8")
        staged = sorted(f"redhouse-{name}" for name in _list(text, "TIMERS"))
        assert staged == self.NAMES


class TestLongRunningServices:
    """A service with no timer is a boot unit or runs all the time."""

    UNITS = REPO / "deployment" / "systemd"
    TEXT = PRODUCTION_DEPLOY.read_text(encoding="utf-8")

    def test_every_service_without_a_timer_is_listed_once(self):
        lone = sorted(
            p.stem for p in self.UNITS.glob("*.service") if not p.with_suffix(".timer").exists()
        )
        listed = sorted(_list(self.TEXT, "LONG_RUNNING") + _list(self.TEXT, "BOOT_UNITS"))
        assert lone == listed

    def test_the_health_check_watches_the_same_services(self):
        from src.monitoring import health_check

        assert health_check.LONG_RUNNING_SERVICES == _list(self.TEXT, "LONG_RUNNING")

    def test_each_one_restarts_itself(self):
        for name in _list(self.TEXT, "LONG_RUNNING"):
            text = (self.UNITS / f"{name}.service").read_text(encoding="utf-8")
            assert _values(text, "Type") == ["simple"], name
            assert _values(text, "Restart") == ["always"], name
            # Without a start limit a taken port restarts it forever, never "failed"
            assert _values(text, "StartLimitBurst") and _values(text, "StartLimitIntervalSec"), name

    def test_the_start_limit_is_cleared_right_before_the_restart(self):
        """A restart does not clear it, so a quick redeploy after a failure stopped there."""
        reset = self.TEXT.index('systemctl reset-failed "$service.service"')
        restart = self.TEXT.index('systemctl restart "$service.service"')
        # The next line: nothing in between can fail first
        assert reset < restart and self.TEXT[reset:restart].count("\n") == 1

    def test_a_deploy_restarts_only_what_was_cut_over(self):
        """Enabled, not running: a deploy meant to fix a failing one must not disable it."""
        assert 'if systemctl is-enabled -q "$service.service"; then' in self.TEXT
        assert 'if service_should_run "$service"; then' in self.TEXT
        assert self.TEXT.index("MIGRATED_SERVICES=") < self.TEXT.index(
            'git merge --ff-only "$DEPLOY_SHA"'
        )
        assert "verify_long_running || STATES_OK=false" in self.TEXT

    def test_a_fresh_install_starts_the_receiver(self):
        text = (REPO / "deployment" / "deploy_install.sh").read_text(encoding="utf-8")
        assert "systemctl restart redhouse-shelly-ht.service" in text

    def test_staging_never_gets_the_receiver(self):
        """The sensors report to one port, which production's receiver holds."""
        text = (REPO / "deployment" / "generate_staging_systemd.sh").read_text(encoding="utf-8")
        assert 'if [ "$filename" = "redhouse-shelly-ht.service" ]; then\n        continue' in text


class TestDeployGates:
    """The order of the gates matters: each must act before any change."""

    TEXT = PRODUCTION_DEPLOY.read_text(encoding="utf-8")

    def _at(self, needle: str) -> int:
        index = self.TEXT.find(needle)
        assert index >= 0, needle
        return index

    @pytest.mark.skipif(BASH is None, reason="bash not available")
    def test_gate_and_verification_execute(self):
        """Runs both functions from the script itself against stubs."""
        result = subprocess.run(
            [BASH, str(REPO / "tests" / "shell" / "deploy_gates.sh"), str(PRODUCTION_DEPLOY)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        assert "FAIL" not in result.stdout

    def test_one_pinned_commit_is_gated_run_and_merged(self):
        pin = self._at(
            'DEPLOY_SHA="${REDHOUSE_DEPLOY_SHA:-$(sudo -u pi git rev-parse origin/main)}"'
        )
        gate = self._at('elif ! ci_gate "$DEPLOY_SHA"; then')
        reexec = self._at('git show "$DEPLOY_SHA:deployment/deploy_production.sh"')
        merge = self._at('git merge --ff-only "$DEPLOY_SHA"')
        assert pin < gate < reexec < merge
        assert 'REDHOUSE_DEPLOY_SHA="$DEPLOY_SHA"' in self.TEXT

    def test_the_env_is_checked_against_the_pinned_commit_before_any_stop(self):
        check = self._at('git show "$DEPLOY_SHA:scripts/validate_env.py"')
        assert self._at('git show "$DEPLOY_SHA:deployment/deploy_production.sh"') < check
        assert check < self._at("    wait_for_window\n")
        assert check < self._at('systemctl stop "$timer"')
        # Isolated, as the copy runs from /tmp; checked later when no venv yet
        assert '"$VENV_DIR/bin/python" -I "$ENV_CHECK"' in self.TEXT
        assert self._at('if [ "$ENV_CHECKED" != true ]') > self._at(
            "install --quiet -r requirements.txt"
        )

    def test_a_staging_deploy_checks_its_env(self):
        text = (REPO / "deployment" / "deploy_staging.sh").read_text(encoding="utf-8")
        check = text.index('-I scripts/validate_env.py "$DEPLOY_DIR/.env"')
        assert text.index('git reset --hard "origin/$BRANCH"') < check

    def test_unverified_code_never_runs_before_the_gate(self):
        gate = self._at('elif ! ci_gate "$DEPLOY_SHA"; then')
        assert gate < self._at('exec bash "$FRESH_SCRIPT" "$@"')
        assert gate < self._at("    wait_for_window\n")
        assert gate < self._at('systemctl stop "$timer"')

    def test_the_checker_is_not_the_commit_it_judges(self):
        """A commit that breaks ci_status.py must not pass its own gate."""
        assert 'git show "HEAD:deployment/ci_status.py"' in self.TEXT
        assert '"$1:deployment/ci_status.py"' not in self.TEXT

    def test_override_is_loud(self):
        assert "--skip-ci-check)" in self.TEXT
        assert "CI CHECK SKIPPED" in self.TEXT

    def test_reexec_cannot_loop(self):
        assert '[ -z "${REDHOUSE_DEPLOY_REEXEC:-}" ]; then' in self.TEXT
        assert 'REDHOUSE_DEPLOY_REEXEC="$FRESH_SCRIPT" REDHOUSE_DEPLOY_SHA=' in self.TEXT

    def test_verification_fails_the_deploy(self):
        verify = self._at("verify_timer_states || STATES_OK=false")
        assert verify > self._at('systemctl restart "$timer.timer"')
        assert (
            'echo "[FAIL] Deploy finished with timers or boot units in the wrong state"'
            in self.TEXT
        )


STAGING_TIMERS = REPO / "deployment" / "staging_timers.sh"
GENERATOR = REPO / "deployment" / "generate_staging_systemd.sh"
OUTDOOR_UNIT = REPO / "deployment" / "systemd" / "redhouse-airvisual-outdoor.service"
OUTDOOR = "redhouse-airvisual-outdoor"
OUTDOOR_STAGING = "redhouse-staging-airvisual-outdoor"


def _shell_function(script: Path, name: str) -> str:
    """The text of a shell function, taken verbatim from the script."""
    match = re.search(rf"^{name}\(\) \{{.*?^\}}\n", script.read_text(encoding="utf-8"), re.S | re.M)
    assert match, f"{name} not found in {script.name}"
    return match.group(0)


def _bash(script: str, **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(
        [BASH, "-c", script], capture_output=True, text=True, timeout=60, **kwargs
    )


@pytest.mark.skipif(BASH is None, reason="bash not available")
class TestOutdoorLoggerService:
    """The Outdoor logger is long running, in both environments, one at a time."""

    def test_production_deploy_lists_it_as_long_running(self):
        text = PRODUCTION_DEPLOY.read_text(encoding="utf-8")
        assert OUTDOOR in _list(text, "LONG_RUNNING")
        assert OUTDOOR in _list(text, "HAS_STAGING_TWIN")

    def test_a_fresh_install_installs_the_unit_but_never_enables_or_starts_it(self):
        text = INSTALL.read_text(encoding="utf-8")
        assert "cp deployment/systemd/*.service /etc/systemd/system/" in text
        assert OUTDOOR not in text.replace(f"# {OUTDOOR}.service is installed", "")
        assert not re.search(r"systemctl (enable|start|restart)[^\n]*airvisual", text)

    def test_the_production_unit_conflicts_with_the_staging_unit(self):
        text = OUTDOOR_UNIT.read_text(encoding="utf-8")
        assert _values(text, "Conflicts") == [f"{OUTDOOR_STAGING}.service"]
        assert f"{OUTDOOR_STAGING}.service" in _values(text, "After")

    def _generated(self, source: Path, tmp_path: Path) -> str:
        """The production file after the generator's own sed commands."""
        text = GENERATOR.read_text(encoding="utf-8")
        block = re.search(r"    sed \\\n(.*?)\"\$src_file\"", text, re.DOTALL)
        assert block, "generator sed block not found"
        exprs = " ".join(f"-e '{e}'" for e in re.findall(r"-e '([^']+)'", block.group(1)))
        target = tmp_path / source.name
        target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        script = f"sed -i {exprs} '{target.as_posix()}'"
        twin = re.search(
            r"    if \[ \"\$staging_name\" = \"[^\"]+\" \]; then\n        sed -i \\\n(.*?)\"/etc",
            text,
            re.DOTALL,
        )
        assert twin, "generator twin sed block not found"
        if source == OUTDOOR_UNIT:
            twin_exprs = " ".join(f"-e '{e}'" for e in re.findall(r"-e '([^']+)'", twin.group(1)))
            script += f"; sed -i {twin_exprs} '{target.as_posix()}'"
        result = _bash(script)
        assert result.returncode == 0, result.stderr
        return target.read_text(encoding="utf-8")

    def test_the_generator_makes_a_staging_unit_that_conflicts_with_production(self, tmp_path):
        text = self._generated(OUTDOOR_UNIT, tmp_path)
        assert _values(text, "Conflicts") == [f"{OUTDOOR}.service"]
        # Conflicts= does not order, so each unit starts after the other's stop
        assert f"{OUTDOOR}.service" in _values(text, "After")
        assert f"{OUTDOOR_STAGING}.service" not in _values(text, "After")
        assert _values(text, "ExecStart")[0].startswith("/opt/redhouse-staging/venv/bin/python ")
        assert _values(text, "SyslogIdentifier") == [OUTDOOR_STAGING]
        assert _values(text, "Description") == ["RedHouse Staging AirVisual Outdoor Logger"]

    def test_the_generator_names_the_staging_unit_it_rewrites(self):
        text = GENERATOR.read_text(encoding="utf-8")
        assert f'"$staging_name" = "{OUTDOOR_STAGING}.service"' in text

    def test_the_generator_still_skips_only_the_shelly_receiver(self):
        text = GENERATOR.read_text(encoding="utf-8")
        skipped = re.findall(r'"\$filename" = "([^"]+)"', text)
        assert skipped == ["redhouse-shelly-ht.service", "redhouse-airvisual-pro.service"]

    def test_the_generator_leaves_the_shared_dir_alone(self, tmp_path):
        """The path sits outside /opt/redhouse, so both loggers share one folder."""
        config = REPO / "config" / "config.yaml"
        before = re.search(r"^  shared_dir: (\S+)$", config.read_text(encoding="utf-8"), re.M)
        assert before and before.group(1).startswith("/var/lib/redhouse-shared/")
        after = re.search(r"^  shared_dir: (\S+)$", self._generated(config, tmp_path), re.M)
        assert after and after.group(1) == before.group(1)

    @pytest.mark.parametrize("script", [PRODUCTION_DEPLOY, STAGING_DEPLOY])
    def test_both_deploys_create_the_shared_dir_from_config_yaml(self, script, tmp_path):
        fake_python = tmp_path / "bin" / "python"
        fake_python.parent.mkdir()
        fake_python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
        fake_python.chmod(0o755)
        recorded = tmp_path / "install.txt"
        result = _bash(
            'sudo() { shift 2; "$@"; }\n'
            f"install() {{ echo \"$@\" > '{recorded}'; }}\n"
            f"VENV_DIR='{tmp_path}'\nDEPLOY_DIR='{REPO}'\n"
            + _shell_function(script, "create_shared_dir")
            + "create_shared_dir\n"
        )
        assert result.returncode == 0, result.stderr
        shared = re.search(
            r"^  shared_dir: (\S+)$", (REPO / "config" / "config.yaml").read_text(), re.M
        )
        assert recorded.read_text(encoding="utf-8").strip() == f"-d -o pi -g pi {shared.group(1)}"

    @pytest.mark.parametrize("script", [PRODUCTION_DEPLOY, STAGING_DEPLOY])
    def test_a_relative_shared_dir_stops_the_deploy(self, script, tmp_path):
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "config.yaml").write_text(
            "air_quality:\n  shared_dir: relative/dir\n", encoding="utf-8"
        )
        fake_python = tmp_path / "bin" / "python"
        fake_python.parent.mkdir()
        fake_python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
        fake_python.chmod(0o755)
        result = _bash(
            'sudo() { shift 2; "$@"; }\n'
            "install() { echo INSTALLED; }\n"
            f"VENV_DIR='{tmp_path}'\nDEPLOY_DIR='{tmp_path}'\n"
            + _shell_function(script, "create_shared_dir")
            + "create_shared_dir\n"
        )
        assert result.returncode == 1
        assert "not absolute" in result.stdout and "INSTALLED" not in result.stdout

    def test_production_creates_the_shared_dir_after_the_venv_exists(self):
        text = PRODUCTION_DEPLOY.read_text(encoding="utf-8")
        assert text.index("-r requirements.txt") < text.index("\ncreate_shared_dir\n")

    def test_production_retires_the_staging_twin_only_when_it_starts_the_service(self):
        text = PRODUCTION_DEPLOY.read_text(encoding="utf-8")
        start = text.index(
            '    if service_should_run "$service"; then\n        retire_staging_twin'
        )
        retire = text.index('retire_staging_twin "$service"', start)
        restart = text.index('systemctl restart "$service.service"', start)
        skipped = text.index("    else\n", start)
        assert retire < restart < skipped

    def test_retiring_stops_and_disables_the_staging_unit_of_a_service_with_a_twin(self):
        script = PRODUCTION_DEPLOY
        result = _bash(
            'systemctl() { echo "systemctl $*"; }\n'
            'HAS_STAGING_TWIN=("redhouse-airvisual-outdoor")\n'
            + _shell_function(script, "retire_staging_twin")
            + "retire_staging_twin redhouse-airvisual-outdoor\n"
            "echo ---\n"
            "retire_staging_twin redhouse-shelly-ht\n"
        )
        assert result.returncode == 0, result.stderr
        before, after = result.stdout.split("---")
        assert f"systemctl stop {OUTDOOR_STAGING}.service" in before
        assert f"systemctl disable {OUTDOOR_STAGING}.service" in before
        assert before.index("stop") < before.index("disable")
        assert "systemctl" not in after

    def test_a_deploy_leaves_a_new_logger_disabled(self):
        """The service is in LONG_RUNNING, so only an enabled one runs after a deploy."""
        text = PRODUCTION_DEPLOY.read_text(encoding="utf-8")
        assert 'systemctl is-enabled -q "$service.service"' in text
        assert "  [SKIP] $service.service (not migrated, left stopped and disabled)" in text


@pytest.mark.skipif(BASH is None, reason="bash not available")
class TestStagingLoggerControl:
    """staging_timers.sh starts the staging logger only while production's is idle."""

    def _start(self, production_state: str) -> subprocess.CompletedProcess:
        """start_service with a stub systemctl; production_state is a word list:
        enabled, active."""
        return _bash(
            "systemctl() {\n"
            '    case "$1 $2 $3" in\n'
            '        "is-enabled -q redhouse-airvisual-outdoor.service")'
            f' case " {production_state} " in *" enabled "*) return 0;; *) return 1;; esac ;;\n'
            '        "is-active -q redhouse-airvisual-outdoor.service")'
            f' case " {production_state} " in *" active "*) return 0;; *) return 1;; esac ;;\n'
            '        *) echo "systemctl $*" ;;\n'
            "    esac\n}\n"
            + _shell_function(STAGING_TIMERS, "production_twin_runs")
            + _shell_function(STAGING_TIMERS, "start_service")
            + "start_service airvisual-outdoor\n"
        )

    @pytest.mark.parametrize("state", ["enabled", "active", "enabled active"])
    def test_start_is_refused_while_production_is_enabled_or_running(self, state):
        result = self._start(state)
        assert result.returncode == 1
        assert "systemctl start" not in result.stdout
        assert "enabled or running in production" in result.stdout

    def test_start_runs_the_staging_unit_when_production_is_idle(self):
        result = self._start("none")
        assert result.returncode == 0, result.stdout
        assert f"systemctl start {OUTDOOR_STAGING}.service" in result.stdout

    def test_the_logger_is_started_by_name_and_never_by_start_all(self):
        text = STAGING_TIMERS.read_text(encoding="utf-8")
        assert _list(text, "SERVICES") == ["airvisual-outdoor"]
        start = re.search(r"^    start\)\n(.*?)^        ;;", text, re.S | re.M)
        assert start, "start branch not found"
        unnamed = start.group(1).split("        else\n", 1)[1]
        assert "SERVICES" not in unnamed and "start_service" not in unnamed

    def test_the_logger_is_not_a_timer(self):
        text = STAGING_TIMERS.read_text(encoding="utf-8")
        assert "airvisual-outdoor" not in _list(text, "TIMERS")


@pytest.mark.skipif(BASH is None, reason="bash not available")
class TestStagingDeployKeepsTheLogger:
    TEXT = STAGING_DEPLOY.read_text(encoding="utf-8")

    def test_a_running_logger_is_stopped_before_the_code_changes(self):
        stop = self.TEXT.index('systemctl stop "redhouse-staging-$service.service"')
        assert stop < self.TEXT.index('git reset --hard "origin/$BRANCH"')
        assert "airvisual-outdoor" in self.TEXT[: self.TEXT.index("trap restore_timers EXIT")]

    def test_it_is_started_again_through_the_guarded_start(self):
        result = _bash(
            "RUNNING_TIMERS=''\nRUNNING_SERVICES=' airvisual-outdoor'\nDEPLOY_DIR=/stage\nDEPLOY_OK=true\n"
            'bash() { echo "bash $*"; return 1; }\n'
            + _shell_function(STAGING_DEPLOY, "restore_timers")
            + "restore_timers\n"
        )
        assert result.returncode == 0, result.stderr
        assert "bash /stage/deployment/staging_timers.sh start airvisual-outdoor" in result.stdout
        assert "staging airvisual-outdoor stays stopped" in result.stdout

    def test_it_stays_stopped_when_the_deploy_did_not_finish(self):
        result = _bash(
            "RUNNING_TIMERS=' redhouse-staging-weather.timer'\nRUNNING_SERVICES=' airvisual-outdoor'\n"
            "DEPLOY_DIR=/stage\nDEPLOY_OK=false\n"
            'bash() { echo "bash $*"; }\nsystemctl() { echo "systemctl $*"; }\n'
            + _shell_function(STAGING_DEPLOY, "restore_timers")
            + "restore_timers\n"
        )
        assert "systemctl start redhouse-staging-weather.timer" in result.stdout
        assert "bash " not in result.stdout.replace("bash $", "")
        assert "airvisual-outdoor stays stopped: the deploy did not finish" in result.stdout

    def test_the_deploy_is_marked_finished_only_at_the_end(self):
        text = STAGING_DEPLOY.read_text(encoding="utf-8")
        assert text.count("DEPLOY_OK=true") == 1
        assert text.index("DEPLOY_OK=false") < text.index("trap restore_timers EXIT")
        assert text.index("copy_production_to_staging.py") < text.index("DEPLOY_OK=true")

    def test_nothing_is_started_when_nothing_ran_before(self):
        result = _bash(
            "RUNNING_TIMERS=''\nRUNNING_SERVICES=''\n"
            'bash() { echo "bash $*"; }\nsystemctl() { echo "systemctl $*"; }\n'
            + _shell_function(STAGING_DEPLOY, "restore_timers")
            + "restore_timers\n"
        )
        assert result.stdout == ""

    def test_a_failed_validation_leaves_the_logger_stopped_too(self):
        assert self.TEXT.count('    RUNNING_SERVICES=""\n    exit 1') == 3

    def test_failed_unit_tests_leave_the_logger_stopped_but_the_timers_restart(self):
        block = re.search(r'echo "\[FAIL\] Tests failed.*?exit 1', self.TEXT, re.DOTALL)
        assert block
        assert 'RUNNING_SERVICES=""' in block.group(0)
        assert 'RUNNING_TIMERS=""' not in block.group(0)


@pytest.mark.skipif(BASH is None, reason="bash not available")
class TestStartAllLeavesTheOutdoorLogger:
    TEXT = PRODUCTION_DEPLOY.read_text(encoding="utf-8")

    def _should_run(self, service: str, start_all: str, migrated: str) -> int:
        manual = re.search(r"^MANUAL_START_SERVICES=.*$", self.TEXT, re.M)
        assert manual
        script = (
            f"START_ALL={start_all}\nMIGRATED_SERVICES='{migrated}'\n{manual.group(0)}\n"
            + _shell_function(PRODUCTION_DEPLOY, "service_should_run")
            + f"service_should_run {service}\n"
        )
        return _bash(script).returncode

    def test_start_all_starts_the_other_long_running_services(self):
        assert self._should_run("redhouse-shelly-ht", "true", "") == 0

    def test_start_all_does_not_start_the_outdoor_logger(self):
        assert self._should_run(OUTDOOR, "true", "") == 1

    def test_an_enabled_outdoor_logger_still_restarts_with_or_without_start_all(self):
        assert self._should_run(OUTDOOR, "false", f" {OUTDOOR} ") == 0
        assert self._should_run(OUTDOOR, "true", f" {OUTDOOR} ") == 0

    def test_without_start_all_only_the_enabled_ones_run(self):
        assert self._should_run("redhouse-shelly-ht", "false", "") == 1

    def test_the_usage_text_says_so(self):
        assert "except the Outdoor" in self.TEXT.split("# --- Parse arguments ---")[1]


PRO = "redhouse-airvisual-pro"
PRO_UNIT = REPO / "deployment" / "systemd" / f"{PRO}.service"


@pytest.mark.skipif(BASH is None, reason="bash not available")
class TestProLoggerService:
    """The Pro logger is long running, in production only, and enabled by hand."""

    def test_production_deploy_lists_it_as_long_running_without_a_staging_twin(self):
        text = PRODUCTION_DEPLOY.read_text(encoding="utf-8")
        assert PRO in _list(text, "LONG_RUNNING")
        assert PRO not in _list(text, "HAS_STAGING_TWIN")

    def test_start_all_does_not_start_it_but_an_enabled_one_restarts(self):
        helper = TestStartAllLeavesTheOutdoorLogger()
        assert helper._should_run(PRO, "true", "") == 1
        assert helper._should_run(PRO, "false", f" {PRO} ") == 0

    def test_a_fresh_install_does_not_enable_or_start_it(self):
        text = INSTALL.read_text(encoding="utf-8")
        assert not re.search(rf"systemctl (enable|start|restart)[^\n]*{PRO}", text)

    def test_the_unit_runs_the_module_as_pi_from_the_repository(self):
        text = PRO_UNIT.read_text(encoding="utf-8")
        assert _values(text, "ExecStart") == [
            "/opt/redhouse/venv/bin/python -m src.data_collection.airvisual_pro"
        ]
        assert _values(text, "User") == ["pi"]
        assert _values(text, "EnvironmentFile") == ["/opt/redhouse/.env"]
        assert _values(text, "Restart") == ["always"]
        assert _values(text, "SyslogIdentifier") == [PRO]

    def test_the_generator_makes_no_staging_unit_of_it(self):
        text = GENERATOR.read_text(encoding="utf-8")
        assert f'"$filename" = "{PRO}.service"' in text

    def test_the_unit_has_no_conflict_with_a_staging_unit(self):
        """Two Samba readers are harmless."""
        assert _values(PRO_UNIT.read_text(encoding="utf-8"), "Conflicts") == []
