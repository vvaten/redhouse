#!/usr/bin/env python
"""
Execute daily heating program - wrapper script for cron/systemd.

This script executes today's heating program by:
- Loading the program JSON
- Executing pending commands
- Marking commands as executed
- Writing actual execution to InfluxDB

Usage:
    python execute_heating_program_v2.py [OPTIONS]

Options:
    --date DATE         Execute program for specific date (YYYY-MM-DD, default: today)
    --base-dir PATH     Base directory for program files (default: current dir)
    --dry-run           Log commands but don't execute
    --verbose           Enable verbose logging
    --force             Force execution of old commands (ignore max delay)
    --pre-pulse         Only pulse EVU before an ON due within a minute

Examples:
    # Normal operation (run every 15 minutes via cron)
    python execute_heating_program_v2.py

    # Dry run (test without executing)
    python execute_heating_program_v2.py --dry-run

    # Execute specific date
    python execute_heating_program_v2.py --date 2025-01-15

    # Verbose logging
    python execute_heating_program_v2.py --verbose

    # Pre-pulse (run 30 s before each quarter)
    python execute_heating_program_v2.py --pre-pulse
"""

import argparse
import datetime
import sys
from pathlib import Path

from src.common.control_lock import ControlLockTimeout, control_lock
from src.common.local_time import HELSINKI, helsinki_date
from src.common.logger import setup_logger
from src.control.load_overrides import active_override, ended_override
from src.control.pre_pulse import run_pre_pulse
from src.control.program_executor import HeatingProgramExecutor
from src.control.program_fallback import load_valid_program
from src.control.program_shape import PUMP_LOAD, program_is_well_formed
from src.monitoring.program_check import program_path

logger = setup_logger(__name__)

# Covers another executor run still in its EVU pulse or a slow write
LOCK_TIMEOUT_S = 120
# A pre-pulse that starts after its ON quarter began has nothing to do
PRE_PULSE_LOCK_TIMEOUT_S = 25
OVERRIDES = Path(__file__).resolve().parent / "data" / "load_overrides.json"
# The reason of the command that hands the pump back after a guard hold
HOLD_OVER_REASON = "guard_hold_over"


def parse_args():
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        description="Execute daily heating program",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__,
    )

    parser.add_argument(
        "--date",
        type=str,
        help="Execute program for specific date (YYYY-MM-DD, default: today)",
    )

    parser.add_argument(
        "--base-dir",
        type=str,
        default=".",
        help="Base directory for program files (default: current directory)",
    )

    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Log commands but don't execute",
    )

    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable verbose logging",
    )

    parser.add_argument(
        "--force",
        action="store_true",
        help="Force execution of old commands (ignore max delay)",
    )

    parser.add_argument(
        "--pre-pulse",
        action="store_true",
        help="Only pulse EVU before an ON due within a minute, if a pulse is due",
    )

    args = parser.parse_args()
    if args.pre_pulse and (args.date or args.force):
        parser.error("--pre-pulse runs on now's programs, without --date or --force")
    return args


def _load_program_with_error_handling(executor, program_date: str, base_dir: str):
    """Load program and provide helpful error messages on failure."""
    try:
        return executor.load_program(program_date=program_date, base_dir=base_dir)
    except FileNotFoundError as e:
        logger.error(f"Program file not found: {e}")
        print(f"\nERROR: Program file not found for {program_date}", file=sys.stderr)
        print(f"Expected location: {base_dir}/{program_date[:7]}/", file=sys.stderr)
        print("\nHave you generated the program? Run:", file=sys.stderr)
        print("  python generate_heating_program_v2.py", file=sys.stderr)
        return None


def _load_previous_program(program_date: str, base_dir: str):
    """Load the program of the day before, or None if it is missing or unusable."""
    previous_date = datetime.date.fromisoformat(program_date) - datetime.timedelta(days=1)
    program = load_valid_program(program_path(previous_date, base_dir))
    if program is None:
        logger.warning(f"Program for {previous_date} is not usable")
    return program


def _handle_day_transition_if_needed(executor, program, previous_program):
    """Handle day transition if in the first 15 minutes of the day."""
    now = datetime.datetime.now(HELSINKI)
    if now.hour == 0 and now.minute < 15 and previous_program is not None:
        program = executor.handle_day_transition(program, previous_program)
        logger.info("Day transition handled")
    return program


def _restore_after_override(executor, programs: list, now: int) -> None:
    """Hand the pump back after a guard hold: while it still has the hold's
    command, apply the program's due state, or the state before the hold."""
    hold = ended_override(OVERRIDES, PUMP_LOAD, now)
    if hold is None:
        return
    pump = executor.load_controller.pump_controller
    if pump.last_command != hold.command:
        return
    due = executor.due_pump_entry([p for p in programs if p is not None], now)
    if due is not None:
        command, scheduled = due["command"], due["timestamp"]
    elif hold.restore_to is not None:
        command, scheduled = hold.restore_to, now
    else:
        return
    if command == pump.last_command:
        return
    logger.warning(f"Guard hold over: applying {command}")
    result = pump.execute_command(command, scheduled, now)
    if not result["success"]:
        logger.error(f"Could not apply {command} after the hold: {result['error']}")
        return
    executor.record_pump_command(programs, command, result, HOLD_OVER_REASON, due)


def _print_execution_summary(summary: dict, program_date: str, dry_run: bool):
    """Print execution summary with statistics and next execution time."""
    print("\n" + "=" * 60)
    print(f"Execution Summary for {program_date}")
    print("=" * 60)
    print(f"Executed: {summary['executed_count']} commands")
    print(f"Skipped:  {summary['skipped_count']} commands (delay too large)")
    print(f"Failed:   {summary['failed_count']} commands")

    if summary["next_execution_time"]:
        next_time = datetime.datetime.fromtimestamp(summary["next_execution_time"], HELSINKI)
        time_until = summary["next_execution_time"] - int(datetime.datetime.now().timestamp())
        print(f"\nNext execution: {next_time.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"Time until next: {time_until // 60} minutes")
    else:
        print("\nNo more commands scheduled for today")

    print("=" * 60)

    if dry_run:
        print("\nDRY-RUN MODE: No commands were actually executed")


def main():
    """Main entry point."""
    args = parse_args()

    if args.verbose:
        logger.setLevel("DEBUG")

    logger.info("=" * 60)
    logger.info("Starting heating program execution")
    logger.info("=" * 60)

    try:
        if args.pre_pulse:
            with control_lock(PRE_PULSE_LOCK_TIMEOUT_S):
                return _run_pre_pulse(args)
        with control_lock(LOCK_TIMEOUT_S):
            return _run(args)
    except ControlLockTimeout as e:
        if args.pre_pulse:
            # The ON still pulses by itself, so a skipped pre-pulse is no failure
            logger.warning(f"Pre-pulse skipped, the control lock is taken: {e}")
            return 0
        logger.error(f"Not run, the control lock is taken: {e}")
        return 1
    except OSError as e:
        logger.error(f"Not run, cannot open the control lock: {e}")
        return 1


def _run_pre_pulse(args) -> int:
    """Pulse EVU before the pump's next ON, under the control lock. The
    programs of today and tomorrow cover an ON at midnight."""
    try:
        executor = HeatingProgramExecutor(dry_run=args.dry_run)
        today = helsinki_date()
        programs = [
            load_valid_program(program_path(today + datetime.timedelta(days=d), args.base_dir))
            for d in (0, 1)
        ]
        now = int(datetime.datetime.now().timestamp())
        pump = executor.load_controller.pump_controller

        def held(at: int) -> bool:
            return active_override(OVERRIDES, PUMP_LOAD, at) is not None

        return 1 if run_pre_pulse(pump, programs, now, held) == "failed" else 0
    except Exception as e:
        logger.error(f"Pre-pulse run failed: {e}", exc_info=True)
        return 1


def _run(args) -> int:
    """Execute the program under the control lock."""
    try:
        executor = HeatingProgramExecutor(dry_run=args.dry_run)

        # Determine date
        program_date = args.date if args.date else helsinki_date().isoformat()
        logger.info(
            f"Executing program for {'specified date' if args.date else 'today'}: {program_date}"
        )

        # Load programs. Without one the pump keeps its state, so it still
        # needs its EVU pulse while ON, decided by its own last command.
        previous_program = _load_previous_program(program_date, args.base_dir)
        try:
            program = _load_program_with_error_handling(executor, program_date, args.base_dir)
        except (OSError, ValueError, TypeError) as e:
            logger.error(f"Program for {program_date} is unusable: {e}")
            program = None
        if program is not None and not program_is_well_formed(program):
            logger.error(f"Program for {program_date} is not well formed")
            program = None
        if program is None:
            now = int(datetime.datetime.now().timestamp())
            if args.date is None and active_override(OVERRIDES, PUMP_LOAD, now) is None:
                _restore_after_override(executor, [previous_program], now)
            executor.run_periodic_pulse(now, previous_program=previous_program)
            return 1

        # Handle day transition
        program = _handle_day_transition_if_needed(executor, program, previous_program)

        now = int(datetime.datetime.now().timestamp())
        held = active_override(OVERRIDES, PUMP_LOAD, now)
        if held is not None:
            logger.warning(f"The load guard holds the pump at {held.command} until {held.until}")
            # Safe in a hold: it pulses an ON pump or applies a due ALE or EVU
            executor.run_periodic_pulse(now, program, previous_program)
            return 0

        # Apply force flag
        if args.force:
            executor.MAX_EXECUTION_DELAY = 86400 * 7
            logger.warning("Force mode: Ignoring max execution delay")

        # Execute program
        summary = executor.execute_program(
            program, base_dir=args.base_dir, previous_program=previous_program
        )

        if args.date is None:
            _restore_after_override(executor, [previous_program, program], now)

        # Print summary
        _print_execution_summary(summary, program_date, args.dry_run)

        # Check for failures
        if summary["failed_count"] > 0:
            logger.error(f"{summary['failed_count']} commands failed to execute")
            return 1

        logger.info("Heating program execution completed successfully")
        return 0

    except Exception as e:
        logger.error(f"Failed to execute heating program: {e}", exc_info=True)
        print(f"\nERROR: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
