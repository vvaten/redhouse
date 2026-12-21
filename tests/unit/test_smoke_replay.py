"""The smoke replay tool on a synthetic export."""

import dataclasses
import datetime
from pathlib import Path

import pytest

from src.control.smoke_detector import SmokeSettings
from src.data_collection.airvisual_config import LocationPeriod, parse_utc
from src.tools import smoke_replay as tool
from src.tools.import_airvisual_export import FIELD_COLUMNS, TIME_COLUMN, ExportError

UTC = datetime.timezone.utc
MINUTE = datetime.timedelta(minutes=1)
# 09:00 local in summer: inside the day window
START = datetime.datetime(2026, 6, 1, 6, 0, tzinfo=UTC)
LOCATIONS = (LocationPeriod(parse_utc("2026-01-01T00:00:00Z"), "main_entrance"),)
DAY_WINDOW = (datetime.time(7, 0), datetime.time(22, 0))
HEADER = [TIME_COLUMN, *FIELD_COLUMNS]
QUIET = (3.0, 3.0, 3.0)
# The tool's counting is tested with the plain first-minute rule
FIRST_MINUTE = SmokeSettings(excess_ug=20.0, confirm_minutes=1)


def write_export(path: Path, rows: list) -> Path:
    """rows: (minute, pm25, humidity, pm25_a, pm25_b); other columns stay empty."""
    lines = [",".join(HEADER)]
    for minute, pm25, humidity, pm25_a, pm25_b in rows:
        cells = dict.fromkeys(HEADER, "")
        cells[TIME_COLUMN] = minute.strftime("%m/%d/%Y %H:%M")
        cells["PM2.5 (ug/m3)"] = str(pm25)
        cells["Humidity (%)"] = str(humidity)
        cells["slot.2.pm25"] = str(pm25_a)
        cells["slot.4.pm25"] = str(pm25_b)
        lines.append(",".join(cells[name] for name in HEADER))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def series(plumes: dict, humidity: float = 60.0, count: int = 400, start=START) -> list:
    """Quiet 3 ug/m3 with `plumes` {minute offset: (pm25, pm25_a, pm25_b)}."""
    rows = []
    for i in range(count):
        pm25, pm25_a, pm25_b = plumes[i] if i in plumes else QUIET
        rows.append((start + i * MINUTE, pm25, humidity, pm25_a, pm25_b))
    return rows


def analyze_rows(tmp_path, rows, locations=LOCATIONS, settings=FIRST_MINUTE):
    minutes, _, _ = tool.load_minutes(write_export(tmp_path / "e.csv", rows), locations)
    return tool.analyze(minutes, settings, DAY_WINDOW)


def same(value: float) -> tuple:
    return (value, value, value)


def test_two_separate_plumes_are_two_events(tmp_path):
    plumes = {200: same(80.0), 201: same(60.0), 300: same(50.0)}
    result = analyze_rows(tmp_path, series(plumes))
    assert result["would_hold_events"] == 2
    assert result["trigger_minutes"] == 3
    assert result["would_hold_big_events"] == 0
    assert result["would_hold_by_period"]["day"] == 2


def test_single_minute_plume_fails_persistence_and_two_minute_plume_passes(tmp_path):
    plumes = {200: same(80.0), 300: same(90.0), 301: same(60.0)}
    result = analyze_rows(tmp_path, series(plumes))
    assert result["would_hold_without_persistence"] == 1
    assert result["one_minute_peaks"] == [80.0]


def test_big_event_counts_the_peak_over_100(tmp_path):
    plumes = {200: same(60.0), 201: same(150.0)}
    result = analyze_rows(tmp_path, series(plumes))
    assert result["would_hold_big_events"] == 1


def test_one_sensor_event_is_counted_apart(tmp_path):
    plumes = {200: (40.0, 80.0, 3.0), 201: (40.0, 80.0, 3.0), 300: same(80.0)}
    sensors = analyze_rows(tmp_path, series(plumes))["sensors"]
    assert sensors["events_one_over"] == 1
    assert sensors["events_both_over"] == 1
    assert sensors["one_over_peaks"] == [40.0]


def test_sensor_difference_statistics(tmp_path):
    plumes = {i: (3.0, 3.0, 5.0) for i in range(100)}
    sensors = analyze_rows(tmp_path, series(plumes))["sensors"]
    assert sensors["minutes_with_both"] == 400
    assert sensors["abs_diff_p95"] == 2.0
    assert sensors["abs_diff_median"] == 0.0


def test_avoided_share_falls_with_the_stop_delay(tmp_path):
    plumes = {200: same(63.0), 201: same(123.0), 202: same(63.0)}
    result = analyze_rows(tmp_path, series(plumes))
    # excess over base 3: 60, 120, 60 -> a stop at +1 avoids 180 of 240, at +2 60 of 240
    assert result["avoided_median"][1] == pytest.approx(0.75)
    assert result["avoided_median"][2] == pytest.approx(0.25)
    assert result["avoided_median"][3] == pytest.approx(0.0)


def test_slow_fog_rise_is_an_event_that_never_triggers(tmp_path):
    plumes = {200 + i: same(3.0 + 5 * i) for i in range(1, 9)}
    fog = analyze_rows(tmp_path, series(plumes, humidity=97.0))["fog"]
    assert fog["fully_skipped_events"] == 1
    assert fog["fog_skipped_minutes"] == 4
    assert fog["fog_humidity_minutes"] == 400
    assert fog["max_candidate_humidity"] == 97.0


def test_humidity_bins_put_the_boundary_value_in_the_upper_bin(tmp_path):
    result = analyze_rows(tmp_path, series({200: same(80.0)}, humidity=80.0))
    bins = result["fog"]["triggered_events_by_humidity_at_first_trigger"]
    assert bins == {"0-80": 0, "80-90": 1, "90-95": 0, "95+": 0}


def test_same_rise_in_dry_air_is_a_would_hold(tmp_path):
    plumes = {200 + i: same(3.0 + 5 * i) for i in range(1, 9)}
    result = analyze_rows(tmp_path, series(plumes))
    assert result["would_hold_events"] == 1
    assert result["fog"]["fully_skipped_events"] == 0


def test_indoor_rows_are_excluded(tmp_path):
    locations = (
        LocationPeriod(parse_utc("2026-01-01T00:00:00Z"), "indoor"),
        LocationPeriod(START + 100 * MINUTE, "main_entrance"),
    )
    path = write_export(tmp_path / "e.csv", series({}))
    minutes, _, indoor = tool.load_minutes(path, locations)
    assert indoor == 100
    assert len(minutes) == 300
    assert minutes[0].reading.ts == START + 100 * MINUTE


def test_plume_just_after_the_unit_moves_has_no_baseline_yet(tmp_path):
    locations = (
        LocationPeriod(parse_utc("2026-01-01T00:00:00Z"), "main_entrance"),
        LocationPeriod(START + 100 * MINUTE, "indoor"),
        LocationPeriod(START + 400 * MINUTE, "air_intake"),
    )
    plumes = {420: same(80.0), 650: same(80.0)}
    result = analyze_rows(tmp_path, series(plumes, count=700), locations)
    assert result["would_hold_events"] == 1
    assert result["would_hold_by_location"] == {"air_intake": 1}
    assert result["thin_baseline_minutes"] > 0


def test_night_plume_is_counted_as_night(tmp_path):
    night = datetime.datetime(2026, 6, 1, 0, 0, tzinfo=UTC)  # 03:00 local
    result = analyze_rows(tmp_path, series({200: same(80.0)}, start=night))
    assert result["would_hold_by_period"] == {"day": 0, "evening": 0, "night": 1}


def test_evening_plume_is_counted_as_evening(tmp_path):
    evening = datetime.datetime(2026, 6, 1, 15, 0, tzinfo=UTC)  # 18:00 local, plume at 22:20
    result = analyze_rows(tmp_path, series({260: same(80.0)}, start=evening))
    assert result["would_hold_by_period"] == {"day": 0, "evening": 1, "night": 0}


def test_export_without_the_pm25_column_is_refused(tmp_path):
    path = tmp_path / "bad.csv"
    path.write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(ExportError):
        tool.load_minutes(path, LOCATIONS)


def test_report_and_events_csv_are_written(tmp_path, capsys):
    rows = series({200: same(80.0), 201: same(60.0)})
    export = write_export(tmp_path / "e.csv", rows)
    report = tmp_path / "report.txt"
    events = tmp_path / "events.csv"
    code = tool.main([str(export), "--report", str(report), "--events-csv", str(events)])
    assert code == 0
    text = report.read_text(encoding="utf-8")
    assert "would-hold events: 1" in text
    assert text.strip() == capsys.readouterr().out.strip()
    lines = events.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert "would_hold" in lines[0]


def test_unusable_export_exits_with_an_error(tmp_path, capsys):
    empty = tmp_path / "empty.csv"
    empty.write_text(",".join(HEADER) + "\n", encoding="utf-8")
    assert tool.main([str(empty)]) == 1
    assert "error:" in capsys.readouterr().err


def test_sweep_uses_the_given_fog_rise(tmp_path):
    plumes = {200 + i: same(3.0 + 5 * i) for i in range(1, 9)}
    minutes, _, _ = tool.load_minutes(
        write_export(tmp_path / "e.csv", series(plumes, humidity=97.0)), LOCATIONS
    )
    default = tool.sweep(minutes, DAY_WINDOW, FIRST_MINUTE)
    strict = tool.sweep(minutes, DAY_WINDOW, dataclasses.replace(FIRST_MINUTE, fog_rise_ug=5.0))

    def skipped(rows):
        return [r for r in rows if r["excess_ug"] == 20.0 and r["fog_humidity"] == 95.0][0][
            "fully_skipped_events"
        ]

    assert skipped(default) == 1
    assert skipped(strict) == 0


def test_default_rule_skips_a_small_one_minute_puff_but_counts_it_as_a_candidate(tmp_path):
    plumes = {200: same(35.0), 300: same(35.0), 301: same(35.0), 400: same(60.0)}
    result = analyze_rows(tmp_path, series(plumes, count=500), settings=SmokeSettings())
    assert result["candidate_events"] == 3
    assert result["would_hold_events"] == 2
    assert result["trigger_minutes"] == 2


def test_sweep_keeps_the_confirmation_of_the_given_settings(tmp_path):
    minutes, _, _ = tool.load_minutes(
        write_export(tmp_path / "e.csv", series({200: same(35.0)})), LOCATIONS
    )
    confirm = tool.sweep(minutes, DAY_WINDOW, SmokeSettings())
    first = tool.sweep(minutes, DAY_WINDOW, FIRST_MINUTE)

    def holds(rows):
        return [r for r in rows if r["excess_ug"] == 20.0 and r["fog_humidity"] == 95.0][0][
            "would_hold_events"
        ]

    assert holds(confirm) == 0
    assert holds(first) == 1


@pytest.mark.parametrize(
    ("arguments", "text"),
    [
        ([], "or one with an excess of 40 or more"),
        (["--instant-excess-ug", "0"], "two minutes over the limit in a row trigger"),
        (["--confirm-minutes", "1"], "the first minute over the limit triggers"),
    ],
)
def test_report_names_the_confirmation_rule(tmp_path, capsys, arguments, text):
    export = write_export(tmp_path / "e.csv", series({200: same(80.0)}))
    assert tool.main([str(export), *arguments]) == 0
    assert text in capsys.readouterr().out


def test_default_rule_counts_no_fog_without_fog_humidity(tmp_path):
    plumes = {200: same(35.0), 300: same(35.0), 301: same(35.0)}
    fog = analyze_rows(tmp_path, series(plumes), settings=SmokeSettings())["fog"]
    assert fog["fully_skipped_events"] == 0
    assert fog["partly_skipped_events"] == 0


def test_default_rule_counts_a_two_minute_plume_as_persistent(tmp_path):
    plumes = {200: same(60.0), 300: same(35.0), 301: same(35.0)}
    result = analyze_rows(tmp_path, series(plumes), settings=SmokeSettings())
    assert result["would_hold_events"] == 2
    assert result["would_hold_without_persistence"] == 1
    assert result["one_minute_peaks"] == [60.0]


def test_avoided_share_counts_the_unconfirmed_first_minute_as_missed(tmp_path):
    plumes = {300: same(35.0), 301: same(45.0), 302: same(45.0)}
    result = analyze_rows(tmp_path, series(plumes), settings=SmokeSettings())
    # excess over base 3: 32 unconfirmed, then 42 (trigger) and 42; +1 avoids 42 of 116
    assert result["avoided_median"][1] == pytest.approx(42.0 / 116.0)
    assert result["avoided_median"][2] == pytest.approx(0.0)


def test_sweep_confirms_every_trigger_where_the_limit_reaches_the_instant_limit(tmp_path):
    minutes, _, _ = tool.load_minutes(
        write_export(tmp_path / "e.csv", series({200: same(80.0)})), LOCATIONS
    )
    rows = tool.sweep(minutes, DAY_WINDOW, SmokeSettings())
    instant = {r["excess_ug"]: r["instant_ug"] for r in rows}
    assert instant[20.0] == 40.0
    assert instant[25.0] == 40.0
    assert instant[50.0] is None
    # A one-minute 80 is over 50 by 27 only, so with every trigger confirmed no hold starts
    assert all(r["would_hold_events"] == 0 for r in rows if r["excess_ug"] == 50.0)
    assert "instant" in "\n".join(tool.format_sweep(rows))


def test_an_instant_limit_below_the_excess_limit_exits_with_an_error(tmp_path, capsys):
    export = write_export(tmp_path / "e.csv", series({200: same(80.0)}))
    assert tool.main([str(export), "--excess-ug", "50"]) == 1
    assert "instant_excess_ug" in capsys.readouterr().err
