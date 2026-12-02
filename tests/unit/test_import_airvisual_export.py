"""The AirVisual Outdoor export importer."""

import datetime
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from src.tools import import_airvisual_export as tool
from src.tools.import_airvisual_export import (
    ExportError,
    best_lag,
    build_points,
    compare_rows,
    find_gaps,
    parse_export,
    select_range,
    summarize,
)

SAMPLE = Path(__file__).parent / "fixtures" / "airvisual" / "export_sample.csv"
UTC = datetime.timezone.utc
MINUTE = datetime.timedelta(minutes=1)
DELTA_US = datetime.timedelta(microseconds=1)
SECTION = {
    "day_interval_s": 120,
    "night_interval_s": 3000,
    "sweep_interval_s": 125,
    "poll_second": 20,
    "low_remaining": 3,
    "low_remaining_wait_s": 300,
    "error_streak": 3,
    "error_wait_s": 600,
    "stale_alert_s": 600,
    "http_timeout_s": 20,
}
SECTION.update(
    day_start_local="07:00",
    day_end_local="22:00",
    phase_mode="sweep",
    backoff_429_s=[900],
    shared_dir="/var/lib/redhouse-shared/airvisual_outdoor",
    locations=[
        {"from_utc": "2025-11-01T00:00:00Z", "location": "main_entrance"},
        {"from_utc": "2025-12-31T07:00:00Z", "location": "indoor"},
        {"from_utc": "2026-01-19T07:00:00Z", "location": "main_entrance"},
        {"from_utc": "2026-11-22T11:39:00Z", "location": "air_intake"},
    ],
)
LOCATIONS = tool.validate_air_quality_section(SECTION)["locations"]


def _at(*args):
    return datetime.datetime(*args, tzinfo=UTC)


@pytest.fixture
def sample_rows():
    return parse_export(SAMPLE)[0]


def _config(section=None):
    return SimpleNamespace(
        air_quality_section=SECTION if section is None else section,
        influxdb_bucket_air_quality="air_quality_test",
        influxdb_org="org",
    )


def _run(argv, section=None):
    """main() with a fake config and a fake InfluxClient; returns (code, client)."""
    client = MagicMock()
    with patch.object(tool, "get_config", return_value=_config(section)):
        with patch.object(tool, "InfluxClient", return_value=client):
            return tool.main([str(SAMPLE), *argv]), client


def _csv(tmp_path, rows):
    """An export with only the columns the tool reads; rows are dicts."""
    columns = [tool.TIME_COLUMN, *tool.FIELD_COLUMNS]
    lines = [",".join(columns)]
    for row in rows:
        lines.append(",".join(str(row.get(column, "")) for column in columns))
    path = tmp_path / "export.csv"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_parse_maps_the_columns_and_reads_the_time_as_utc_minute_start(sample_rows):
    minute, fields = sample_rows[0]
    assert minute == _at(2025, 11, 27, 22, 0)
    assert fields == {
        "pm1": 2.0,
        "pm25": 3.0,
        "pm10": 5.0,
        "aqi_us": 17.0,
        "temp_c": 3.2,
        "humidity": 88.0,
        "pressure_pa": 100499.0,
        "particle_count": 12590.0,
        "pm25_a": 3.0,
        "pm25_b": 2.0,
        "pc_a": 12698.0,
        "pc_b": 12481.0,
    }


def test_parse_reads_sensor_a_from_slot_2_and_sensor_b_from_slot_4(tmp_path):
    path = _csv(
        tmp_path,
        [{tool.TIME_COLUMN: "11/27/2025 22:00", "slot.2.pm25": 7, "slot.4.pm25": 9}],
    )
    fields = parse_export(path)[0][0][1]
    assert (fields["pm25_a"], fields["pm25_b"]) == (7.0, 9.0)


def test_parse_leaves_out_a_nan_cell_and_an_empty_cell(sample_rows):
    by_minute = dict(sample_rows)
    assert "pm10" not in by_minute[_at(2025, 12, 31, 6, 57)]
    assert by_minute[_at(2025, 12, 31, 6, 57)]["pm25"] == 0.0
    january = by_minute[_at(2026, 1, 19, 6, 58)]
    assert "pm25_a" not in january and "pc_a" not in january
    assert january["pm25_b"] == 22.0


def test_parse_drops_a_duplicate_minute_keeps_the_first_and_counts_it():
    rows, duplicates, empty = parse_export(SAMPLE)
    assert duplicates == 1
    assert empty == 0
    assert len(rows) == 18
    assert dict(rows)[_at(2025, 11, 27, 22, 1)]["pm25"] == 3.0


def test_parse_returns_rows_in_time_order_when_the_export_is_not(tmp_path):
    path = _csv(
        tmp_path,
        [
            {tool.TIME_COLUMN: "11/27/2025 22:05", "PM2.5 (ug/m3)": 1},
            {tool.TIME_COLUMN: "11/27/2025 22:01", "PM2.5 (ug/m3)": 2},
        ],
    )
    assert [m for m, _ in parse_export(path)[0]] == [
        _at(2025, 11, 27, 22, 1),
        _at(2025, 11, 27, 22, 5),
    ]


def test_parse_counts_and_drops_a_row_with_no_value(tmp_path):
    path = _csv(tmp_path, [{tool.TIME_COLUMN: "11/27/2025 22:00", "PM2.5 (ug/m3)": "NaN"}])
    assert parse_export(path) == ([], 0, 1)


def test_parse_refuses_an_infinite_value(tmp_path):
    path = _csv(tmp_path, [{tool.TIME_COLUMN: "11/27/2025 22:00", "PM2.5 (ug/m3)": "inf"}])
    with pytest.raises(ExportError, match="not finite"):
        parse_export(path)


def test_parse_refuses_a_short_row_and_names_the_line(tmp_path):
    path = _csv(tmp_path, [{tool.TIME_COLUMN: "11/27/2025 22:00", "PM2.5 (ug/m3)": 3}])
    path.write_text(path.read_text(encoding="utf-8") + "11/27/2025 22:01,3\n", encoding="utf-8")
    with pytest.raises(ExportError, match="line 3.*fewer cells"):
        parse_export(path)


def test_parse_refuses_a_missing_column(tmp_path):
    path = tmp_path / "export.csv"
    path.write_text("Datetime_start(UTC),PM2.5 (ug/m3)\n11/27/2025 22:00,3\n", encoding="utf-8")
    with pytest.raises(ExportError, match="lacks the columns.*PM10"):
        parse_export(path)


def test_parse_refuses_a_cell_that_is_not_a_number_and_names_the_line(tmp_path):
    path = _csv(tmp_path, [{tool.TIME_COLUMN: "11/27/2025 22:00", "PM2.5 (ug/m3)": "abc"}])
    with pytest.raises(ExportError, match="line 2.*PM2.5.*abc"):
        parse_export(path)


def test_parse_refuses_a_time_in_another_format(tmp_path):
    path = _csv(tmp_path, [{tool.TIME_COLUMN: "2025-11-27 22:00", "PM2.5 (ug/m3)": 3}])
    with pytest.raises(ExportError, match="line 2.*does not match"):
        parse_export(path)


def test_the_points_carry_the_location_of_their_period(sample_rows):
    points = build_points(sample_rows, LOCATIONS)
    tagged = {
        _at(2025, 12, 31, 6, 59): "main_entrance",
        _at(2025, 12, 31, 7, 0): "indoor",
        _at(2026, 1, 19, 6, 59): "indoor",
        _at(2026, 1, 19, 7, 0): "main_entrance",
        _at(2026, 11, 22, 11, 39): "air_intake",
    }
    by_minute = {minute: point for (minute, _), point in zip(sample_rows, points)}
    for minute, location in tagged.items():
        assert f"location={location} " in by_minute[minute].to_line_protocol()


def test_a_point_is_the_measurement_with_both_tags_and_the_fields_as_floats(sample_rows):
    line = build_points(sample_rows[:1], LOCATIONS)[0].to_line_protocol()
    assert line == (
        "airvisual_outdoor,device=outdoor,location=main_entrance "
        "aqi_us=17,humidity=88,particle_count=12590,pc_a=12698,pc_b=12481,pm1=2,pm10=5,"
        "pm25=3,pm25_a=3,pm25_b=2,pressure_pa=100499,temp_c=3.2 "
        f"{int(_at(2025, 11, 27, 22, 0).timestamp()) * 10**9}"
    )


def test_a_skipped_field_is_absent_from_the_point(sample_rows):
    by_minute = dict(zip([m for m, _ in sample_rows], build_points(sample_rows, LOCATIONS)))
    assert "pm10=" not in by_minute[_at(2025, 12, 31, 6, 57)].to_line_protocol()


def test_a_second_run_builds_identical_points():
    first = [p.to_line_protocol() for p in build_points(parse_export(SAMPLE)[0], LOCATIONS)]
    second = [p.to_line_protocol() for p in build_points(parse_export(SAMPLE)[0], LOCATIONS)]
    assert first == second
    assert len(set(first)) == len(first)


def test_a_row_before_the_first_period_raises(sample_rows):
    with pytest.raises(ValueError, match="before the first location period"):
        build_points(sample_rows, LOCATIONS[1:])


def test_select_range_includes_from_and_excludes_to(sample_rows):
    selected = select_range(sample_rows, _at(2025, 12, 31, 6, 57), _at(2025, 12, 31, 7, 0))
    assert [m.minute for m, _ in selected] == [57, 58, 59]


def test_gaps_are_steps_over_ten_minutes():
    minutes = [_at(2026, 1, 1, 0, m) for m in (0, 1, 11, 22)]
    assert find_gaps(minutes) == [(minutes[2], minutes[3])]


def test_the_summary_counts_rows_per_location_and_the_gaps(sample_rows):
    lines = summarize(sample_rows, LOCATIONS, 1, 0)
    assert "duplicate minutes dropped: 1" in lines
    assert "rows to import: 18" in lines
    assert "span: 2025-11-27T22:00:00+00:00 to 2026-11-22T11:42:00+00:00" in lines
    assert ["  air_intake: 4", "  indoor: 5", "  main_entrance: 9"] == [
        line for line in lines if line.startswith("  ") and ":" in line and "->" not in line
    ][:3]
    assert "gaps over 10 min: 3" in lines


def _stored(rows, shift_min=0):
    return {minute + shift_min * MINUTE: dict(fields) for minute, fields in rows}


def test_compare_finds_lag_zero_for_stored_values_at_the_same_minute(sample_rows):
    comparison = compare_rows(sample_rows, _stored(sample_rows))
    assert best_lag(comparison) == 0
    assert comparison[0]["equal_share"] == 1.0
    assert comparison[1]["equal_share"] < 1.0
    assert all(entry["differing"] == 0 for entry in comparison[0]["fields"].values())


@pytest.mark.parametrize("shift", [-1, 1])
def test_compare_finds_a_one_minute_shift(sample_rows, shift):
    assert best_lag(compare_rows(sample_rows, _stored(sample_rows, shift))) == shift


def test_compare_counts_the_fields_that_differ(sample_rows):
    stored = _stored(sample_rows)
    stored[_at(2025, 11, 27, 22, 0)]["pm25"] += 1.0
    del stored[_at(2025, 11, 27, 22, 1)]["pm10"]
    fields = compare_rows(sample_rows, stored)[0]["fields"]
    assert fields["pm25"]["differing"] == 1
    assert fields["pm10"]["n"] == fields["pm1"]["n"] - 2  # also the NaN row


def test_compare_ignores_fields_the_stored_point_lacks(sample_rows):
    stored = {m: {"pm25": f["pm25"]} for m, f in sample_rows}
    fields = compare_rows(sample_rows, stored)[0]["fields"]
    assert list(fields) == ["pm25"]


def test_compare_without_overlap_has_no_best_lag(sample_rows):
    comparison = compare_rows(sample_rows, {})
    assert best_lag(comparison) is None
    assert comparison[0]["minutes"] == 0


def test_the_comparison_report_says_so_when_nothing_overlaps(sample_rows):
    lines = tool.format_comparison(compare_rows(sample_rows, {}))
    assert lines[0] == "lag -1 min: 0 minutes in both, 0 values compared, - equal"
    assert lines[-1] == "no stored minute overlaps the export; nothing to compare"


def test_the_comparison_report_names_the_best_lag_and_the_differing_fields(sample_rows):
    stored = _stored(sample_rows)
    stored[_at(2025, 11, 27, 22, 0)]["pm25"] += 1.0
    lines = tool.format_comparison(compare_rows(sample_rows, stored))
    assert "best alignment: lag +0 min" in lines
    assert any(line.startswith("  pm25: 1 of 18 differ") for line in lines)


def test_write_rows_batches_by_5000():
    influx = Mock()
    tool.write_rows(influx, "bucket", "org", list(range(12001)))
    sizes = [len(c.kwargs["record"]) for c in influx.write_with_retry.call_args_list]
    assert sizes == [5000, 5000, 2001]


@pytest.mark.parametrize(
    "argv,message",
    [
        ([], "csv"),
        (["x.csv", "--delete-range"], "--from and --to"),
        (["x.csv", "--delete-range", "--from", "2026-01-01T00:00:00Z"], "--from and --to"),
        (["x.csv", "--from", "2026-01-02T00:00:00Z", "--to", "2026-01-01T00:00:00Z"], "before"),
        (["x.csv", "--from", "2026-01-01T00:00:00Z", "--to", "2026-01-01T00:00:00Z"], "before"),
        (["x.csv", "--from", "yesterday"], "yesterday"),
        (["x.csv", "--from", "2026-01-01T00:00:00"], "UTC offset"),
        (["x.csv", "--compare", "--write"], "--compare"),
    ],
)
def test_bad_arguments_exit_with_status_2(argv, message, capsys):
    with pytest.raises(SystemExit) as raised:
        tool.parse_arguments(argv)
    assert raised.value.code == 2
    assert message in capsys.readouterr().err


def test_a_dry_run_prints_the_summary_and_never_touches_influxdb(capsys):
    code, client = _run([])
    out = capsys.readouterr().out
    assert code == 0
    assert "main_entrance: 9" in out and "indoor: 5" in out and "air_intake: 4" in out
    assert "dry run: would write 18 points to air_quality_test" in out
    client.write_with_retry.assert_not_called()
    client.client.delete_api.assert_not_called()


def test_a_dry_run_with_delete_range_deletes_nothing(capsys):
    code, client = _run(
        ["--delete-range", "--from", "2025-12-31T00:00:00Z", "--to", "2026-01-01T00:00:00Z"]
    )
    assert code == 0
    assert (
        "dry run: would delete 0 stored airvisual_outdoor points in "
        "[2025-12-31T06:56:00+00:00, 2025-12-31T07:03:00+00:00)"
    ) in capsys.readouterr().out
    client.client.delete_api.assert_not_called()


def test_write_sends_batches_to_the_air_quality_bucket(capsys):
    with patch.object(tool, "BATCH_SIZE", 5):
        code, client = _run(["--write"])
    assert code == 0
    calls = client.write_with_retry.call_args_list
    assert [len(c.kwargs["record"]) for c in calls] == [5, 5, 5, 3]
    assert {(c.kwargs["bucket"], c.kwargs["org"]) for c in calls} == {("air_quality_test", "org")}


def test_write_honors_the_range():
    code, client = _run(
        ["--write", "--from", "2025-12-31T06:59:00Z", "--to", "2025-12-31T07:01:00Z"]
    )
    assert code == 0
    record = client.write_with_retry.call_args.kwargs["record"]
    assert [p.to_line_protocol().split(" ")[-1] for p in record] == [
        str(int(_at(2025, 12, 31, 6, 59).timestamp()) * 10**9),
        str(int(_at(2025, 12, 31, 7, 0).timestamp()) * 10**9),
    ]


def test_delete_range_deletes_the_measurement_before_it_writes():
    code, client = _run(
        [
            "--write",
            "--delete-range",
            "--from",
            "2025-12-31T00:00:00Z",
            "--to",
            "2026-01-20T00:00:00Z",
        ]
    )
    assert code == 0
    names = [
        c[0]
        for c in client.mock_calls
        if c[0] in ("client.delete_api().delete", "write_with_retry")
    ]
    assert names == ["client.delete_api().delete", "write_with_retry"]
    args, kwargs = client.client.delete_api.return_value.delete.call_args
    assert args == (
        _at(2025, 12, 31, 6, 56),
        _at(2026, 1, 19, 7, 2) - DELTA_US,
        '_measurement="airvisual_outdoor"',
    )
    assert kwargs == {"bucket": "air_quality_test", "org": "org"}


def test_a_failed_write_after_a_delete_says_to_run_again(capsys):
    client = MagicMock()
    client.write_with_retry.side_effect = RuntimeError("boom")
    with patch.object(tool, "get_config", return_value=_config()):
        with patch.object(tool, "InfluxClient", return_value=client):
            with pytest.raises(RuntimeError):
                tool.main(
                    [
                        str(SAMPLE),
                        "--write",
                        "--delete-range",
                        "--from",
                        "2025-12-31T00:00:00Z",
                        "--to",
                        "2026-01-20T00:00:00Z",
                    ]
                )
    assert "run again" in capsys.readouterr().err


def _run_delete(argv, stored):
    """main() with --delete-range and a fake stored range; returns (code, client, fetch)."""
    client = MagicMock()
    with patch.object(tool, "get_config", return_value=_config()):
        with patch.object(tool, "InfluxClient", return_value=client):
            with patch.object(tool, "fetch_stored", return_value=stored) as fetch:
                code = tool.main([str(SAMPLE), "--delete-range", *argv])
    return code, client, fetch


def test_delete_range_is_clamped_to_the_rows_the_csv_writes_back(capsys):
    stored = {_at(2025, 12, 31, 6, 58): {"pm25": 1.0}, _at(2025, 12, 31, 6, 59): {"pm25": 1.0}}
    code, client, fetch = _run_delete(
        ["--from", "2025-12-30T00:00:00Z", "--to", "2026-01-30T00:00:00Z", "--write"], stored
    )
    assert code == 0
    assert fetch.call_args.args[2:] == (_at(2025, 12, 31, 6, 56), _at(2026, 1, 19, 7, 2))
    delete_args = client.client.delete_api.return_value.delete.call_args.args
    assert delete_args[0] == _at(2025, 12, 31, 6, 56)
    assert delete_args[1] == _at(2026, 1, 19, 7, 2) - DELTA_US
    assert "deleting 2 stored airvisual_outdoor points" in capsys.readouterr().out


def test_delete_range_never_passes_the_to_bound():
    code, client, _ = _run_delete(
        ["--from", "2025-12-31T06:56:00Z", "--to", "2025-12-31T07:00:30Z", "--write"], {}
    )
    assert code == 0
    assert client.client.delete_api.return_value.delete.call_args.args[:2] == (
        _at(2025, 12, 31, 6, 56),
        _at(2025, 12, 31, 7, 0, 30) - DELTA_US,
    )


def test_the_delete_stop_is_one_microsecond_before_the_exclusive_stop():
    """The delete API takes an inclusive stop; the minute at the exclusive stop must stay."""
    code, client, fetch = _run_delete(
        ["--from", "2025-12-31T06:56:00Z", "--to", "2025-12-31T07:00:00Z", "--write"], {}
    )
    assert code == 0
    start, stop = client.client.delete_api.return_value.delete.call_args.args[:2]
    assert (start, stop) == (_at(2025, 12, 31, 6, 56), _at(2025, 12, 31, 7, 0) - DELTA_US)
    assert not start <= _at(2025, 12, 31, 7, 0) <= stop
    assert start <= _at(2025, 12, 31, 6, 59) <= stop
    assert fetch.call_args.args[2:] == (_at(2025, 12, 31, 6, 56), _at(2025, 12, 31, 7, 0))


@pytest.mark.parametrize("write", [[], ["--write"]])
def test_delete_range_refuses_a_stored_minute_the_csv_does_not_write_back(write, capsys):
    """Two stored minutes fall in a gap of the CSV, so a delete would lose them."""
    stored = {
        _at(2025, 12, 31, 6, 58): {"pm25": 1.0},
        _at(2026, 1, 1, 0, 0): {"pm25": 1.0},
        _at(2026, 1, 2, 0, 0): {"pm25": 1.0},
    }
    code, client, _ = _run_delete(
        ["--from", "2025-12-31T00:00:00Z", "--to", "2026-01-30T00:00:00Z", *write], stored
    )
    assert code == 1
    err = capsys.readouterr().err
    assert "refusing to delete: 2 stored minutes" in err
    assert "2026-01-01T00:00:00+00:00" in err
    client.client.delete_api.assert_not_called()
    client.write_with_retry.assert_not_called()


def test_delete_range_with_no_csv_rows_in_range_is_refused(capsys):
    code, client, fetch = _run_delete(
        ["--from", "2030-01-01T00:00:00Z", "--to", "2030-01-02T00:00:00Z", "--write"], {}
    )
    assert code == 1
    assert "no rows to import in the range" in capsys.readouterr().err
    client.client.delete_api.assert_not_called()
    client.write_with_retry.assert_not_called()
    fetch.assert_not_called()


def test_the_dry_run_prints_the_stored_count_it_would_delete(capsys):
    stored = {_at(2025, 12, 31, 6, m): {"pm25": 1.0} for m in (56, 57, 58)}
    code, client, _ = _run_delete(
        ["--from", "2025-12-31T00:00:00Z", "--to", "2026-01-01T00:00:00Z"], stored
    )
    assert code == 0
    assert "would delete 3 stored airvisual_outdoor points" in capsys.readouterr().out
    client.client.delete_api.assert_not_called()


@pytest.mark.parametrize("write", [[], ["--write"]])
def test_delete_range_refuses_when_the_live_logger_wrote_a_minute(write, capsys):
    stored = {
        _at(2025, 12, 31, 6, 58): {"pm25": 1.0},
        _at(2025, 12, 31, 6, 59): {"pm25": 1.0, "stamp_s": 49.0},
        _at(2025, 12, 31, 7, 0): {"pm25": 1.0, "stamp_s": 49.0},
    }
    code, client, _ = _run_delete(
        ["--from", "2025-12-31T00:00:00Z", "--to", "2026-01-01T00:00:00Z", *write], stored
    )
    assert code == 1
    err = capsys.readouterr().err
    assert "2025-12-31T06:59:00+00:00" in err and "stamp_s" in err
    client.client.delete_api.assert_not_called()
    client.write_with_retry.assert_not_called()


def test_fetch_stored_returns_the_logger_only_fields_too():
    record = Mock(values={"pm25": 3.0, "stamp_s": 49.0, "aqi_cn": 4.0})
    record.get_time.return_value = _at(2026, 1, 1)
    influx = Mock()
    influx.query_with_retry.return_value = [Mock(records=[record])]
    stored = tool.fetch_stored(influx, "b", _at(2026, 1, 1), _at(2026, 1, 2))
    assert stored[_at(2026, 1, 1)] == {"pm25": 3.0, "aqi_cn": 4.0, "stamp_s": 49.0}


def _two_series_at_one_minute(first, second):
    records = []
    for values in (first, second):
        record = Mock(values=values)
        record.get_time.return_value = _at(2025, 12, 31, 6, 58)
        records.append(record)
    influx = Mock()
    influx.query_with_retry.return_value = [Mock(records=[r]) for r in records]
    return influx


LOGGER_SERIES = {"pm25": 3.0, "stamp_s": 49.0, "aqi_cn": 4.0}
IMPORTED_SERIES = {"pm25": 3.0, "pm25_a": 3.0}


@pytest.mark.parametrize(
    "order", [(LOGGER_SERIES, IMPORTED_SERIES), (IMPORTED_SERIES, LOGGER_SERIES)]
)
def test_check_delete_range_refuses_a_logger_minute_whatever_the_series_order(order):
    influx = _two_series_at_one_minute(*order)
    written = {_at(2025, 12, 31, 6, 58)}
    with pytest.raises(ExportError, match="live logger.*2025-12-31T06:58:00"):
        tool.check_delete_range(
            influx, "b", _at(2025, 12, 31, 6, 58), _at(2025, 12, 31, 6, 59), written
        )


def test_fetch_stored_merges_the_series_of_one_minute_and_keeps_the_first_value():
    conflicting = dict(IMPORTED_SERIES, pm25=9.0)
    influx = _two_series_at_one_minute(LOGGER_SERIES, conflicting)
    stored = tool.fetch_stored(influx, "b", _at(2025, 12, 31), _at(2026, 1, 1))
    assert stored[_at(2025, 12, 31, 6, 58)] == {
        "pm25": 3.0,
        "stamp_s": 49.0,
        "aqi_cn": 4.0,
        "pm25_a": 3.0,
    }


def test_compare_picks_the_lag_by_equal_values_not_by_the_field_scale(sample_rows):
    """Pressure in Pa is 5 orders above PM. At lag 0 it differs everywhere and
    one minute later it matches exactly, yet PM matches only at lag 0."""
    next_pressure = {m - MINUTE: f["pressure_pa"] for m, f in sample_rows}
    stored = {}
    for minute, fields in sample_rows:
        copy = dict(fields)
        copy["pressure_pa"] = next_pressure.get(minute, fields["pressure_pa"] + 1.0)
        stored[minute] = copy
    comparison = compare_rows(sample_rows, stored)
    assert comparison[0]["fields"]["pm25"]["differing"] == 0
    assert comparison[0]["fields"]["pressure_pa"]["differing"] > 0
    assert best_lag(comparison) == 0


def test_compare_prefers_lag_zero_on_a_tie():
    rows = [(_at(2026, 1, 1, 0, m), {"pm25": 5.0}) for m in range(4)]
    assert best_lag(compare_rows(rows, _stored(rows))) == 0


def test_a_row_before_the_first_period_aborts_without_a_write(capsys):
    section = dict(SECTION, locations=SECTION["locations"][1:])
    code, client = _run(["--write"], section)
    assert code == 1
    assert "before the first location period" in capsys.readouterr().err
    client.write_with_retry.assert_not_called()


def test_staging_mode_may_not_write_to_the_production_bucket(capsys):
    config = _config()
    config.influxdb_bucket_air_quality = "air_quality"
    client = MagicMock()
    with patch.dict(os.environ, {"STAGING_MODE": "true"}):
        with patch.object(tool, "get_config", return_value=config):
            with patch.object(tool, "InfluxClient", return_value=client):
                code = tool.main([str(SAMPLE), "--write"])
    assert code == 1
    assert "PRODUCTION bucket" in capsys.readouterr().err
    client.write_with_retry.assert_not_called()


def test_a_missing_export_file_is_an_error_message_not_a_traceback(capsys):
    with patch.object(tool, "get_config", return_value=_config()):
        assert tool.main(["/nonexistent/export.csv"]) == 1
    assert "error:" in capsys.readouterr().err


def test_an_incomplete_config_section_aborts_with_the_missing_key(capsys):
    section = {k: v for k, v in SECTION.items() if k != "poll_second"}
    code, client = _run([], section)
    assert code == 1
    assert "air_quality.poll_second" in capsys.readouterr().err


def test_compare_reads_stored_values_and_writes_nothing(capsys, sample_rows):
    client = MagicMock()
    with patch.object(tool, "get_config", return_value=_config()):
        with patch.object(tool, "InfluxClient", return_value=client):
            with patch.object(tool, "fetch_stored", return_value=_stored(sample_rows)) as fetch:
                code = tool.main([str(SAMPLE), "--compare"])
    assert code == 0
    out = capsys.readouterr().out
    assert "best alignment: lag +0 min" in out
    client.write_with_retry.assert_not_called()
    start, stop = fetch.call_args.args[2:]
    assert start == sample_rows[0][0] - MINUTE and stop > sample_rows[-1][0]


def test_fetch_stored_pivots_records_into_minutes_in_week_chunks():
    record = Mock(values={"pm25": 3.0, "pm10": None, "location": "indoor"})
    record.get_time.return_value = _at(2026, 1, 1)
    influx = Mock()
    influx.query_with_retry.return_value = [Mock(records=[record])]
    stored = tool.fetch_stored(influx, "air_quality_test", _at(2026, 1, 1), _at(2026, 1, 20))
    assert stored == {_at(2026, 1, 1): {"pm25": 3.0}}
    assert influx.query_with_retry.call_count == 3
    assert 'from(bucket: "air_quality_test")' in influx.query_with_retry.call_args.args[0]


DELETE_WRITE = [
    "--write",
    "--delete-range",
    "--from",
    "2025-12-31T00:00:00Z",
    "--to",
    "2026-01-20T00:00:00Z",
]


def _with_poll_records(records):
    """A client whose recent-poll query answers with `records` (none: no table)."""
    client = MagicMock()
    client.query_with_retry.return_value = [SimpleNamespace(records=records)] if records else []
    return client


def _run_with_client(argv, client):
    with patch.object(tool, "get_config", return_value=_config()):
        with patch.object(tool, "InfluxClient", return_value=client):
            with patch.object(tool, "fetch_stored", return_value={}):
                return tool.main([str(SAMPLE), *argv])


@pytest.mark.parametrize("write", [[], ["--write"]])
def test_delete_range_refuses_while_a_logger_wrote_a_poll_point_lately(write, capsys):
    client = _with_poll_records([object()])
    code = _run_with_client([a for a in DELETE_WRITE if a != "--write"] + write, client)
    assert code == 1
    assert "a logger is writing to air_quality_test: stop it first" in capsys.readouterr().err
    client.client.delete_api.return_value.delete.assert_not_called()
    client.write_with_retry.assert_not_called()


@pytest.mark.parametrize("write", [[], ["--write"]])
def test_delete_range_goes_on_when_no_poll_point_is_recent(write):
    client = _with_poll_records([])
    code = _run_with_client([a for a in DELETE_WRITE if a != "--write"] + write, client)
    assert code == 0
    assert client.client.delete_api.return_value.delete.called == bool(write)


def test_the_recent_poll_query_asks_the_target_bucket_for_the_last_60_minutes():
    client = _with_poll_records([])
    _run_with_client(DELETE_WRITE, client)
    query = client.query_with_retry.call_args_list[0].args[0]
    assert 'from(bucket: "air_quality_test")' in query
    assert "range(start: -60m)" in query
    assert 'r._measurement == "airvisual_poll"' in query


def test_a_write_without_delete_range_does_not_look_for_a_logger():
    client = _with_poll_records([object()])
    assert _run_with_client(["--write"], client) == 0
    client.query_with_retry.assert_not_called()
