#!/usr/bin/env python
"""Report from the logger's poll sweep: when is a reading in the IQAir API?

Reads the `airvisual_poll` points (and the stamp second of the minute
readings) from the air quality bucket and prints, per 5 s of poll second,
how often the newest minute was already out, the availability delay D
(from the reading's stamp until it is in the API), and the `poll_second`
to set when `phase_mode` goes to `fixed`. Reads only; writes nothing.
"""

import argparse
import datetime
import math
import re
import statistics
import sys
from collections import Counter
from dataclasses import dataclass
from typing import Any, Optional

from src.common.config import get_config
from src.common.influx_client import InfluxClient
from src.common.logger import setup_logger
from src.data_collection.airvisual_config import PHASE_MODES
from src.data_collection.airvisual_readings import MEASUREMENT, POLL_MEASUREMENT
from src.data_collection.airvisual_schedule import CADENCE_NIGHT

logger = setup_logger(__name__)

MINUTE_S = 60
BIN_S = 5
# A reading this far past the stamp is out of the model: the device stalled or uploads in batches
MAX_AGE_S = 2 * MINUTE_S
STALL_S = 10 * MINUTE_S
# The sweep gives about 36 tests a day per bin; fewer than this in a bin is too thin to trust
MIN_BIN_TESTS = 30
MIN_POLLS = 100
RECOMMEND_QUANTILE = 0.99
QUANTILES = (0.5, 0.95, 0.99)
# poll_second = stamp + D99 + this margin, rounded up to BIN_S
MARGIN_S = 5
OLD_SHARE_WARN = 0.05
# The age histogram has 10 s bins; a peak is a run of bins over half the largest
AGE_BIN_S = 10
PEAK_LEVEL = 0.5
GAP_LEVEL = 0.2
MIN_POLLS_FOR_SHAPE = 300
# X-RateLimit-Remaining rising by this much between two polls is a window reset
RESET_JUMP = 10
RESET_SPREAD_MIN = 5
# A jump over a longer gap (night poll, 429 back-off) says nothing about the minute of the reset
RESET_MAX_GAP_S = 400
BUCKET_PATTERN = re.compile(r"^[A-Za-z0-9_]+$")
DEFAULT_DAYS = 3
MAX_DAYS = 400


class ReportError(Exception):
    """The data or the arguments cannot be used; the message says why."""


@dataclass(frozen=True)
class Poll:
    """One API call, from its airvisual_poll point."""

    time_s: float
    http_status: int
    cadence: int
    fetch_ms: float
    slot_error_s: float
    age_s: Optional[float]
    clock_skew_s: Optional[float]
    got_new_minute: Optional[bool]
    rate_remaining: Optional[int]


def poll_from_values(time_s: float, values: dict) -> Poll:
    """A Poll from a pivoted query row; a missing required field raises ReportError."""
    for key in ("http_status", "cadence", "fetch_ms", "slot_error_s"):
        if key not in values or values[key] is None:
            raise ReportError(f"airvisual_poll point at {time_s:.0f} lacks the field '{key}'")

    def optional(key: str) -> Optional[Any]:
        return values[key] if key in values and values[key] is not None else None

    new_minute = optional("got_new_minute")
    remaining = optional("rate_remaining")
    return Poll(
        time_s=time_s,
        http_status=int(values["http_status"]),
        cadence=int(values["cadence"]),
        fetch_ms=float(values["fetch_ms"]),
        slot_error_s=float(values["slot_error_s"]),
        age_s=optional("newest_age_s"),
        clock_skew_s=optional("clock_skew_s"),
        got_new_minute=None if new_minute is None else bool(new_minute),
        rate_remaining=None if remaining is None else int(remaining),
    )


def availability_tests(ages: list) -> tuple:
    """(tests, negative, old, stalled): tests are (x, available) with x the seconds after a stamp.

    The newest reading was out at its age. Each stamp a minute or more after it
    was not out yet, at age - 60, age - 120 and so on down to 0. A negative age
    (a wrong clock) or one of STALL_S or more (a stalled device) is left out and
    counted. `old` counts the ages of MAX_AGE_S or more, used or not."""
    tests = []
    negative = old = stalled = 0
    for age in ages:
        old += age >= MAX_AGE_S
        if age < 0:
            negative += 1
        elif age >= STALL_S:
            stalled += 1
        else:
            tests.extend((x, False) for x in _earlier_stamps(age))
            tests.append((age, True))
    return tests, negative, old, stalled


def _earlier_stamps(age: float) -> list:
    return [age - MINUTE_S * step for step in range(1, int(age // MINUTE_S) + 1)]


def bin_tests(tests: list) -> dict:
    """{bin index: (tests, available)} with bins of BIN_S seconds."""
    counts: dict = {}
    for x, available in tests:
        index = int(x // BIN_S)
        seen, out = counts[index] if index in counts else (0, 0)
        counts[index] = (seen + 1, out + int(available))
    return counts


def isotonic(values: list, weights: list) -> list:
    """The non-decreasing fit of `values` (pool adjacent violators)."""
    blocks: list = []
    for value, weight in zip(values, weights):
        blocks.append([value * weight, weight, 1])
        while len(blocks) > 1 and blocks[-2][0] / blocks[-2][1] > blocks[-1][0] / blocks[-1][1]:
            top = blocks.pop()
            blocks[-1][0] += top[0]
            blocks[-1][1] += top[1]
            blocks[-1][2] += top[2]
    fitted: list = []
    for total, weight, size in blocks:
        fitted.extend([total / weight] * size)
    return fitted


def availability_cdf(counts: dict) -> dict:
    """{bin index: P(reading out by the bin), non-decreasing}."""
    indexes = sorted(counts)
    shares = [counts[i][1] / counts[i][0] for i in indexes]
    fitted = isotonic(shares, [counts[i][0] for i in indexes])
    return dict(zip(indexes, fitted))


def delay_quantile(cdf: dict, level: float) -> Optional[int]:
    """D at `level` in whole seconds, rounded up: the cdf is taken at the middle of its
    bins, starting from 0 at the stamp, and interpolated. None when no bin reaches it."""
    before_x, before_p = 0.0, 0.0
    for index in sorted(cdf):
        x = (index + 0.5) * BIN_S
        if cdf[index] >= level:
            if cdf[index] == before_p:
                return int(math.ceil(before_x))
            return int(
                math.ceil(before_x + (x - before_x) * (level - before_p) / (cdf[index] - before_p))
            )
        before_x, before_p = x, cdf[index]
    return None


def recommend_poll_second(stamp_s: int, d99_s: int) -> int:
    """The second in the minute, a margin after D99 and rounded up to BIN_S."""
    wanted = stamp_s + d99_s + MARGIN_S
    return int(math.ceil(wanted / BIN_S) * BIN_S) % MINUTE_S


def age_peaks(ages: list) -> int:
    """The number of separate peaks in the age histogram: runs of bins at
    least PEAK_LEVEL of the largest, split by a bin under GAP_LEVEL of it."""
    if not ages:
        return 0
    counts = Counter(int(age // AGE_BIN_S) for age in ages if 0 <= age < MAX_AGE_S)
    if not counts:
        return 0
    top = max(counts.values())
    peaks = 0
    inside = False
    for index in range(min(counts), max(counts) + 1):
        count = counts[index] if index in counts else 0
        if count >= PEAK_LEVEL * top:
            if not inside:
                peaks += 1
            inside = True
        elif count < GAP_LEVEL * top:
            inside = False
    return peaks


def rate_resets(polls: list) -> list:
    """The minute of the hour (UTC) of each poll that saw Remaining jump up."""
    ordered = sorted(
        (p for p in polls if p.rate_remaining is not None), key=lambda poll: poll.time_s
    )
    minutes = []
    for earlier, later in zip(ordered, ordered[1:]):
        gap_s = later.time_s - earlier.time_s
        if gap_s <= RESET_MAX_GAP_S and later.rate_remaining - earlier.rate_remaining >= RESET_JUMP:
            when = datetime.datetime.fromtimestamp(later.time_s, tz=datetime.timezone.utc)
            minutes.append(when.minute)
    return minutes


def circular_center(minutes: list) -> int:
    """The minute of the hour closest to all the others, the hour being a circle."""
    return min(minutes, key=lambda m: sum(min((m - n) % 60, (n - m) % 60) for n in minutes))


def circular_spread(minutes: list) -> int:
    """The largest distance, in minutes, from the center minute of the hour."""
    center = circular_center(minutes)
    return max(min((m - center) % 60, (center - m) % 60) for m in minutes)


def window_verdict(minutes: list) -> str:
    if not minutes:
        return "no reset of Remaining seen: a sliding window, or under an hour of data"
    if len(minutes) >= 3 and circular_spread(minutes) <= RESET_SPREAD_MIN:
        return f"fixed hourly window: Remaining resets near minute {circular_center(minutes):02d} (UTC)"
    return f"{len(minutes)} resets seen, not at one minute of the hour: window type unclear"


def percentile(values: list, share: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))]


def _table_lines(used: list, counts: dict, cdf: dict, stamp_s: int) -> list:
    """One row per bin of seconds after the stamp, headed by the poll second it means."""
    lines = ["poll second   after stamp   tests  P(out)  new min  fetch ms  |slot err| s"]
    by_bin: dict = {}
    for poll in used:
        if 0 <= poll.age_s < MAX_AGE_S:
            by_bin.setdefault(int((poll.age_s % MINUTE_S) // BIN_S), []).append(poll)
    # Bins past a minute repeat the poll seconds of the first minute: one row per poll second
    for index in sorted(i for i in counts if i < MINUTE_S // BIN_S):
        low = index * BIN_S
        second = (stamp_s + low) % MINUTE_S
        group = by_bin[index] if index in by_bin else []
        new_share = [p.got_new_minute for p in group if p.got_new_minute is not None]
        fetch = f"{statistics.median(p.fetch_ms for p in group):8.0f}" if group else "       -"
        slot = (
            f"{statistics.median(abs(p.slot_error_s) for p in group):7.2f}" if group else "      -"
        )
        new_text = f"{100 * sum(new_share) / len(new_share):6.0f}%" if new_share else "      -"
        lines.append(
            f"{second:3d}-{(second + BIN_S) % MINUTE_S:02d} s    {low:3d}-{low + BIN_S:3d} s"
            f"  {counts[index][0]:6d}  {cdf[index]:6.2f} {new_text} {fetch}  {slot}"
        )
    return lines


def _timing_lines(used: list) -> list:
    fetches = [p.fetch_ms for p in used]
    slots = [abs(p.slot_error_s) for p in used]
    lines = [
        f"fetch ms: median {statistics.median(fetches):.0f}, 95th {percentile(fetches, 0.95):.0f}",
        f"slot error s: median {statistics.median(slots):.2f}, max {max(slots):.2f}",
    ]
    skews = [p.clock_skew_s for p in used if p.clock_skew_s is not None]
    if skews:
        lines.append(
            f"clock skew s (server minus Pi, Date header has 1 s steps): "
            f"median {statistics.median(skews):.1f}, range {min(skews):.0f} to {max(skews):.0f}"
        )
    return lines


def _warning_lines(used: list, counts: dict, too_old: int) -> list:
    lines = []
    thin = [i for i in range(MINUTE_S // BIN_S) if i not in counts or counts[i][0] < MIN_BIN_TESTS]
    if thin:
        lines.append(f"warning: bins under {MIN_BIN_TESTS} tests: {thin}; run the sweep longer")
    if len(used) < MIN_POLLS:
        lines.append(f"warning: only {len(used)} polls, under {MIN_POLLS}")
    old_share = too_old / len(used)
    if old_share > OLD_SHARE_WARN:
        lines.append(
            f"warning: {100 * old_share:.0f} % of the polls found a newest reading "
            f"{MAX_AGE_S} s old or more: batched uploads or a stalled device"
        )
    if len(used) >= MIN_POLLS_FOR_SHAPE and age_peaks([p.age_s for p in used]) > 1:
        lines.append("warning: the age histogram has several peaks: batched uploads")
    return lines


def _rate_lines(polls: list) -> list:
    lines = [f"rate limit window: {window_verdict(rate_resets(polls))}"]
    remaining = [p.rate_remaining for p in polls if p.rate_remaining is not None]
    if remaining:
        lines.append(f"X-RateLimit-Remaining: lowest {min(remaining)}, highest {max(remaining)}")
    return lines


def _count_lines(polls: list, answered: list, used: list, include_night: bool) -> list:
    return [
        f"polls: {len(polls)}, with a reading: {len(answered)}, used: {len(used)}"
        f"{'' if include_night else ' (night polls left out)'}",
        f"HTTP 429 replies: {sum(p.http_status == 429 for p in polls)}"
        f", other errors: {sum(p.http_status not in (200, 429) for p in polls)}",
    ]


def _delay_lines(cdf: dict, stamp_s: int) -> list:
    lines = []
    for level in QUANTILES:
        delay = delay_quantile(cdf, level)
        lines.append(
            f"D{round(100 * level)}: {'not reached' if delay is None else f'{delay} s'}"
            " after the stamp"
        )
    d99 = delay_quantile(cdf, RECOMMEND_QUANTILE)
    if d99 is None:
        return lines + ["no recommendation: D99 is not reached"]
    lines.append(f"recommended poll_second: {recommend_poll_second(stamp_s, d99)}")
    if d99 >= MINUTE_S:
        lines.append("warning: D99 is a minute or more: that poll second gets the minute before")
    return lines


def format_report(polls: list, stamp_s: int, include_night: bool) -> list:
    """The report lines; raises ReportError when no poll is usable."""
    answered = [p for p in polls if p.http_status == 200 and p.age_s is not None]
    used = [p for p in answered if include_night or p.cadence != CADENCE_NIGHT]
    if not used:
        raise ReportError("no poll with a reading in the range")
    lines = _count_lines(polls, answered, used, include_night)
    lines.append(f"stamp second of the readings: {stamp_s}")
    tests, negative, old, stalled = availability_tests([p.age_s for p in used])
    if negative or stalled:
        lines.append(f"left out: {negative} negative ages, {stalled} ages of {STALL_S} s or more")
    counts = bin_tests(tests)
    cdf = availability_cdf(counts)
    lines += ["", *_table_lines(used, counts, cdf, stamp_s)]
    lines += _warning_lines(used, counts, old)
    lines += ["", *_delay_lines(cdf, stamp_s), *_timing_lines(used)]
    lines.append(
        "note: D is measured from the fetch start, so it is low by about half the fetch time"
    )
    return lines + _rate_lines(polls)


def _flux_time(when: datetime.datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_polls(
    influx: Any,
    bucket: str,
    start: datetime.datetime,
    stop: datetime.datetime,
    phase_mode: str,
) -> list:
    """The poll points of one phase_mode in [start, stop), oldest first."""
    query = (
        f'from(bucket: "{bucket}") |> range(start: {_flux_time(start)}, stop: {_flux_time(stop)})'
        f' |> filter(fn: (r) => r._measurement == "{POLL_MEASUREMENT}"'
        f' and r.phase_mode == "{phase_mode}")'
        ' |> pivot(rowKey: ["_time"], columnKey: ["_field"], valueColumn: "_value")'
    )
    polls = [
        poll_from_values(record.get_time().timestamp(), record.values)
        for table in influx.query_with_retry(query)
        for record in table.records
    ]
    return sorted(polls, key=lambda poll: poll.time_s)


def fetch_stamp_second(
    influx: Any, bucket: str, start: datetime.datetime, stop: datetime.datetime
) -> int:
    """The most common stamp second of the stored readings in [start, stop)."""
    query = (
        f'from(bucket: "{bucket}") |> range(start: {_flux_time(start)}, stop: {_flux_time(stop)})'
        f' |> filter(fn: (r) => r._measurement == "{MEASUREMENT}" and r._field == "stamp_s")'
    )
    seconds = Counter(
        int(record.get_value())
        for table in influx.query_with_retry(query)
        for record in table.records
    )
    if not seconds:
        raise ReportError(f"no {MEASUREMENT} readings with stamp_s in {bucket} in the range")
    stamp, count = seconds.most_common(1)[0]
    if count < sum(seconds.values()):
        logger.warning(f"stamp_s is not the same on every reading: {dict(seconds)}")
    return stamp


def parse_arguments(argv: Optional[list]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Report the availability delay of the IQAir device API from the poll sweep"
    )
    parser.add_argument("--bucket", help="Bucket to read; default INFLUXDB_BUCKET_AIR_QUALITY")
    parser.add_argument("--phase-mode", choices=PHASE_MODES, default="sweep")
    parser.add_argument("--from", dest="start", help="First time, ISO (UTC); default --days back")
    parser.add_argument("--to", dest="stop", help="End time, exclusive, ISO (UTC); default now")
    parser.add_argument("--days", type=float, default=DEFAULT_DAYS, help="Days back from the end")
    parser.add_argument("--include-night", action="store_true", help="Also use the night polls")
    args = parser.parse_args(argv)
    if args.bucket is not None and not BUCKET_PATTERN.fullmatch(args.bucket):
        parser.error("--bucket may hold letters, digits and underscores only")
    if not math.isfinite(args.days) or not 0 < args.days <= MAX_DAYS:
        parser.error(f"--days must be above 0 and at most {MAX_DAYS}")
    return args


def time_range(args: argparse.Namespace, now: datetime.datetime) -> tuple:
    """(start, stop) in UTC from the arguments; an ISO time without an offset is an error."""
    stop = _parse_utc(args.stop) if args.stop else now
    start = _parse_utc(args.start) if args.start else stop - datetime.timedelta(days=args.days)
    if start >= stop:
        raise ReportError("the start must be before the end")
    return start, stop


def _parse_utc(text: str) -> datetime.datetime:
    parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ReportError(f"time '{text}' has no UTC offset or Z")
    return parsed.astimezone(datetime.timezone.utc)


def run(args: argparse.Namespace) -> int:
    config = get_config()
    bucket = args.bucket if args.bucket is not None else config.influxdb_bucket_air_quality
    start, stop = time_range(args, datetime.datetime.now(datetime.timezone.utc))
    influx = InfluxClient(config)
    try:
        polls = fetch_polls(influx, bucket, start, stop, args.phase_mode)
        stamp_s = fetch_stamp_second(influx, bucket, start, stop)
    finally:
        influx.client.close()
    print(
        f"bucket {bucket}, {start.isoformat()} to {stop.isoformat()}, phase_mode {args.phase_mode}"
    )
    for line in format_report(polls, stamp_s, args.include_night):
        print(line)
    return 0


def main(argv: Optional[list] = None) -> int:
    args = parse_arguments(argv)
    try:
        return run(args)
    except (ReportError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
