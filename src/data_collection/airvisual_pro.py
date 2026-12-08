#!/usr/bin/env python
"""AirVisual Pro logger: tails the Pro's monthly values file on its Samba share and
stores every row in InfluxDB.

Every poll reads only the new bytes after the saved position and writes the complete
rows. The position moves after the write, and the rows are keyed by their timestamp,
so a re-read is harmless. The Samba password is never logged: an SMB error is named
by its type only.
"""

import argparse
import json
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from src.common.atomic_json import write_json
from src.common.config import get_config
from src.common.config_validator import ConfigValidator
from src.common.control_lock import ControlLockTimeout, control_lock
from src.common.influx_client import InfluxClient
from src.common.logger import setup_logger
from src.data_collection import airvisual_pro_rows as rows
from src.data_collection.airvisual_pro_tail import (
    VALUES_FILE,
    Position,
    ShareError,
    SmbShare,
    Tail,
)
from src.monitoring.alert_mail import is_staging, mailer

logger = setup_logger(__name__, "airvisual_pro.log")

REPO = Path(__file__).resolve().parents[2]
SETTINGS_KEYS = (
    "host",
    "share",
    "location",
    "poll_interval_s",
    "stale_alert_s",
    "connection_timeout_s",
    "state_file",
    "lock_file",
)
POSITIVE_INT_KEYS = ("poll_interval_s", "stale_alert_s", "connection_timeout_s")
# One mail per 6 h, as the Outdoor logger; a mail that fails is tried again after 10 min
MAIL_REPEAT_S = 6 * 3600
MAIL_RETRY_S = 600.0
STALE_SUBJECT = "[RedHouse WARNING] AirVisual Pro: no new reading"
# A share that stays unreadable logs its first failure and then every 10th poll
FAILURE_LOG_EVERY = 10


@dataclass(frozen=True)
class Io:
    """Everything the loop touches outside itself. All of it blocks."""

    tail: Tail
    write_points: Callable[[list], None]
    save_state: Callable[[dict], None]
    mail: Callable[[str, str], bool]
    monotonic: Callable[[], float]
    sleep: Callable[[float], None]


def validate_settings(section: dict) -> dict:
    """The section, checked; a missing or bad key raises ValueError."""
    for key in SETTINGS_KEYS:
        if key not in section:
            raise ValueError(f"Required config key 'airvisual_pro.{key}' not found in config.yaml")
    for key in POSITIVE_INT_KEYS:
        value = section[key]
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise ValueError(f"airvisual_pro.{key} must be an integer >= 1, got {value!r}")
    for key in ("host", "share", "location", "state_file", "lock_file"):
        if not isinstance(section[key], str) or not section[key]:
            raise ValueError(f"airvisual_pro.{key} must be a non-empty string")
    return dict(section)


def resolve_path(text: str) -> Path:
    """A relative path in the config is relative to the repository."""
    path = Path(text)
    return path if path.is_absolute() else REPO / path


def position_state(position: Position) -> dict:
    return {"file": position.file, "offset": position.offset}


def load_position(path: Path) -> Optional[Position]:
    """The saved position; no file is a first start, a file with a key missing is an error."""
    if not path.exists():
        return None
    try:
        with open(path) as handle:
            state = json.load(handle)
    except ValueError:
        raise ValueError(f"{path} is not valid JSON") from None
    if not isinstance(state, dict):
        raise ValueError(f"{path} must hold a JSON object")
    for key in ("file", "offset"):
        if key not in state:
            raise ValueError(f"{path} lacks the key '{key}'")
    name, offset = state["file"], state["offset"]
    if not isinstance(name, str) or not VALUES_FILE.match(name):
        raise ValueError(f"{path}: file {name!r} is not a values file name")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise ValueError(f"{path}: offset {offset!r} is not an integer >= 0")
    return Position(name, offset)


class ProLogger:
    """The poll loop; one thread."""

    def __init__(self, settings: dict, position: Optional[Position], io: Io):
        self.settings = settings
        self.position = position
        self.io = io
        self._last_row_mono = io.monotonic()
        self._last_mail_try_mono: Optional[float] = None
        self._last_mail_sent_mono: Optional[float] = None
        self._failures = 0

    def cycle(self) -> bool:
        """Read and store what is new. False when the share or the store failed."""
        ok = self._read_and_store()
        self._alert_if_stale()
        return ok

    def _read_and_store(self) -> bool:
        try:
            position = self.position or self.io.tail.first_position()
            if position is None:
                raise ShareError("the share has no values file")
            for batch in self.io.tail.batches(position):
                if not self._store(batch):
                    return False
        except ShareError as error:
            self._failures += 1
            if self._failures % FAILURE_LOG_EVERY == 1:
                logger.error(
                    f"Cannot read the Pro's share ({self._failures} polls in a row): {error}"
                )
            return False
        if self._failures:
            logger.info(f"The Pro's share is readable again after {self._failures} failed polls")
            self._failures = 0
        return True

    def _store(self, batch) -> bool:
        """Write the rows of a batch, then move the position past it."""
        if batch.bad_rows:
            logger.warning(f"{batch.bad_rows} rows of {batch.position.file} were skipped")
        if batch.rows:
            location = self.settings["location"]
            points = [rows.make_point(row.timestamp_s, row.fields, location) for row in batch.rows]
            try:
                self.io.write_points(points)
            except Exception as error:
                logger.error(f"Cannot write to InfluxDB: {type(error).__name__}: {error}")
                return False
            self._last_row_mono = self.io.monotonic()
        self.position = batch.position
        try:
            self.io.save_state(position_state(batch.position))
        except OSError as error:
            # The rows are stored; after a restart the chunk is read again and overwritten
            logger.error(f"Cannot save the position: {type(error).__name__}: {error}")
        return True

    def _alert_if_stale(self) -> None:
        """Mail once per 6 h when no row was stored for the stale limit. Never raises."""
        try:
            now = self.io.monotonic()
            quiet_s = now - self._last_row_mono
            if quiet_s < self.settings["stale_alert_s"]:
                return
            if (
                self._last_mail_sent_mono is not None
                and now - self._last_mail_sent_mono < MAIL_REPEAT_S
            ):
                return
            if (
                self._last_mail_try_mono is not None
                and now - self._last_mail_try_mono < MAIL_RETRY_S
            ):
                return
            self._last_mail_try_mono = now
            body = (
                f"No row was stored for {quiet_s / 60:.0f} min. Check the Pro "
                f"({self.settings['host']}) and journalctl -u redhouse-airvisual-pro."
            )
            if self.io.mail(STALE_SUBJECT, body):
                self._last_mail_sent_mono = now
        except Exception as error:
            logger.error(f"The stale mail failed: {type(error).__name__}: {error}")

    def run(self, max_cycles: Optional[int] = None) -> int:
        """Poll for `max_cycles` polls, or for ever. The result is 1 when a --once poll fails."""
        cycles = 0
        while True:
            ok = self.cycle()
            cycles += 1
            if max_cycles is not None and cycles >= max_cycles:
                return 0 if ok else 1
            self.io.sleep(self.settings["poll_interval_s"])


def make_influx_writer(config: Any, dry_run: bool) -> Callable[[list], None]:
    bucket = config.influxdb_bucket_air_quality

    def write(points: list) -> None:
        if dry_run:
            logger.info(f"DRY RUN: would write {len(points)} points to {bucket}")
            return
        warning = ConfigValidator.validate_write(
            bucket=bucket,
            fields=dict.fromkeys(rows.FIELD_NAMES, 0.0),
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
    share = SmbShare(
        settings["host"],
        settings["share"],
        config.airvisual_pro_smb_user,
        config.airvisual_pro_smb_password,
        settings["connection_timeout_s"],
    )

    def save_state(state: dict) -> None:
        if not dry_run:
            write_json(state_path, state)

    def mail(subject: str, body: str) -> bool:
        if dry_run:
            logger.info(f"DRY RUN: would mail {subject}: {body}")
            return False
        return mailer(config, is_staging(config))(subject, body)

    return Io(
        tail=Tail(share),
        write_points=make_influx_writer(config, dry_run),
        save_state=save_state,
        mail=mail,
        monotonic=time.monotonic,
        sleep=time.sleep,
    )


def parse_arguments(argv: Optional[list]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Log the AirVisual Pro from its Samba share")
    parser.add_argument("--once", action="store_true", help="Poll once and exit")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Read the share, but write nothing to InfluxDB and save no position",
    )
    return parser.parse_args(argv)


def run_logger(config: Any, settings: dict, args: argparse.Namespace) -> int:
    state_path = resolve_path(settings["state_file"])
    try:
        position = load_position(state_path)
    except ValueError as error:
        logger.error(f"Cannot start: {error}")
        return 1
    try:
        io = build_io(config, settings, state_path, args.dry_run)
    except ValueError as error:
        # A missing login: the message names the variable, never a value
        logger.error(f"Cannot start: {error}")
        return 1
    return ProLogger(settings, position, io).run(1 if args.once else None)


def main(argv: Optional[list] = None) -> int:
    args = parse_arguments(argv)
    config = get_config()
    try:
        settings = validate_settings(config.airvisual_pro_section)
    except ValueError as error:
        logger.error(f"Cannot start: {error}")
        return 1
    if args.dry_run:
        return run_logger(config, settings, args)
    lock_path = resolve_path(settings["lock_file"])
    try:
        with control_lock(timeout_s=0, path=lock_path):
            return run_logger(config, settings, args)
    except ControlLockTimeout:
        logger.error(f"Another AirVisual Pro logger holds {lock_path}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
