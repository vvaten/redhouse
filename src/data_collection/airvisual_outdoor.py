#!/usr/bin/env python
"""AirVisual Outdoor logger: polls the IQAir device API and stores every
one-minute reading in InfluxDB.

One instance at a time: it holds the lock in `air_quality.shared_dir` for its
life. The device URL is the secret, so no log line carries it: an error logs
its type and the HTTP status only (the text of an aiohttp error holds the URL).
"""

import argparse
import asyncio
import json
import sys
import time
from collections.abc import Awaitable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from src.common.atomic_json import write_json
from src.common.config import get_config
from src.common.config_validator import ConfigValidator
from src.common.control_lock import ControlLockTimeout, control_lock
from src.common.influx_client import InfluxClient
from src.common.json_logger import JSONDataLogger
from src.common.logger import setup_logger
from src.data_collection import airvisual_schedule as schedule
from src.data_collection.airvisual_alerts import Alerting
from src.data_collection.airvisual_config import (
    LOCK_NAME,
    STATE_NAME,
    validate_air_quality_section,
)
from src.data_collection.airvisual_http import (
    FetchResult,
    make_http_fetch,
    make_newest_reader,
    timedatectl_synced,
)
from src.data_collection.airvisual_readings import (
    ParseError,
    RateHeaders,
    parse_headers,
    parse_response,
    poll_point,
    readings_to_points,
)
from src.data_collection.airvisual_smoke import (
    SmokeStage,
    build_smoke_stage,
    validate_smoke_hold_section,
)
from src.monitoring.alert_mail import is_staging, mailer

logger = setup_logger(__name__, "airvisual_outdoor.log")

JSON_LOG_SOURCE = "airvisual_outdoor"
POLL_CYCLE_S = 120
# A wait is cut into pieces this long, and the wall clock is read after each: the
# Pi has no RTC, so its clock may jump when NTP sets it, but asyncio.sleep does not
MAX_SLEEP_S = 60.0
# A call this much later than its slot (a clock step, a stall) is logged at its real
# time, or the next slot could follow it within seconds
LATE_SLOT_S = 1.0
# The monotonic gap between two call starts of one process, a second under the
# 120 s minimum so that timer jitter never delays a regular slot
MIN_MONO_GAP_S = 119.0
# --once refuses a call the rate rules hold back longer than this
ONCE_TOLERANCE_S = 1.0


@dataclass(frozen=True)
class Io:
    """Everything the loop touches outside itself. The sync ones block and
    run via asyncio.to_thread."""

    fetch: Callable[[], Awaitable[FetchResult]]
    clock: Callable[[], float]
    sleep: Callable[[float], Awaitable[None]]
    write_points: Callable[[list], None]
    json_log: Callable[[dict, dict], None]
    save_state: Callable[[dict], None]
    newest_stored: Callable[[], Optional[float]]
    monotonic: Callable[[], float]
    clock_synced: Callable[[], bool]
    mail: Callable[[str, str], bool]


def loggable_body(body: Any) -> dict:
    """What the JSON log keeps of a reply: `current` and `historical.instant`."""
    kept: dict = {}
    if not isinstance(body, dict):
        return kept
    if "current" in body:
        kept["current"] = body["current"]
    historical = body["historical"] if "historical" in body else None
    if isinstance(historical, dict) and "instant" in historical:
        kept["historical"] = {"instant": historical["instant"]}
    return kept


def classify(result: FetchResult, headers: RateHeaders) -> schedule.Outcome:
    """The rate outcome of a call; a reply that cannot be stored is an error."""
    if result.http_status == 429:
        return schedule.Outcome(schedule.RATE_LIMITED, headers.remaining, headers.retry_after_s)
    if result.error is not None:
        return schedule.Outcome(schedule.ERROR, headers.remaining)
    return schedule.Outcome(schedule.OK, headers.remaining)


class OutdoorLogger(Alerting):
    """The poll loop. Owned by the event loop thread; the blocking calls run
    in worker threads and touch none of its state."""

    def __init__(self, settings: dict, state: dict, io: Io, smoke: Optional[SmokeStage] = None):
        super().__init__(settings, state, io)
        self.smoke = smoke
        # A restart in a hold keeps the day cadence
        self.hold = smoke is not None and smoke.active
        self.newest_minute_s: Optional[float] = None
        self.poll_second = int(settings["poll_second"])
        self._writes: set = set()
        self._last_start_mono: Optional[float] = None
        self._synced = False
        self._warned_unsynced = False

    async def run(self, max_polls: Optional[int] = None, refuse_wait: bool = False) -> int:
        """Poll until `max_polls` calls are done, or for ever. With `refuse_wait`
        the first call does not wait for the clock or the rate rules: the result is 1."""
        await self._seed_newest_stored()
        await self._seed_smoke()
        first = True
        polls = 0
        poll = self._next(unscheduled=True)
        try:
            while True:
                if not self._synced:
                    self._synced = await self._check_synced()
                    if not self._synced:
                        if refuse_wait:
                            logger.error("The clock is not synchronized: no call made")
                            return 1
                        if self._gate_closed_mono is None:
                            self._gate_closed_mono = self.io.monotonic()
                        await self._idle(MAX_SLEEP_S)
                        self._alert_if_gate_closed()
                        continue
                    poll = self._on_synced(first)
                hold_s = max(poll.when - self.io.clock(), self._mono_wait_s())
                if hold_s > 0:
                    if refuse_wait and first and hold_s > ONCE_TOLERANCE_S:
                        logger.error(f"The rate rules hold the next call back for {hold_s:.0f} s")
                        return 1
                    await self._idle(min(hold_s, MAX_SLEEP_S))
                    # A slot that is due now stays; otherwise the clock may have moved
                    if self.io.clock() < poll.when:
                        poll = self._next(unscheduled=first)
                    continue
                await self.poll_once(poll)
                first = False
                polls += 1
                if max_polls is not None and polls >= max_polls:
                    return 0
                poll = self._next(unscheduled=False)
        finally:
            # A SIGTERM skips this: the next reply carries 60 min of readings and rewrites them
            pending = self._background_tasks()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

    def _background_tasks(self) -> list:
        pending = [*self._writes, *([self._mail_task] if self._mail_task else [])]
        if self.smoke is not None:
            pending += list(self.smoke.tasks)
        return pending

    async def _seed_smoke(self) -> None:
        if self.smoke is not None:
            await self.smoke.seed()

    def _on_synced(self, first: bool) -> schedule.Poll:
        """The clock is set: only now can it tell which entries are in the future."""
        logger.info("The clock is synchronized")
        if self.newest_stored_s is None:
            self.started_s = self.io.clock()
        self._drop_future_entries()
        return self._next(unscheduled=first)

    async def _idle(self, seconds: float) -> None:
        await self.io.sleep(seconds)
        # Not while the gate holds: the clock is not trusted, so neither is any age from it
        if self._synced:
            self._drop_future_entries()
            self._alert_if_stale(self.io.clock())

    def _mono_wait_s(self) -> float:
        """How long until the monotonic clock allows the next call: no call
        starts less than MIN_MONO_GAP_S after the last one of this process,
        whatever the wall clock says."""
        if self._last_start_mono is None:
            return 0.0
        return max(0.0, MIN_MONO_GAP_S - (self.io.monotonic() - self._last_start_mono))

    async def _check_synced(self) -> bool:
        """Whether the wall clock is set; a check that fails counts as synced."""
        try:
            synced = await asyncio.to_thread(self.io.clock_synced)
        except Exception as error:
            logger.error(f"Cannot check the clock: {type(error).__name__}: {error}")
            return True
        if not synced and not self._warned_unsynced:
            self._warned_unsynced = True
            logger.warning("The clock is not synchronized: no call until it is")
        return synced

    def _next(self, unscheduled: bool) -> schedule.Poll:
        return schedule.next_poll(
            self.io.clock(),
            self.state,
            self.settings,
            hold=self.hold,
            unscheduled=unscheduled,
            poll_second=self.poll_second,
        )

    def _drop_future_entries(self) -> None:
        self.state, dropped = schedule.drop_future(self.state, self.io.clock())
        if dropped:
            logger.warning(
                f"Dropped {dropped} rate state entries more than an hour ahead of the clock: "
                "it was wrong when they were written"
            )

    async def _seed_newest_stored(self) -> None:
        """The newest stored reading, so the stale rule works across a restart."""
        try:
            newest = await asyncio.to_thread(self.io.newest_stored)
        except Exception as error:
            logger.error(f"Cannot read the newest stored reading: {type(error).__name__}: {error}")
            return
        if newest is not None:
            self.newest_stored_s = newest

    async def poll_once(self, poll: schedule.Poll) -> None:
        # Logged and saved before the call: a stop during it must not lose the call
        self._last_start_mono = self.io.monotonic()
        started_s = self.io.clock()
        logged_s = poll.when if started_s - poll.when <= LATE_SLOT_S else started_s
        self.state = schedule.log_call(self.state, logged_s)
        await self._save_state(fatal=True)
        result = await self.io.fetch()
        ended_s = self.io.clock()
        headers = parse_headers(result.headers)
        outcome = classify(result, headers)
        readings: list = []
        if outcome.kind == schedule.OK:
            try:
                readings = parse_response(result.body)
            except ParseError as error:
                logger.error(f"The IQAir reply was rejected: {error}")
                outcome = schedule.Outcome(schedule.ERROR, headers.remaining)
        elif result.error is not None:
            logger.warning(f"IQAir call failed ({result.error}), HTTP status {result.http_status}")
        fields = self._poll_fields(poll, result, headers, readings, started_s, ended_s)
        points = readings_to_points(readings, self.settings["locations"]) if readings else []
        points.append(poll_point(self.settings["phase_mode"], started_s, fields))
        if readings:
            self._pending_s = readings[-1].ts.timestamp()
        self._store_in_background(result, poll, readings, points)
        if readings:
            self.newest_minute_s = readings[-1].minute.timestamp()
            self._follow_timestamp(readings[-1].ts.timestamp())
        self.state = schedule.record_outcome(self.state, self.settings, outcome, ended_s)
        if schedule.budget_empty(outcome):
            wait_s = self.state["not_before"] - ended_s
            logger.warning(f"No IQAir call left in this window: the next call waits {wait_s:.0f} s")
        await self._save_state()
        self._alert_if_stale(ended_s)
        if self.smoke is not None:
            # After every call, a failed one too: with no new reading the hold goes stale
            self.smoke.evaluate(readings, ended_s)
            self.hold = self.smoke.active

    def _follow_timestamp(self, newest_s: float) -> None:
        if self.settings["phase_mode"] != "timestamp":
            return
        second = schedule.poll_second_after(newest_s, self.settings)
        if second != self.poll_second:
            logger.info(f"The poll second follows the reading timestamps: now :{second:02d}")
            self.poll_second = second

    def _poll_fields(
        self,
        poll: schedule.Poll,
        result: FetchResult,
        headers: RateHeaders,
        readings: list,
        started_s: float,
        ended_s: float,
    ) -> dict:
        fields: dict = {
            "http_status": result.http_status,
            "fetch_ms": result.fetch_ms,
            "poll_second": int(started_s) % POLL_CYCLE_S,
            "slot_error_s": started_s - poll.when,
            "interval_s": poll.interval_s,
            "cadence": schedule.CADENCE_HOLD if self.hold else poll.cadence,
        }
        optional = {
            "rate_limit": headers.limit,
            "rate_remaining": headers.remaining,
            "retry_after_s": headers.retry_after_s,
            "clock_skew_s": None if headers.date_s is None else headers.date_s - ended_s,
        }
        fields.update({name: value for name, value in optional.items() if value is not None})
        if readings:
            newest = readings[-1]
            age_s = started_s - newest.ts.timestamp()
            seen = self.newest_minute_s
            new = [r for r in readings if seen is None or r.minute.timestamp() > seen]
            fields.update(
                n_readings=len(readings),
                n_new=len(new),
                got_new_minute=int(bool(new)),
                newest_age_s=age_s,
                # The reading was out by `age_s`; the next minute's was not yet
                delay_lo_s=age_s - 60.0,
                delay_hi_s=age_s,
            )
        return fields

    def _store_in_background(
        self, result: FetchResult, poll: schedule.Poll, readings: list, points: list
    ) -> None:
        """Store the call off the poll loop: a write may block for minutes."""
        meta = {"http_status": result.http_status, "slot": poll.when}
        kept = loggable_body(result.body)
        newest_s = readings[-1].ts.timestamp() if readings else None
        task = asyncio.ensure_future(self._store(kept, meta, points, newest_s))
        self._writes.add(task)
        task.add_done_callback(self._writes.discard)

    async def _store(self, kept: dict, meta: dict, points: list, newest_s: Optional[float]):
        if kept:
            try:
                await asyncio.to_thread(self.io.json_log, kept, meta)
            except Exception as error:
                logger.error(f"Cannot write the JSON log: {type(error).__name__}: {error}")
        try:
            await asyncio.to_thread(self.io.write_points, points)
            if newest_s is not None and (
                self.newest_stored_s is None or newest_s > self.newest_stored_s
            ):
                self.newest_stored_s = newest_s
        except Exception as error:
            logger.error(f"Cannot write to InfluxDB: {type(error).__name__}: {error}")
        finally:
            if newest_s is not None and self._pending_s == newest_s:
                self._pending_s = None


def load_state(path: Path) -> dict:
    """The rate state; no file is a first start, a file with a key missing is an error."""
    if not path.exists():
        return schedule.initial_state()
    try:
        with open(path) as f:
            return schedule.validate_state(json.load(f))
    except ValueError as error:
        raise ValueError(f"{path}: {error}") from None


def make_influx_writer(config: Any, dry_run: bool) -> Callable[[list], None]:
    bucket = config.influxdb_bucket_air_quality

    def write(points: list) -> None:
        if dry_run:
            logger.info(f"DRY RUN: would write {len(points)} points to {bucket}")
            return
        warning = ConfigValidator.validate_write(
            bucket=bucket,
            fields={"pm25": 0.0},
            strict_mode=ConfigValidator.get_strict_mode(),
        )
        if warning:
            logger.warning(warning)
        influx = InfluxClient(config)
        try:
            influx.write_with_retry(bucket=bucket, org=config.influxdb_org, record=points)
        finally:
            influx.client.close()

    return write


def build_io(config: Any, settings: dict, state_path: Path, dry_run: bool) -> Io:
    json_logger = JSONDataLogger(JSON_LOG_SOURCE)

    def json_log(data: dict, metadata: dict) -> None:
        json_logger.log_data(data, metadata=metadata)
        json_logger.cleanup_old_logs()

    if dry_run:

        def mail(subject: str, body: str) -> bool:
            logger.info(f"DRY RUN: would mail {subject}: {body}")
            return False

    else:
        mail = mailer(config, is_staging(config))
    return Io(
        fetch=make_http_fetch(config.airvisual_outdoor_device_api, int(settings["http_timeout_s"])),
        clock=time.time,
        sleep=asyncio.sleep,
        write_points=make_influx_writer(config, dry_run),
        json_log=json_log,
        save_state=lambda state: write_json(state_path, state),
        newest_stored=make_newest_reader(config),
        monotonic=time.monotonic,
        clock_synced=timedatectl_synced,
        mail=mail,
    )


def parse_arguments(argv: Optional[list]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Log the AirVisual Outdoor from the IQAir API")
    parser.add_argument("--once", action="store_true", help="Make one call and exit")
    parser.add_argument(
        "--dry-run", action="store_true", help="Call the API, but write nothing to InfluxDB"
    )
    return parser.parse_args(argv)


def main(argv: Optional[list] = None) -> int:
    args = parse_arguments(argv)
    config = get_config()
    try:
        settings = validate_air_quality_section(config.air_quality_section)
        smoke_section = validate_smoke_hold_section(config.smoke_hold_section)
    except ValueError as error:
        logger.error(f"Cannot start: {error}")
        return 1
    shared_dir = Path(settings["shared_dir"])
    try:
        with control_lock(timeout_s=0, path=shared_dir / LOCK_NAME):
            # Read under the lock: the other instance may be writing it
            try:
                state = load_state(shared_dir / STATE_NAME)
            except ValueError as error:
                logger.error(f"Cannot start: {error}")
                return 1
            io = build_io(config, settings, shared_dir / STATE_NAME, args.dry_run)
            try:
                smoke = build_smoke_stage(config, smoke_section, settings, args.dry_run, io.mail)
            except ValueError as error:
                logger.error(f"Cannot start: {error}")
                return 1
            logger_loop = OutdoorLogger(settings, state, io, smoke)
            return asyncio.run(logger_loop.run(1 if args.once else None, refuse_wait=args.once))
    except ControlLockTimeout:
        logger.error(f"Another AirVisual Outdoor logger holds {shared_dir / LOCK_NAME}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
