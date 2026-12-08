#!/usr/bin/env python
"""Replay the smoke detector over an AirVisual Outdoor minutely export.

Offline and read only. Reports the would-hold events, the disagreement of the
unit's two PM sensors, the fog numbers and the share of a plume that a stop
after N minutes avoids, so the owner can tune the threshold and the fog rule
(design 12 sections 6.1 and 10).
"""

import argparse
import csv
import datetime
import statistics
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from src.common.config import get_config
from src.common.local_time import HELSINKI
from src.control.smoke_detector import (
    REASON_FOG,
    REASON_THIN,
    REASON_TRIGGER,
    Reading,
    SmokeSettings,
    evaluate_reading,
)
from src.data_collection.airvisual_config import location_at, validate_air_quality_section
from src.tools.import_airvisual_export import ExportError, parse_export

MINUTE = datetime.timedelta(minutes=1)
# Candidate minutes more than this apart belong to different events
EVENT_SPLIT = datetime.timedelta(minutes=30)
# A plume's excess is counted until this long after its last high minute
EVENT_TAIL = datetime.timedelta(minutes=10)
BIG_PEAK_UG = 100.0
INDOOR_LOCATION = "indoor"
AVOIDED_DELAYS_MIN = (1, 2, 3, 4)
HUMIDITY_BINS = ((0.0, 80.0), (80.0, 90.0), (90.0, 95.0), (95.0, float("inf")))
SWEEP_EXCESS_UG = (10.0, 15.0, 20.0, 30.0, 50.0)
SWEEP_FOG_HUMIDITY = (90.0, 95.0, 98.0, 101.0)  # 101: the fog rule off
LISTED_PEAKS = 30


@dataclass(frozen=True)
class Minute:
    """One export row: the detector's reading plus the two sensors."""

    reading: Reading
    location: str
    pm25_a: Optional[float]
    pm25_b: Optional[float]


def load_minutes(path: Path, locations: tuple) -> tuple:
    """(minutes outside the indoor period sorted by time, rows without PM2.5, indoor rows)."""
    rows, _, _ = parse_export(path)
    minutes = []
    no_pm25 = 0
    indoor = 0
    for ts, fields in rows:
        location = location_at(ts, locations)
        if location == INDOOR_LOCATION:
            indoor += 1
            continue
        if "pm25" not in fields:
            no_pm25 += 1
            continue
        humidity = fields["humidity"] if "humidity" in fields else None
        minutes.append(
            Minute(
                Reading(ts=ts, pm25=fields["pm25"], humidity=humidity),
                location,
                fields["pm25_a"] if "pm25_a" in fields else None,
                fields["pm25_b"] if "pm25_b" in fields else None,
            )
        )
    return minutes, no_pm25, indoor


def run_detector(minutes: list, settings: SmokeSettings) -> list:
    """The decision on every minute, each judged at the moment of its own reading."""
    readings = [minute.reading for minute in minutes]
    return [
        evaluate_reading(readings, index, reading.ts, settings)
        for index, reading in enumerate(readings)
    ]


def group_events(minutes: list, decisions: list) -> list:
    """Events: candidate minutes (trigger or fog skip) split by gaps over EVENT_SPLIT.

    An event is a dict with its candidate minute indexes, the trigger
    indexes among them and the peak PM2.5 from the first to the last one.
    """
    events: list = []
    last_ts = None
    for index, decision in enumerate(decisions):
        if decision.reason not in (REASON_TRIGGER, REASON_FOG):
            continue
        if last_ts is None or decision.ts - last_ts > EVENT_SPLIT:
            events.append({"candidates": [], "triggers": []})
        events[-1]["candidates"].append(index)
        if decision.trigger:
            events[-1]["triggers"].append(index)
        last_ts = decision.ts
    for event in events:
        first, last = event["candidates"][0], event["candidates"][-1]
        event["peak"] = max(minute.reading.pm25 for minute in minutes[first : last + 1])
    return events


def median_or_none(values: list) -> Optional[float]:
    return statistics.median(values) if values else None


def percentile(values: list, fraction: float) -> Optional[float]:
    """Nearest-rank percentile; None for an empty list."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(fraction * len(ordered)))]


def avoided_shares(minutes: list, decisions: list, event: dict) -> Optional[dict]:
    """Per delay N, the share of the plume's excess that a stop N min after the
    first trigger minute avoids. None when the event never triggers."""
    if not event["triggers"]:
        return None
    first = event["triggers"][0]
    base = decisions[first].base
    start_ts = minutes[first].reading.ts
    end_ts = minutes[event["candidates"][-1]].reading.ts + EVENT_TAIL
    excess_by_offset = {}
    for minute in minutes[first:]:
        if minute.reading.ts > end_ts:
            break
        offset = int((minute.reading.ts - start_ts) / MINUTE)
        excess_by_offset[offset] = max(0.0, minute.reading.pm25 - base)
    total = sum(excess_by_offset.values())
    if total <= 0:
        return None
    return {
        delay: sum(v for offset, v in excess_by_offset.items() if offset >= delay) / total
        for delay in AVOIDED_DELAYS_MIN
    }


def local_period(ts: datetime.datetime, day_start: datetime.time, day_end: datetime.time) -> str:
    """day (the logger's day window), evening (until 01:00) or night."""
    local = ts.astimezone(HELSINKI).time()
    if day_start <= local < day_end:
        return "day"
    return "evening" if local >= day_end or local < datetime.time(1, 0) else "night"


def persists(minutes: list, event: dict) -> bool:
    """True when the minute after the event's first trigger also triggers."""
    next_ts = minutes[event["triggers"][0]].reading.ts + MINUTE
    return any(minutes[i].reading.ts == next_ts for i in event["triggers"])


def summarize_events(minutes: list, decisions: list, events: list, day_window: tuple) -> dict:
    """The would-hold counts: all, large, by site, by time of day, one-minute blips."""
    triggered = [e for e in events if e["triggers"]]
    by_location: dict = {}
    by_period = {"day": 0, "evening": 0, "night": 0}
    blip_peaks = []
    shares: dict = {delay: [] for delay in AVOIDED_DELAYS_MIN}
    big_shares: dict = {delay: [] for delay in AVOIDED_DELAYS_MIN}
    for event in triggered:
        first = event["triggers"][0]
        location = minutes[first].location
        by_location[location] = by_location.get(location, 0) + 1
        by_period[local_period(minutes[first].reading.ts, *day_window)] += 1
        if not persists(minutes, event):
            blip_peaks.append(event["peak"])
        avoided = avoided_shares(minutes, decisions, event)
        if avoided is None:
            continue
        for delay, share in avoided.items():
            shares[delay].append(share)
            if event["peak"] >= BIG_PEAK_UG:
                big_shares[delay].append(share)
    return {
        "candidate_events": len(events),
        "would_hold_events": len(triggered),
        "would_hold_big_events": sum(e["peak"] >= BIG_PEAK_UG for e in triggered),
        "would_hold_by_location": by_location,
        "would_hold_by_period": by_period,
        "would_hold_without_persistence": len(blip_peaks),
        "one_minute_peaks": sorted(blip_peaks, reverse=True),
        "avoided_median": {d: median_or_none(v) for d, v in shares.items()},
        "avoided_median_big": {d: median_or_none(v) for d, v in big_shares.items()},
        "avoided_worst_tenth_big": {d: percentile(v, 0.10) for d, v in big_shares.items()},
    }


def summarize_sensors(minutes: list, decisions: list, events: list, settings: SmokeSettings):
    """The disagreement of the unit's two PM sensors, overall and at the events."""
    both = [m for m in minutes if m.pm25_a is not None and m.pm25_b is not None]
    diffs = [abs(m.pm25_a - m.pm25_b) for m in both]
    result = {
        "minutes_with_both": len(both),
        "abs_diff_median": median_or_none(diffs),
        "abs_diff_p95": percentile(diffs, 0.95),
        "abs_diff_p99": percentile(diffs, 0.99),
        "events_both_over": 0,
        "events_one_over": 0,
        "events_neither_over": 0,
        "events_unknown": 0,
        "one_over_peaks": [],
    }
    for event in events:
        if not event["triggers"]:
            continue
        first = event["triggers"][0]
        minute, decision = minutes[first], decisions[first]
        if minute.pm25_a is None or minute.pm25_b is None:
            result["events_unknown"] += 1
            continue
        over = [
            minute.pm25_a - decision.base > settings.excess_ug,
            minute.pm25_b - decision.base > settings.excess_ug,
        ]
        if all(over):
            result["events_both_over"] += 1
        elif any(over):
            result["events_one_over"] += 1
            result["one_over_peaks"].append(event["peak"])
        else:
            result["events_neither_over"] += 1
    return result


def humidity_bins(decisions: list, events: list) -> tuple:
    """(would-hold events per humidity bin at the first trigger, events without humidity)."""
    bins = {f"{low:g}-{high:g}": 0 for low, high in HUMIDITY_BINS[:-1]}
    bins[f"{HUMIDITY_BINS[-1][0]:g}+"] = 0
    names = list(bins)
    no_humidity = 0
    for event in events:
        if not event["triggers"]:
            continue
        humidity = decisions[event["triggers"][0]].humidity
        if humidity is None:
            no_humidity += 1
            continue
        for (low, high), name in zip(HUMIDITY_BINS, names):
            if low <= humidity < high:
                bins[name] += 1
    return bins, no_humidity


def summarize_fog(minutes: list, decisions: list, events: list, settings: SmokeSettings) -> dict:
    """How the fog rule acted: skipped minutes, events and the humidity of the rest."""
    skipped_events = [e for e in events if not e["triggers"]]
    partly = [e for e in events if e["triggers"] and len(e["triggers"]) < len(e["candidates"])]
    bins, no_humidity = humidity_bins(decisions, events)
    candidate_humidity = [
        d.humidity
        for d in decisions
        if d.reason in (REASON_TRIGGER, REASON_FOG) and d.humidity is not None
    ]
    return {
        "fog_humidity_minutes": sum(
            m.reading.humidity is not None and m.reading.humidity >= settings.fog_humidity
            for m in minutes
        ),
        "max_candidate_humidity": max(candidate_humidity) if candidate_humidity else None,
        "fog_skipped_minutes": sum(d.reason == REASON_FOG for d in decisions),
        "fully_skipped_events": len(skipped_events),
        "fully_skipped_peaks": sorted((e["peak"] for e in skipped_events), reverse=True),
        "partly_skipped_events": len(partly),
        "fog_check_without_reference_minutes": sum(d.fog_unknown for d in decisions),
        "triggered_events_by_humidity_at_first_trigger": bins,
        "triggered_events_without_humidity": no_humidity,
    }


def event_rows(minutes: list, decisions: list, events: list) -> list:
    """One dict per event, for the CSV."""
    rows = []
    for event in events:
        first = event["candidates"][0]
        lead = event["triggers"][0] if event["triggers"] else first
        minute, decision = minutes[lead], decisions[lead]
        rows.append(
            {
                "first_candidate_utc": minutes[first].reading.ts.isoformat(),
                "would_hold": bool(event["triggers"]),
                "location": minute.location,
                "candidate_minutes": len(event["candidates"]),
                "trigger_minutes": len(event["triggers"]),
                "peak": event["peak"],
                "base": decision.base,
                "humidity": decision.humidity,
                "pm25_a": minute.pm25_a,
                "pm25_b": minute.pm25_b,
            }
        )
    return rows


def analyze(minutes: list, settings: SmokeSettings, day_window: tuple) -> dict:
    """Run the detector once and gather every number the report needs."""
    decisions = run_detector(minutes, settings)
    events = group_events(minutes, decisions)
    result = summarize_events(minutes, decisions, events, day_window)
    result["minutes"] = len(minutes)
    result["thin_baseline_minutes"] = sum(d.reason == REASON_THIN for d in decisions)
    result["trigger_minutes"] = sum(d.trigger for d in decisions)
    result["sensors"] = summarize_sensors(minutes, decisions, events, settings)
    result["fog"] = summarize_fog(minutes, decisions, events, settings)
    result["event_rows"] = event_rows(minutes, decisions, events)
    return result


def sweep(minutes: list, day_window: tuple, fog_rise_ug: Optional[float] = None) -> list:
    """Events and would-holds for a grid of thresholds and fog humidity limits."""
    rows = []
    for excess in SWEEP_EXCESS_UG:
        for fog_humidity in SWEEP_FOG_HUMIDITY:
            settings = SmokeSettings(
                excess_ug=excess, fog_humidity=fog_humidity, fog_rise_ug=fog_rise_ug
            )
            result = analyze(minutes, settings, day_window)
            rows.append(
                {
                    "excess_ug": excess,
                    "fog_humidity": fog_humidity,
                    "would_hold_events": result["would_hold_events"],
                    "big_events": result["would_hold_big_events"],
                    "fully_skipped_events": result["fog"]["fully_skipped_events"],
                    "without_persistence": result["would_hold_without_persistence"],
                }
            )
    return rows


def _percent(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:.0%}"


def _number(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:.1f}"


def _peaks(values: list) -> str:
    return ", ".join(f"{p:.0f}" for p in values[:LISTED_PEAKS])


def format_report(result: dict, span: str, settings: SmokeSettings, skipped: tuple) -> list:
    """The report, one line each; `skipped` is (rows without PM2.5, indoor rows)."""
    sensors, fog = result["sensors"], result["fog"]
    lines = [
        f"smoke detector replay: {span}",
        f"settings: excess {settings.excess_ug:g} ug/m3 over the median of the previous "
        f"{settings.baseline_minutes} min (at least {settings.min_baseline_readings} readings), "
        f"fog at humidity >= {settings.fog_humidity:g} with a rise under "
        f"{settings.fog_rise_limit_ug:g} ug/m3 in {settings.fog_lookback_minutes} min",
        f"minutes replayed: {result['minutes']} (rows without PM2.5: {skipped[0]}, "
        f"indoor rows excluded: {skipped[1]}); thin baseline minutes: "
        f"{result['thin_baseline_minutes']}",
        "",
        "would-hold events (the detector acts on the first high minute)",
        f"  candidate events (over the excess limit): {result['candidate_events']}",
        f"  would-hold events: {result['would_hold_events']}, with a peak of "
        f"{BIG_PEAK_UG:g} or more: {result['would_hold_big_events']}",
        f"  trigger minutes: {result['trigger_minutes']}",
        "  by site: "
        + ", ".join(f"{k} {v}" for k, v in sorted(result["would_hold_by_location"].items())),
        "  by local time: "
        + ", ".join(f"{k} {v}" for k, v in result["would_hold_by_period"].items()),
        f"  fail the 2-minute persistence rule (no trigger at the next minute): "
        f"{result['would_hold_without_persistence']}",
        f"  their peaks: {_peaks(result['one_minute_peaks'])}",
        "",
        "share of excess PM2.5 avoided by a stop N min after the first trigger minute",
        "  delay: median all events / median peak>=100 / worst tenth peak>=100",
    ]
    for delay in AVOIDED_DELAYS_MIN:
        lines.append(
            f"  +{delay} min: {_percent(result['avoided_median'][delay])} / "
            f"{_percent(result['avoided_median_big'][delay])} / "
            f"{_percent(result['avoided_worst_tenth_big'][delay])}"
        )
    lines += [
        "",
        "sensor disagreement (the unit's two PM sensors, A and B)",
        f"  minutes with both: {sensors['minutes_with_both']}; |A-B| median "
        f"{_number(sensors['abs_diff_median'])}, p95 {_number(sensors['abs_diff_p95'])}, "
        f"p99 {_number(sensors['abs_diff_p99'])} ug/m3",
        f"  at the first trigger minute of each would-hold event: both sensors over the "
        f"limit {sensors['events_both_over']}, only one {sensors['events_one_over']}, "
        f"neither {sensors['events_neither_over']}, no sensor data {sensors['events_unknown']}",
        f"  peaks of the one-sensor events: {_peaks(sorted(sensors['one_over_peaks'], reverse=True))}",
        "",
        "fog rule",
        f"  minutes at or above the fog humidity: {fog['fog_humidity_minutes']}; highest "
        f"humidity of a candidate minute: {_number(fog['max_candidate_humidity'])}",
        f"  minutes skipped: {fog['fog_skipped_minutes']}; events never triggered because of "
        f"it: {fog['fully_skipped_events']}; events with some minutes skipped: "
        f"{fog['partly_skipped_events']}",
        f"  peaks of the fully skipped events: {_peaks(fog['fully_skipped_peaks'])}",
        f"  minutes where the fog check had no reference 3 min back (not skipped): "
        f"{fog['fog_check_without_reference_minutes']}",
        "  would-hold events by humidity at the first trigger: "
        + ", ".join(
            f"{k} {v}" for k, v in fog["triggered_events_by_humidity_at_first_trigger"].items()
        )
        + f", no humidity {fog['triggered_events_without_humidity']}",
    ]
    return lines


def format_sweep(rows: list) -> list:
    """The sweep table, one line each."""
    lines = [
        "",
        "sweep (fog humidity 101 = rule off)",
        "  excess  fog_rh  would_hold  peak>=100  fully_fog_skipped  no_persistence",
    ]
    for row in rows:
        lines.append(
            f"  {row['excess_ug']:6g}  {row['fog_humidity']:6g}  {row['would_hold_events']:10d}"
            f"  {row['big_events']:9d}  {row['fully_skipped_events']:17d}"
            f"  {row['without_persistence']:14d}"
        )
    return lines


def write_events_csv(path: Path, rows: list) -> None:
    """Write the per-event rows; no rows, no file."""
    if not rows:
        return
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def parse_arguments(argv: Optional[list]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Replay the smoke detector over an export")
    parser.add_argument("csv", type=Path, help="The IQAir export CSV of the AirVisual Outdoor")
    parser.add_argument("--excess-ug", type=float, default=SmokeSettings.excess_ug)
    parser.add_argument("--fog-humidity", type=float, default=SmokeSettings.fog_humidity)
    parser.add_argument("--fog-rise-ug", type=float, default=None)
    parser.add_argument("--sweep", action="store_true", help="Also run a grid of thresholds")
    parser.add_argument("--report", type=Path, help="Write the report here as well")
    parser.add_argument("--events-csv", type=Path, help="Write one row per event here")
    return parser.parse_args(argv)


def run(args: argparse.Namespace) -> int:
    section = validate_air_quality_section(get_config().air_quality_section)
    day_window = tuple(
        datetime.datetime.strptime(section[key], "%H:%M").time()
        for key in ("day_start_local", "day_end_local")
    )
    minutes, no_pm25, indoor = load_minutes(args.csv, section["locations"])
    if not minutes:
        raise ExportError("no usable rows in the export")
    settings = SmokeSettings(
        excess_ug=args.excess_ug, fog_humidity=args.fog_humidity, fog_rise_ug=args.fog_rise_ug
    )
    span = f"{minutes[0].reading.ts.isoformat()} to {minutes[-1].reading.ts.isoformat()}"
    result = analyze(minutes, settings, day_window)
    lines = format_report(result, span, settings, (no_pm25, indoor))
    if args.sweep:
        lines += format_sweep(sweep(minutes, day_window, args.fog_rise_ug))
    print("\n".join(lines))
    if args.report:
        args.report.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if args.events_csv:
        write_events_csv(args.events_csv, result["event_rows"])
    return 0


def main(argv: Optional[list] = None) -> int:
    args = parse_arguments(argv)
    try:
        return run(args)
    except (ExportError, ValueError, OSError, csv.Error) as error:
        print(f"error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
