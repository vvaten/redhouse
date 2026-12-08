#!/usr/bin/env python
"""Import an IQAir dashboard export of the AirVisual Outdoor into InfluxDB.

Dry run by default. The export gives one row per minute, UTC minute start,
the same time key as the device API.
"""

import argparse
import csv
import datetime
import math
import sys
from collections import Counter
from pathlib import Path
from typing import Optional

import influxdb_client

from src.common.config import get_config
from src.common.config_validator import ConfigValidationError, ConfigValidator
from src.common.influx_client import InfluxClient
from src.common.logger import setup_logger
from src.data_collection.airvisual_config import (
    location_at,
    parse_utc,
    validate_air_quality_section,
)

logger = setup_logger(__name__)

MEASUREMENT = "airvisual_outdoor"
DEVICE_TAG = "outdoor"
TIME_COLUMN = "Datetime_start(UTC)"
TIME_FORMAT = "%m/%d/%Y %H:%M"
# Export column -> field. The unit has two PM sensors: slot.2 is sensor A,
# slot.4 is sensor B (slot.1 and slot.3 are empty in every row).
FIELD_COLUMNS = {
    "PM1 (ug/m3)": "pm1",
    "PM2.5 (ug/m3)": "pm25",
    "PM10 (ug/m3)": "pm10",
    "AQI US": "aqi_us",
    "Temperature (Celsius)": "temp_c",
    "Humidity (%)": "humidity",
    "Pressure (pascal)": "pressure_pa",
    "Particle Count": "particle_count",
    "slot.2.pm25": "pm25_a",
    "slot.4.pm25": "pm25_b",
    "slot.2.pc": "pc_a",
    "slot.4.pc": "pc_b",
}
FIELD_NAMES = tuple(FIELD_COLUMNS.values())
# The live logger also stores these; the export lacks them.
LOGGER_ONLY_FIELDS = ("aqi_cn", "stamp_s")
STORED_FIELDS = FIELD_NAMES + LOGGER_ONLY_FIELDS
BATCH_SIZE = 5000
GAP_MIN = datetime.timedelta(minutes=10)
GAPS_SHOWN = 15
# The export rounds the API's values the same way on every minute, so a
# match is exact up to float noise.
SAME_VALUE_TOLERANCE = 1e-9
COMPARE_LAGS_MIN = (-1, 0, 1)
COMPARE_CHUNK = datetime.timedelta(days=7)
MINUTE = datetime.timedelta(minutes=1)
DELETE_STOP_MARGIN = datetime.timedelta(microseconds=1)
POLL_MEASUREMENT = "airvisual_poll"
# The logger polls every 50 min by night, so a running one wrote a poll point within this
LOGGER_RECENT_MIN = 60


class ExportError(Exception):
    """The export or the arguments cannot be used; the message says why."""


def parse_value(text: str, line: int, column: str) -> Optional[float]:
    """The number in a cell; None for an empty or NaN cell."""
    cell = text.strip()
    if cell == "" or cell.lower() == "nan":
        return None
    try:
        value = float(cell)
    except ValueError:
        raise ExportError(f"line {line}, column '{column}': '{cell}' is not a number") from None
    if not math.isfinite(value):
        raise ExportError(f"line {line}, column '{column}': '{cell}' is not finite")
    return value


def parse_export(path: Path) -> tuple:
    """Read the export: (rows sorted by time, duplicates dropped, empty rows dropped).

    A row is (minute start UTC, {field: value}). The first row of a duplicate
    minute wins; a NaN or empty cell leaves its field out.
    """
    rows: dict = {}
    duplicates = 0
    empty = 0
    with open(path, newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        header = reader.fieldnames
        if header is None:
            raise ExportError(f"{path} is empty")
        missing = [name for name in (TIME_COLUMN, *FIELD_COLUMNS) if name not in header]
        if missing:
            raise ExportError(f"{path} lacks the columns: {', '.join(missing)}")
        for record in reader:
            line = reader.line_num
            if None in record.values():
                raise ExportError(f"line {line}: the row has fewer cells than the header")
            try:
                minute = datetime.datetime.strptime(record[TIME_COLUMN], TIME_FORMAT).replace(
                    tzinfo=datetime.timezone.utc
                )
            except ValueError:
                raise ExportError(
                    f"line {line}: '{record[TIME_COLUMN]}' does not match {TIME_FORMAT}"
                ) from None
            fields = {}
            for column, name in FIELD_COLUMNS.items():
                value = parse_value(record[column], line, column)
                if value is not None:
                    fields[name] = value
            if not fields:
                empty += 1
            elif minute in rows:
                duplicates += 1
            else:
                rows[minute] = fields
    return sorted(rows.items()), duplicates, empty


def select_range(rows: list, start: Optional[datetime.datetime], stop: Optional[datetime.datetime]):
    """The rows in [start, stop); a missing bound is open."""
    return [
        (minute, fields)
        for minute, fields in rows
        if (start is None or minute >= start) and (stop is None or minute < stop)
    ]


def build_points(rows: list, locations: tuple) -> list:
    """One Point per row, the same input giving the same points."""
    points = []
    for minute, fields in rows:
        point = (
            influxdb_client.Point(MEASUREMENT)
            .tag("location", location_at(minute, locations))
            .tag("device", DEVICE_TAG)
        )
        for name in FIELD_NAMES:
            if name in fields:
                point = point.field(name, float(fields[name]))
        points.append(point.time(minute))
    return points


def find_gaps(minutes: list, min_gap: datetime.timedelta = GAP_MIN) -> list:
    """(last minute before, first minute after) for each step over min_gap."""
    return [(a, b) for a, b in zip(minutes, minutes[1:]) if b - a > min_gap]


def summarize(rows: list, locations: tuple, duplicates: int, empty: int) -> list:
    """The dry run report, one line each."""
    lines = [f"duplicate minutes dropped: {duplicates}", f"rows without a value dropped: {empty}"]
    if not rows:
        return lines + ["rows to import: 0"]
    minutes = [minute for minute, _ in rows]
    per_location = Counter(location_at(minute, locations) for minute in minutes)
    lines.append(f"rows to import: {len(rows)}")
    lines.append(f"span: {minutes[0].isoformat()} to {minutes[-1].isoformat()}")
    for name, count in sorted(per_location.items()):
        lines.append(f"  {name}: {count}")
    gaps = find_gaps(minutes)
    lines.append(f"gaps over {int(GAP_MIN.total_seconds() // 60)} min: {len(gaps)}")
    for before, after in sorted(gaps, key=lambda gap: gap[0] - gap[1])[:GAPS_SHOWN]:
        lines.append(f"  {before.isoformat()} -> {after.isoformat()} ({after - before})")
    field_counts = Counter(name for _, fields in rows for name in fields)
    lines.append("rows per field: " + ", ".join(f"{n}={field_counts[n]}" for n in FIELD_NAMES))
    return lines


def compare_rows(rows: list, stored: dict) -> dict:
    """Per lag, the share of values that equal the stored ones.

    `stored` maps a minute to its {field: value}. At lag L the export minute
    t is compared with the stored minute t + L. Only the fields in both
    count, so the export's per-sensor fields do not show as differences.
    """
    result = {}
    for lag in COMPARE_LAGS_MIN:
        offset = lag * MINUTE
        matched = 0
        per_field: dict = {name: [0, 0, 0.0] for name in FIELD_NAMES}  # n, differing, abs sum
        for minute, fields in rows:
            other = stored.get(minute + offset)
            if other is None:
                continue
            matched += 1
            for name, value in fields.items():
                if name in other:
                    difference = abs(value - other[name])
                    entry = per_field[name]
                    entry[0] += 1
                    entry[1] += difference > SAME_VALUE_TOLERANCE
                    entry[2] += difference
        compared = sum(entry[0] for entry in per_field.values())
        differing = sum(entry[1] for entry in per_field.values())
        result[lag] = {
            "minutes": matched,
            "compared": compared,
            # A share, not a mean difference: pressure in Pa would outweigh PM in ug/m3
            "equal_share": (compared - differing) / compared if compared else None,
            "fields": {
                name: {"n": n, "differing": differing, "mean_abs_diff": s / n}
                for name, (n, differing, s) in per_field.items()
                if n
            },
        }
    return result


def best_lag(comparison: dict) -> Optional[int]:
    """The lag with the highest share of equal values (the smaller lag on a
    tie), None when no lag has data."""
    scored = {
        lag: entry["equal_share"]
        for lag, entry in comparison.items()
        if entry["equal_share"] is not None
    }
    return min(scored, key=lambda lag: (-scored[lag], abs(lag))) if scored else None


def format_comparison(comparison: dict) -> list:
    """The --compare report, one line each."""
    lines = []
    for lag, entry in comparison.items():
        share = entry["equal_share"]
        share_text = "-" if share is None else f"{share:.1%}"
        lines.append(
            f"lag {lag:+d} min: {entry['minutes']} minutes in both, "
            f"{entry['compared']} values compared, {share_text} equal"
        )
    best = best_lag(comparison)
    if best is None:
        lines.append("no stored minute overlaps the export; nothing to compare")
        return lines
    lines.append(f"best alignment: lag {best:+d} min")
    for name, entry in comparison[best]["fields"].items():
        lines.append(
            f"  {name}: {entry['differing']} of {entry['n']} differ, "
            f"mean abs difference {entry['mean_abs_diff']:.4f}"
        )
    return lines


def fetch_stored(
    influx: InfluxClient, bucket: str, start: datetime.datetime, stop: datetime.datetime
) -> dict:
    """The stored minutes in [start, stop) as {minute: {field: value}}, a week a query.

    Series with different tags can hold the same minute; their fields are
    merged, so stamp_s of a logger point stays visible. On a conflicting
    value the first series in query order keeps it, with a warning.
    """
    stored: dict = {}
    conflicts = 0
    chunk_start = start
    while chunk_start < stop:
        chunk_stop = min(chunk_start + COMPARE_CHUNK, stop)
        query = (
            f'from(bucket: "{bucket}")'
            f" |> range(start: {chunk_start.strftime('%Y-%m-%dT%H:%M:%SZ')},"
            f" stop: {chunk_stop.strftime('%Y-%m-%dT%H:%M:%SZ')})"
            f' |> filter(fn: (r) => r._measurement == "{MEASUREMENT}")'
            ' |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")'
        )
        for table in influx.query_with_retry(query):
            for record in table.records:
                merged = stored.setdefault(record.get_time(), {})
                for name in STORED_FIELDS:
                    if record.values.get(name) is None:
                        continue
                    value = float(record.values[name])
                    conflicts += merged.setdefault(name, value) != value
        chunk_start = chunk_stop
    if conflicts:
        logger.warning(f"{conflicts} stored values differ between series at the same minute")
    return stored


def write_rows(influx: InfluxClient, bucket: str, org: str, points: list) -> None:
    """Write the points in batches of BATCH_SIZE."""
    for first in range(0, len(points), BATCH_SIZE):
        batch = points[first : first + BATCH_SIZE]
        influx.write_with_retry(bucket=bucket, org=org, record=batch)
        print(f"wrote {first + len(batch)} of {len(points)}")


def check_no_logger(influx: InfluxClient, bucket: str) -> None:
    """Refuse when a logger wrote an airvisual_poll point lately: it would
    write the minutes a delete removes. Works from any machine."""
    query = (
        f'from(bucket: "{bucket}")'
        f" |> range(start: -{LOGGER_RECENT_MIN}m)"
        f' |> filter(fn: (r) => r._measurement == "{POLL_MEASUREMENT}")'
        " |> last()"
    )
    if any(table.records for table in influx.query_with_retry(query)):
        raise ExportError(
            f"a logger is writing to {bucket}: stop it first "
            f"(an {POLL_MEASUREMENT} point is under {LOGGER_RECENT_MIN} min old)"
        )


def check_delete_range(
    influx: InfluxClient,
    bucket: str,
    start: datetime.datetime,
    stop: datetime.datetime,
    written: set,
) -> int:
    """The number of stored minutes in [start, stop); refuse when the delete
    would lose a minute: one the live logger wrote (the export lacks its
    aqi_cn and stamp_s) or one the CSV does not write back."""
    stored = fetch_stored(influx, bucket, start, stop)
    lost = sorted(minute for minute in stored if minute not in written)
    if lost:
        raise ExportError(
            f"refusing to delete: {len(lost)} stored minutes in the range are not in the CSV "
            f"rows to write back, the first at {lost[0].isoformat()}"
        )
    live = sorted(minute for minute, fields in stored.items() if "stamp_s" in fields)
    if live:
        raise ExportError(
            f"refusing to delete: the live logger wrote {len(live)} minutes in the range, "
            f"the first at {live[0].isoformat()}; the export lacks its aqi_cn and stamp_s"
        )
    return len(stored)


def delete_range(config, influx: InfluxClient, start: datetime.datetime, stop: datetime.datetime):
    """Delete the measurement in [start, stop) from the air quality bucket."""
    # The delete API treats stop as inclusive (measured); points sit on minute starts
    influx.client.delete_api().delete(
        start,
        stop - DELETE_STOP_MARGIN,
        f'_measurement="{MEASUREMENT}"',
        bucket=config.influxdb_bucket_air_quality,
        org=config.influxdb_org,
    )


def parse_arguments(argv: Optional[list]) -> argparse.Namespace:
    """Parse and check the command line; an error exits with status 2."""
    parser = argparse.ArgumentParser(
        description="Import an IQAir AirVisual Outdoor minutely export (dry run by default)"
    )
    parser.add_argument("csv", type=Path, help="The IQAir export CSV")
    parser.add_argument("--write", action="store_true", help="Write to InfluxDB")
    parser.add_argument("--from", dest="start", help="First minute to import, ISO time (UTC)")
    parser.add_argument("--to", dest="stop", help="End of the range, exclusive, ISO time (UTC)")
    parser.add_argument(
        "--compare", action="store_true", help="Compare with the stored values; writes nothing"
    )
    parser.add_argument(
        "--delete-range",
        action="store_true",
        help="With --write, delete the measurement in [from, to) first",
    )
    args = parser.parse_args(argv)
    try:
        args.start = parse_utc(args.start) if args.start else None
        args.stop = parse_utc(args.stop) if args.stop else None
    except ValueError as error:
        parser.error(str(error))
    if args.start and args.stop and args.start >= args.stop:
        parser.error("--from must be before --to")
    if args.delete_range and not (args.start and args.stop):
        parser.error("--delete-range needs both --from and --to")
    if args.compare and (args.write or args.delete_range):
        parser.error("--compare only reads; do not combine it with --write or --delete-range")
    return args


def run(args: argparse.Namespace) -> int:
    config = get_config()
    locations = validate_air_quality_section(config.air_quality_section)["locations"]
    rows, duplicates, empty = parse_export(args.csv)
    rows = select_range(rows, args.start, args.stop)
    for line in summarize(rows, locations, duplicates, empty):
        print(line)
    if not rows:
        raise ExportError("no rows to import in the range")

    points = build_points(rows, locations)
    bucket = config.influxdb_bucket_air_quality
    if args.compare:
        influx = InfluxClient(config)
        stop = rows[-1][0] + 2 * MINUTE
        stored = fetch_stored(influx, bucket, rows[0][0] - MINUTE, stop)
        for line in format_comparison(compare_rows(rows, stored)):
            print(line)
        return 0
    influx = None
    if args.delete_range:
        # The span of the CSV rows; the check refuses a stored minute it would not restore
        delete_start = rows[0][0]
        delete_stop = min(rows[-1][0] + MINUTE, args.stop)
        influx = InfluxClient(config)
        check_no_logger(influx, bucket)
        stored_count = check_delete_range(
            influx, bucket, delete_start, delete_stop, {minute for minute, _ in rows}
        )
        verb = "deleting" if args.write else "dry run: would delete"
        print(
            f"{verb} {stored_count} stored {MEASUREMENT} points in "
            f"[{delete_start.isoformat()}, {delete_stop.isoformat()})"
        )
    if not args.write:
        print(f"dry run: would write {len(points)} points to {bucket}")
        return 0

    warning = ConfigValidator.validate_write(
        bucket=bucket,
        fields=dict.fromkeys(FIELD_NAMES, 0.0),
        strict_mode=ConfigValidator.get_strict_mode(),
    )
    if warning:
        logger.warning(warning)
    influx = influx or InfluxClient(config)
    if args.delete_range:
        delete_range(config, influx, delete_start, delete_stop)
    try:
        write_rows(influx, bucket, config.influxdb_org, points)
    except Exception:
        if args.delete_range:
            print("the range is deleted and the write failed: run again", file=sys.stderr)
        raise
    return 0


def main(argv: Optional[list] = None) -> int:
    args = parse_arguments(argv)
    try:
        return run(args)
    except (ExportError, ConfigValidationError, ValueError, OSError, csv.Error) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
