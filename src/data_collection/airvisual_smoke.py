"""The smoke hold of the AirVisual Outdoor logger (design 12 section 6.3).

After every fetch the logger calls `SmokeStage.evaluate`. The stage keeps the
3 h reading buffer, runs the detector and the hold machine, and sends the
decision point and the mails in background tasks, so a slow write never delays
a poll. It never raises: an error is logged and mailed, and the polling goes on.
Only `dry_run` exists: nothing here touches the ventilation.
"""

import asyncio
import datetime
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from influxdb_client import Point

from src.common.atomic_json import write_json
from src.common.config_validator import ConfigValidator
from src.common.influx_client import InfluxClient
from src.common.local_time import HELSINKI
from src.common.logger import setup_logger
from src.control import smoke_detector as detector
from src.control import smoke_hold as hold
from src.data_collection import airvisual_schedule as schedule
from src.data_collection.airvisual_readings import MEASUREMENT

logger = setup_logger(__name__, "airvisual_outdoor.log")

REPO = Path(__file__).resolve().parents[2]
LOAD_ID = "ac_smoke"
MODES = ("off", hold.MODE_DRY_RUN)
SECTION_KEYS = ("mode", "state_file", "min_hold_minutes", "release_minutes", "near_base_ug")
# 180 min of baseline, the 3 min fog lookback, and a margin
BUFFER_MINUTES = 190
# One error mail per 6 h, as the other alerts
ERROR_MAIL_REPEAT_S = 6 * 3600
SUBJECT = "[RedHouse WARNING] Smoke hold: "
DRY_RUN_NOTE = "Dry run: the AC was not touched."


@dataclass(frozen=True)
class SmokeIo:
    """The outside calls of the stage. The sync ones block and run via asyncio.to_thread."""

    write_point: Callable[[Point], None]
    save_hold: Callable[[dict], None]
    mail: Callable[[str, str], bool]
    # The readings of the last BUFFER_MINUTES in InfluxDB, as detector readings
    load_history: Callable[[], list]
    # The newest 3EM relay 0 state; None when there is none
    read_relay_on: Callable[[], Optional[bool]]


def validate_smoke_hold_section(section: dict) -> dict:
    """The section checked; a missing key or an unknown mode raises ValueError."""
    for key in SECTION_KEYS:
        if key not in section:
            raise ValueError(f"Required config key 'smoke_hold.{key}' not found in config.yaml")
    if section["mode"] not in MODES:
        raise ValueError(
            f"smoke_hold.mode '{section['mode']}' must be one of {', '.join(MODES)}; "
            "act_off_only is not implemented"
        )
    if not isinstance(section["state_file"], str) or not section["state_file"]:
        raise ValueError("smoke_hold.state_file must be a non-empty string")
    # Checked by the same constructor that the machine uses
    hold.HoldSettings(
        min_hold_minutes=section["min_hold_minutes"],
        release_minutes=section["release_minutes"],
        near_base_ug=section["near_base_ug"],
    )
    return dict(section)


def resolve_path(text: str) -> Path:
    """A relative path in the config is relative to the repository."""
    path = Path(text)
    return path if path.is_absolute() else REPO / path


def hold_settings(section: dict) -> hold.HoldSettings:
    return hold.HoldSettings(
        min_hold_minutes=int(section["min_hold_minutes"]),
        release_minutes=int(section["release_minutes"]),
        near_base_ug=float(section["near_base_ug"]),
    )


def load_hold_state(path: Path) -> hold.HoldState:
    """The saved hold; no file is an idle start, a bad file is an error."""
    if not path.exists():
        return hold.HoldState()
    try:
        with open(path) as f:
            return hold.state_from_json(json.load(f))
    except (ValueError, OSError) as error:
        raise ValueError(f"{path}: {error}") from None


def to_detector_reading(reading: Any) -> detector.Reading:
    """A parsed API reading as the detector's: minute start, PM2.5, humidity."""
    fields = reading.fields
    humidity = float(fields["humidity"]) if "humidity" in fields else None
    return detector.Reading(ts=reading.minute, pm25=float(fields["pm25"]), humidity=humidity)


def merge_buffer(buffer: list, new: list) -> list:
    """The buffer with `new` added: one reading per minute (the later one wins),
    sorted, and only the last BUFFER_MINUTES before the newest kept."""
    by_minute = {reading.ts: reading for reading in buffer}
    by_minute.update({reading.ts: reading for reading in new})
    merged = [by_minute[ts] for ts in sorted(by_minute)]
    if not merged:
        return merged
    oldest = merged[-1].ts - datetime.timedelta(minutes=BUFFER_MINUTES)
    return [reading for reading in merged if reading.ts >= oldest]


def decision_point(
    now: datetime.datetime,
    mode: str,
    decision: detector.Decision,
    step: hold.HoldStep,
    relay_on: Optional[bool],
) -> Point:
    """One load_control point per evaluation. `command` is NONE: nothing is switched.
    It has no is_on field, which the program check counts."""
    local_date = now.astimezone(HELSINKI).date().isoformat()
    point = (
        Point("load_control")
        .tag("program_date", local_date)
        .tag("load_id", LOAD_ID)
        .tag("data_type", "actual")
        .field("command", "NONE")
        .field("reason", step.reason)
        .field("success", True)
        .field("mode", mode)
        .field("state", int(step.state.active))
        .field("trigger", int(decision.trigger))
        .field("fog_skip", int(decision.fog_skip))
        .field("stale", int(decision.stale))
        .field("would_off", int(step.would_off))
        .field("switched_off", int(step.state.switched_off))
        .field("hold_minutes", float(step.hold_minutes))
        .field("relay_on", -1 if relay_on is None else int(relay_on))
        .time(now)
    )
    optional = {
        "pm25": decision.pm25,
        "base": decision.base,
        "excess": decision.excess,
        "humidity": decision.humidity,
    }
    for name, value in optional.items():
        if value is not None:
            point = point.field(name, float(value))
    return point


def _local(moment: datetime.datetime) -> str:
    return moment.astimezone(HELSINKI).strftime("%a %Y-%m-%d %H:%M")


def start_mail(now: datetime.datetime, decision: detector.Decision) -> tuple:
    humidity = "unknown" if decision.humidity is None else f"{decision.humidity:.0f} %"
    body = (
        f"Smoke detected outdoors at {_local(now)}: PM2.5 {decision.pm25:.0f} ug/m3, "
        f"{decision.excess:.0f} over the baseline {decision.base:.0f}; humidity {humidity}. "
        f"The AC would be stopped now. {DRY_RUN_NOTE}"
    )
    return SUBJECT + "would stop the AC", body


def cleared_mail(now: datetime.datetime, held_minutes: float) -> tuple:
    body = (
        f"The outdoor air is near the baseline again at {_local(now)}, after "
        f"{held_minutes:.0f} min. {DRY_RUN_NOTE}"
    )
    return SUBJECT + "smoke cleared", body


def stale_mail(now: datetime.datetime, held_minutes: float) -> tuple:
    body = (
        f"The hold, {held_minutes:.0f} min old at {_local(now)}, has no fresh outdoor reading. "
        "It stays active until fresh readings show that the smoke has cleared. "
        "Check the logger (journalctl -u redhouse-airvisual-outdoor) and the IQAir device."
    )
    return SUBJECT + "no fresh reading", body


class SmokeStage:
    """Owned by the event loop thread, which calls `evaluate`."""

    def __init__(
        self,
        mode: str,
        settings: hold.HoldSettings,
        state: hold.HoldState,
        io: SmokeIo,
        day_settings: dict,
        detector_settings: Optional[detector.SmokeSettings] = None,
    ):
        if mode not in MODES:
            raise ValueError(f"smoke hold mode '{mode}' is not one of {', '.join(MODES)}")
        self.mode = mode
        self.settings = settings
        self.state = state
        self.io = io
        # The logger's day_start_local and day_end_local: a hold starts only by day
        self.day_settings = day_settings
        self.detector_settings = detector_settings or detector.SmokeSettings()
        self.buffer: list = []
        self.relay_on: Optional[bool] = None
        self.tasks: set = set()
        self._relay_task: Optional[asyncio.Future] = None
        self._last_error_mail_s = float("-inf")
        # Made on first use, inside the running loop: Python 3.9 binds a Lock at creation
        self._save_lock: Optional[asyncio.Lock] = None

    @property
    def active(self) -> bool:
        return self.mode != "off" and self.state.active

    async def seed(self) -> None:
        """Fill the buffer from InfluxDB, so a restart does not blind the detector for 90 min."""
        if self.mode == "off":
            return
        try:
            history = await asyncio.to_thread(self.io.load_history)
            self.buffer = merge_buffer(self.buffer, history)
            logger.info(f"Smoke buffer seeded with {len(self.buffer)} readings")
        except Exception as error:
            logger.error(f"Cannot seed the smoke buffer: {type(error).__name__}: {error}")

    def evaluate(self, new_readings: list, now_s: float) -> None:
        """Evaluate after a fetch, a failed one too (staleness counts). Never raises."""
        if self.mode == "off":
            return
        try:
            self._evaluate(new_readings, now_s)
        except Exception as error:
            logger.error(f"The smoke hold failed: {type(error).__name__}: {error}")
            self._mail_error(error, now_s)

    def _evaluate(self, new_readings: list, now_s: float) -> None:
        now = datetime.datetime.fromtimestamp(now_s, datetime.timezone.utc)
        self.buffer = merge_buffer(self.buffer, [to_detector_reading(r) for r in new_readings])
        decision = detector.evaluate(self.buffer, now, self.detector_settings)
        relay_on = self.relay_on
        daytime = schedule.is_day(now_s, self.day_settings)
        result = hold.step(
            self.state,
            decision,
            self.buffer,
            now,
            relay_on,
            self.settings,
            self.mode,
            daytime=daytime,
        )
        changed = result.state != self.state
        logger.info(
            f"Smoke {result.reason}: hold={int(result.state.active)} pm25={decision.pm25} "
            f"base={decision.base} excess={decision.excess} trigger={decision.trigger} "
            f"stale={decision.stale} would_off={result.would_off}"
        )
        self._spawn(self._write_point(decision_point(now, self.mode, decision, result, relay_on)))
        if changed:
            self._spawn(self._save_hold())
        self._send_mails(now, decision, result)
        self._refresh_relay()
        # Last: an error above leaves the state as it was, as the error mail says
        self.state = result.state

    def _send_mails(
        self, now: datetime.datetime, decision: detector.Decision, result: hold.HoldStep
    ) -> None:
        if result.event == hold.EVENT_START:
            self._spawn(self._send(*start_mail(now, decision)))
        elif result.event == hold.EVENT_END_CLEARED:
            self._spawn(self._send(*cleared_mail(now, result.hold_minutes)))
        if result.stale_notice:
            self._spawn(self._send(*stale_mail(now, result.hold_minutes)))

    def _mail_error(self, error: Exception, now_s: float) -> None:
        """Mail an evaluation error, once per 6 h. Never raises."""
        try:
            if now_s - self._last_error_mail_s < ERROR_MAIL_REPEAT_S:
                return
            self._last_error_mail_s = now_s
            body = (
                f"The smoke detector or hold failed: {type(error).__name__}: {error}. "
                "The logger keeps polling, and the hold state is unchanged."
            )
            self._spawn(self._send(SUBJECT + "evaluation failed", body))
        except Exception as mail_error:
            logger.error(f"Cannot mail the smoke error: {type(mail_error).__name__}: {mail_error}")

    def _spawn(self, coroutine: Any) -> None:
        task = asyncio.ensure_future(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def _write_point(self, point: Point) -> None:
        try:
            await asyncio.to_thread(self.io.write_point, point)
        except Exception as error:
            logger.error(f"Cannot write the smoke decision: {type(error).__name__}: {error}")

    async def _save_hold(self) -> None:
        """Save the newest state. One at a time, with the snapshot taken inside the
        lock, so an older state never lands over a newer one."""
        if self._save_lock is None:
            self._save_lock = asyncio.Lock()
        async with self._save_lock:
            try:
                await asyncio.to_thread(self.io.save_hold, hold.state_to_json(self.state))
            except Exception as error:
                logger.error(f"Cannot save the smoke hold state: {type(error).__name__}: {error}")

    async def _send(self, subject: str, body: str) -> None:
        try:
            await asyncio.to_thread(self.io.mail, subject, body)
        except Exception as error:
            logger.error(f"Cannot send the smoke mail: {type(error).__name__}: {error}")

    def _refresh_relay(self) -> None:
        """Read the relay state in the background; the next evaluation uses it."""
        if self._relay_task is not None and not self._relay_task.done():
            return
        self._relay_task = asyncio.ensure_future(self._read_relay())
        self.tasks.add(self._relay_task)
        self._relay_task.add_done_callback(self.tasks.discard)

    async def _read_relay(self) -> None:
        try:
            self.relay_on = await asyncio.to_thread(self.io.read_relay_on)
        except Exception as error:
            self.relay_on = None
            logger.error(f"Cannot read the relay state: {type(error).__name__}: {error}")


def make_state_saver(path: Path, dry_run: bool) -> Callable[[dict], None]:
    def save(state: dict) -> None:
        if dry_run:
            logger.info("DRY RUN: the hold state is not saved")
            return
        write_json(path, state)

    return save


def make_point_writer(config: Any, dry_run: bool) -> Callable[[Point], None]:
    bucket = config.influxdb_bucket_load_control

    def write(point: Point) -> None:
        if dry_run:
            logger.info(f"DRY RUN: would write a {LOAD_ID} point to {bucket}")
            return
        warning = ConfigValidator.validate_write(
            bucket=bucket,
            fields={"command": "NONE"},
            strict_mode=ConfigValidator.get_strict_mode(),
        )
        if warning:
            logger.warning(warning)
        influx = InfluxClient(config)
        try:
            influx.write_with_retry(bucket=bucket, org=config.influxdb_org, record=point)
        finally:
            influx.client.close()

    return write


def make_history_reader(config: Any) -> Callable[[], list]:
    """Read-only: the stored readings of the last BUFFER_MINUTES."""
    bucket = config.influxdb_bucket_air_quality

    def load() -> list:
        query = (
            f'from(bucket: "{bucket}") |> range(start: -{BUFFER_MINUTES}m)'
            f' |> filter(fn: (r) => r._measurement == "{MEASUREMENT}"'
            ' and (r._field == "pm25" or r._field == "humidity"))'
            ' |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")'
        )
        influx = InfluxClient(config)
        try:
            records = [r for t in influx.query_with_retry(query) for r in t.records]
        finally:
            influx.client.close()
        readings = {}
        for record in records:
            values = record.values
            if "pm25" not in values or values["pm25"] is None:
                continue
            humidity = values["humidity"] if "humidity" in values else None
            ts = record.get_time().astimezone(datetime.timezone.utc)
            readings[ts] = detector.Reading(
                ts=ts,
                pm25=float(values["pm25"]),
                humidity=None if humidity is None else float(humidity),
            )
        return [readings[ts] for ts in sorted(readings)]

    return load


def make_relay_reader(config: Any) -> Callable[[], Optional[bool]]:
    """Read-only: relay 0 as the EM3 collector last stored it, within 15 min."""
    bucket = config.influxdb_bucket_shelly_em3_raw

    def read() -> Optional[bool]:
        query = (
            f'from(bucket: "{bucket}") |> range(start: -15m)'
            ' |> filter(fn: (r) => r._measurement == "shelly_em3_relay"'
            ' and r._field == "relay0_on") |> last()'
        )
        influx = InfluxClient(config)
        try:
            values = [r.get_value() for t in influx.query_with_retry(query) for r in t.records]
        finally:
            influx.client.close()
        return bool(values[-1]) if values else None

    return read


def build_smoke_io(
    config: Any, section: dict, dry_run: bool, mail: Callable[[str, str], bool]
) -> SmokeIo:
    path = resolve_path(section["state_file"])
    return SmokeIo(
        write_point=make_point_writer(config, dry_run),
        save_hold=make_state_saver(path, dry_run),
        mail=mail,
        load_history=make_history_reader(config),
        read_relay_on=make_relay_reader(config),
    )


def _clear_saved_hold(path: Path, dry_run: bool) -> None:
    """Mode off: an old hold must not come back with its stale frozen baseline when the
    mode is on again. A bad file does not stop the logger: off means nothing runs."""
    try:
        active = load_hold_state(path).active
    except ValueError as error:
        logger.warning(f"Smoke hold mode is off: ignoring a bad hold file: {error}")
        active = True
    if active and not dry_run:
        write_json(path, hold.state_to_json(hold.HoldState()))
        logger.warning("Smoke hold mode is off: the saved hold was cleared")


def build_smoke_stage(
    config: Any,
    section: dict,
    day_settings: dict,
    dry_run: bool,
    mail: Callable[[str, str], bool],
) -> Optional[SmokeStage]:
    """The stage for the configured mode; None when the mode is off."""
    path = resolve_path(section["state_file"])
    if section["mode"] == "off":
        _clear_saved_hold(path, dry_run)
        return None
    state = load_hold_state(path)
    return SmokeStage(
        section["mode"],
        hold_settings(section),
        state,
        build_smoke_io(config, section, dry_run, mail),
        day_settings,
    )
