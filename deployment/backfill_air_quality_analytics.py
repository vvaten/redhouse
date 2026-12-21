#!/usr/bin/env python3
"""Fill the air quality fields of the analytics tiers over a past range.

Writes only the aq_* fields, at the start of the windows that already have an
analytics point; InfluxDB merges them into that point. The values come from the
same queries as the live tiers. A dry run by default: --write writes.

Usage:
    python -u deployment/backfill_air_quality_analytics.py
    python -u deployment/backfill_air_quality_analytics.py --tier 1hour --write
    python -u deployment/backfill_air_quality_analytics.py --start 2025-11-27 --end 2026-01-01
"""

import argparse
import datetime
import sys
from pathlib import Path
from typing import Optional

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.aggregation import air_quality_fields  # noqa: E402
from src.common.config import get_config  # noqa: E402
from src.common.influx_client import InfluxClient  # noqa: E402

UTC = datetime.timezone.utc
DAY = datetime.timedelta(days=1)
# The first AirVisual Pro row; the Outdoor starts later
FIRST_DATA = datetime.datetime(2023, 9, 5, tzinfo=UTC)
TIER_MINUTES = {"15min": 15, "1hour": 60}


def tier_bucket(config, tier: str) -> str:
    if tier == "15min":
        return config.influxdb_bucket_analytics_15min
    return config.influxdb_bucket_analytics_1hour


def fill_day(client: InfluxClient, config, tier: str, start, stop, write: bool) -> str:
    """Fill one day of one tier; the report line of the day."""
    bucket = tier_bucket(config, tier)
    with_air, existing, points = air_quality_fields.refresh_range(
        client, config, bucket, start, stop, TIER_MINUTES[tier], write
    )
    verb = "written" if write else "to write"
    return (
        f"  {start.date().isoformat()}: {with_air} air quality windows, "
        f"{existing} analytics windows, {points} {verb}"
    )


def fill_tier(client: InfluxClient, config, tier: str, start, end, write: bool) -> int:
    """Fill a tier day by day; the number of days that failed. A failed day does not stop
    the run: the report names it, to rerun alone."""
    failed = 0
    day = start
    while day < end:
        stop = min(day + DAY, end)
        try:
            print(fill_day(client, config, tier, day, stop, write), flush=True)
        except Exception as error:
            print(f"  ERROR {day.date().isoformat()}: {type(error).__name__}: {error}")
            failed += 1
        day = stop
    return failed


def floor_to(moment: datetime.datetime, minutes: int) -> datetime.datetime:
    """The start of the window that holds `moment`."""
    step = minutes * 60
    return datetime.datetime.fromtimestamp(int(moment.timestamp()) // step * step, UTC)


def parse_time(text: str) -> datetime.datetime:
    """A date or an ISO time; a naive value is UTC. Python 3.9 on the Pi reads no "Z"."""
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    moment = datetime.datetime.fromisoformat(text)
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def parse_args(argv: Optional[list]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--tier", choices=("15min", "1hour", "both"), default="both")
    parser.add_argument(
        "--start", type=parse_time, default=FIRST_DATA, help="UTC, default 2023-09-05"
    )
    parser.add_argument("--end", type=parse_time, default=None, help="UTC, default now")
    parser.add_argument("--write", action="store_true", help="Write; without it a dry run")
    return parser.parse_args(argv)


def run(args: argparse.Namespace, client: InfluxClient, config, now: datetime.datetime) -> int:
    tiers = ("15min", "1hour") if args.tier == "both" else (args.tier,)
    print("WRITE" if args.write else "DRY RUN: nothing is written")
    failed = 0
    for tier in tiers:
        minutes = TIER_MINUTES[tier]
        start = floor_to(args.start, minutes)
        # Only complete windows: the live tier writes the window that runs now
        end = floor_to(args.end if args.end is not None else now, minutes)
        print(f"\n{tier}: {start.isoformat()} -> {end.isoformat()}")
        failed += fill_tier(client, config, tier, start, end, args.write)
    if failed:
        print(f"\n{failed} days failed: rerun them with --start and --end")
        return 1
    print("\nDone.")
    return 0


def main(argv: Optional[list] = None) -> int:
    args = parse_args(argv)
    config = get_config()
    # A day of 10 s Pro rows takes longer than the 15 s default
    client = InfluxClient(config, timeout_ms=120_000)
    try:
        return run(args, client, config, datetime.datetime.now(UTC))
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
