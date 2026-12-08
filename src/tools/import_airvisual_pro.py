#!/usr/bin/env python
"""Import the AirVisual Pro history (airvisual_pro_10s.parquet) into InfluxDB.

Dry run by default. The rows are keyed by their time, the same key as the live logger
writes, so a second run, or an overlap with the logger, only overwrites equal points.
The parquet file is read on the dev machine, where pyarrow is installed by hand: the
Pi needs no parquet, and without pyarrow pandas stops with its ImportError.
"""

import argparse
import datetime
import math
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Optional

import pandas as pd

from src.common.config import get_config
from src.common.config_validator import ConfigValidationError, ConfigValidator
from src.common.influx_client import InfluxClient
from src.common.logger import setup_logger
from src.data_collection.airvisual_config import parse_utc
from src.data_collection.airvisual_pro import validate_settings
from src.data_collection.airvisual_pro_rows import FIELD_NAMES, make_point

logger = setup_logger(__name__)

BATCH_SIZE = 5000
GAP_S = 3600
GAPS_SHOWN = 15
# A progress line every this many batches: the whole file is about 1900
PROGRESS_EVERY = 20


class ParquetError(Exception):
    """The file or the arguments cannot be used; the message says why."""


def load_frame(path: Path, start: Optional[datetime.datetime], stop: Optional[datetime.datetime]):
    """The rows in [start, stop) sorted by time, with the stored fields only. The index is
    the UTC time; a duplicate time keeps its last row, as the parser of the file does."""
    frame: Any = pd.read_parquet(path)
    if not isinstance(frame.index, pd.DatetimeIndex):
        raise ParquetError(f"{path}: the index is not a time")
    if frame.index.tz is None:
        raise ParquetError(f"{path}: the time index has no time zone")
    known = [name for name in FIELD_NAMES if name in frame.columns]
    if not known:
        raise ParquetError(f"{path} has none of the columns: {', '.join(FIELD_NAMES)}")
    frame = frame[known].sort_index()
    frame = frame.loc[~frame.index.duplicated(keep="last")]
    if start is not None:
        frame = frame.loc[frame.index >= start]
    if stop is not None:
        frame = frame.loc[frame.index < stop]
    return frame.dropna(how="all")


def row_fields(columns: list, values: Any) -> dict:
    """The fields of a row, a NaN left out."""
    return {name: float(value) for name, value in zip(columns, values) if not math.isnan(value)}


def build_points(frame: Any, location: str) -> list:
    """One point per row, the same input giving the same points."""
    columns = list(frame.columns)
    # The parquet file keeps its own unit (ms), so convert before taking the integer
    stamps = frame.index.as_unit("s").astype("int64")
    return [
        make_point(int(stamp), row_fields(columns, values), location)
        for stamp, values in zip(stamps, frame.to_numpy(dtype="float64"))
    ]


def batches(frame: Any, location: str) -> Iterator[list]:
    """The points in batches of BATCH_SIZE; only one batch is built at a time."""
    for first in range(0, len(frame), BATCH_SIZE):
        yield build_points(frame.iloc[first : first + BATCH_SIZE], location)


def summarize(frame: Any) -> list:
    """The dry run report, one line each."""
    if len(frame) == 0:
        return ["rows to import: 0"]
    lines = [
        f"rows to import: {len(frame)}",
        f"span: {frame.index[0].isoformat()} to {frame.index[-1].isoformat()}",
    ]
    steps = frame.index.to_series().diff().dt.total_seconds()
    gaps = steps[steps > GAP_S]
    lines.append(f"gaps over {GAP_S // 3600} h: {len(gaps)}")
    for end, seconds in gaps.sort_values(ascending=False).head(GAPS_SHOWN).items():
        lines.append(
            f"  {(end - datetime.timedelta(seconds=seconds)).isoformat()} -> {end.isoformat()}"
        )
    counts = Counter({name: int(frame[name].notna().sum()) for name in frame.columns})
    lines.append("rows per field: " + ", ".join(f"{n}={counts[n]}" for n in frame.columns))
    return lines


def write_batches(influx: InfluxClient, bucket: str, org: str, frame: Any, location: str) -> None:
    written = 0
    for number, points in enumerate(batches(frame, location), start=1):
        influx.write_with_retry(bucket=bucket, org=org, record=points)
        written += len(points)
        if number % PROGRESS_EVERY == 0 or written == len(frame):
            print(f"wrote {written} of {len(frame)}")


def parse_arguments(argv: Optional[list]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Import the AirVisual Pro 10 s history (dry run by default)"
    )
    parser.add_argument("parquet", type=Path, help="airvisual_pro_10s.parquet")
    parser.add_argument("--write", action="store_true", help="Write to InfluxDB")
    parser.add_argument("--from", dest="start", help="First time to import, ISO time (UTC)")
    parser.add_argument("--to", dest="stop", help="End of the range, exclusive, ISO time (UTC)")
    args = parser.parse_args(argv)
    try:
        args.start = parse_utc(args.start) if args.start else None
        args.stop = parse_utc(args.stop) if args.stop else None
    except ValueError as error:
        parser.error(str(error))
    if args.start and args.stop and args.start >= args.stop:
        parser.error("--from must be before --to")
    return args


def run(args: argparse.Namespace) -> int:
    config = get_config()
    location = validate_settings(config.airvisual_pro_section)["location"]
    frame = load_frame(args.parquet, args.start, args.stop)
    for line in summarize(frame):
        print(line)
    if len(frame) == 0:
        raise ParquetError("no rows to import in the range")
    bucket = config.influxdb_bucket_air_quality
    if not args.write:
        print(f"dry run: would write {len(frame)} points to {bucket}")
        return 0
    warning = ConfigValidator.validate_write(
        bucket=bucket,
        fields=dict.fromkeys(FIELD_NAMES, 0.0),
        strict_mode=ConfigValidator.get_strict_mode(),
    )
    if warning:
        logger.warning(warning)
    influx = InfluxClient(config)
    try:
        write_batches(influx, bucket, config.influxdb_org, frame, location)
    finally:
        influx.client.close()
    return 0


def main(argv: Optional[list] = None) -> int:
    args = parse_arguments(argv)
    try:
        return run(args)
    except (ParquetError, ConfigValidationError, ValueError, OSError, ImportError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
