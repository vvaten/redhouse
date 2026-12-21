"""The text report of the smoke replay (src/tools/smoke_replay.py)."""

from typing import Optional

from src.control.smoke_detector import SmokeSettings

BIG_PEAK_UG = 100.0
AVOIDED_DELAYS_MIN = (1, 2, 3, 4)
LISTED_PEAKS = 30


def _percent(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:.0%}"


def _number(value: Optional[float]) -> str:
    return "-" if value is None else f"{value:.1f}"


def _peaks(values: list) -> str:
    return ", ".join(f"{p:.0f}" for p in values[:LISTED_PEAKS])


def _confirm_text(settings: SmokeSettings) -> str:
    if settings.confirm_minutes == 1:
        return "the first minute over the limit triggers"
    if settings.instant_excess_ug is None:
        return "two minutes over the limit in a row trigger"
    return (
        f"two minutes in a row trigger, or one with an excess of "
        f"{settings.instant_excess_ug:g} or more"
    )


def format_report(result: dict, span: str, settings: SmokeSettings, skipped: tuple) -> list:
    """The report, one line each; `skipped` is (rows without PM2.5, indoor rows)."""
    sensors, fog = result["sensors"], result["fog"]
    lines = [
        f"smoke detector replay: {span}",
        f"settings: excess {settings.excess_ug:g} ug/m3 over the median of the previous "
        f"{settings.baseline_minutes} min (at least {settings.min_baseline_readings} readings), "
        f"fog at humidity >= {settings.fog_humidity:g} with a rise under "
        f"{settings.fog_rise_limit_ug:g} ug/m3 in {settings.fog_lookback_minutes} min; "
        f"{_confirm_text(settings)}",
        f"minutes replayed: {result['minutes']} (rows without PM2.5: {skipped[0]}, "
        f"indoor rows excluded: {skipped[1]}); thin baseline minutes: "
        f"{result['thin_baseline_minutes']}",
        "",
        "would-hold events (a hold starts at the first trigger minute)",
        f"  candidate events (over the excess limit): {result['candidate_events']}",
        f"  would-hold events: {result['would_hold_events']}, with a peak of "
        f"{BIG_PEAK_UG:g} or more: {result['would_hold_big_events']}",
        f"  trigger minutes: {result['trigger_minutes']}",
        "  by site: "
        + ", ".join(f"{k} {v}" for k, v in sorted(result["would_hold_by_location"].items())),
        "  by local time: "
        + ", ".join(f"{k} {v}" for k, v in result["would_hold_by_period"].items()),
        f"  one-minute events (no two minutes over the limit in a row): "
        f"{result['would_hold_without_persistence']}",
        f"  their peaks: {_peaks(result['one_minute_peaks'])}",
        "",
        "share of excess PM2.5 (from the first high minute) avoided by a stop N min after "
        "the first trigger minute",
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
        "sweep (fog humidity 101 = rule off; instant - = every trigger confirmed)",
        "  excess  instant  fog_rh  would_hold  peak>=100  fully_fog_skipped  no_persistence",
    ]
    for row in rows:
        instant = "-" if row["instant_ug"] is None else f"{row['instant_ug']:g}"
        lines.append(
            f"  {row['excess_ug']:6g}  {instant:>7}  {row['fog_humidity']:6g}"
            f"  {row['would_hold_events']:10d}"
            f"  {row['big_events']:9d}  {row['fully_skipped_events']:17d}"
            f"  {row['without_persistence']:14d}"
        )
    return lines
