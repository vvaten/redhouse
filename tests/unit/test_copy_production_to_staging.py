"""The staging data copy only fills windows where staging has no data."""

import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parents[2] / "deployment"))

import copy_production_to_staging as cps  # noqa: E402

START = datetime(2026, 10, 25, 0, 7, tzinfo=timezone.utc)
END = datetime(2026, 10, 25, 3, 7, tzinfo=timezone.utc)


def _at(hour, minute=0):
    return datetime(2026, 10, 25, hour, minute, tzinfo=timezone.utc)


def test_every_copied_bucket_but_load_control_has_a_window():
    assert set(cps.GAP_WINDOW_MINUTES) == set(cps.BUCKET_MAPPINGS) - {"load_control"}


def test_air_quality_gaps_are_filled_in_quarter_hours():
    assert cps.BUCKET_MAPPINGS["air_quality"] == "air_quality_staging"
    assert cps.GAP_WINDOW_MINUTES["air_quality"] == 15


def test_a_copy_streams_the_records_and_writes_them_in_batches():
    client = MagicMock()
    records = [_record("airvisual_pro", _at(0, i)) for i in range(5)]
    for record in records:
        record.values = {"location": "office"}
        record.get_field.return_value = "pm25"
        record.get_value.return_value = 1.0
    client.query_api.return_value.query_stream.return_value = iter(records)
    with patch.object(cps, "WRITE_BATCH_SIZE", 2):
        copied = cps.copy_bucket_data(client, "air_quality", "air_quality_staging", START, END)
    assert copied == 5
    assert client.write_api.call_args.kwargs == {"write_options": cps.SYNCHRONOUS}
    client.query_api.return_value.query.assert_not_called()
    writes = client.write_api.return_value.write.call_args_list
    assert [len(c.kwargs["record"]) for c in writes] == [2, 2, 1]
    assert {c.kwargs["bucket"] for c in writes} == {"air_quality_staging"}


def test_the_outdoor_loggers_poll_points_stay_in_production():
    """A staging logger writes its own; production's would mix with them."""
    assert 'r._measurement != "airvisual_poll"' in cps._build_range_query("air_quality", START, END)
    assert "airvisual_poll" not in cps._build_range_query("checkwatt", START, END)

    def windows(query):
        names = ("airvisual_poll", "airvisual_pro") if '"air_quality"' in query else ()
        return [MagicMock(records=[_record(name, START) for name in names])]

    client = MagicMock()
    client.query_api.return_value.query.side_effect = windows
    with patch.object(cps, "copy_bucket_data", return_value=3) as copy:
        cps.fill_bucket_gaps(client, "air_quality", "air_quality_staging", START, END)
    assert [c.args[-1] for c in copy.call_args_list] == ["airvisual_pro"]


def test_a_failed_bucket_fails_the_run_after_the_others_are_copied():
    argv = ["copy_production_to_staging.py", "--days", "2", "--buckets", "weather", "checkwatt"]

    def fill(client, source, *rest):
        if source == "weather":
            raise OSError("write refused")
        return 4

    with (
        patch.object(sys, "argv", argv),
        patch.object(cps, "_connect"),
        patch.object(cps, "get_config"),
        patch.object(cps, "_existing", return_value=["weather", "checkwatt"]),
        patch.object(cps, "fill_bucket_gaps", side_effect=fill) as filled,
    ):
        assert cps.main() == 1
    assert [c.args[1] for c in filled.call_args_list] == ["weather", "checkwatt"]


def test_a_failed_write_closes_the_writer_and_raises():
    client = MagicMock()
    record = _record("airvisual_pro", START)
    record.values = {}
    client.query_api.return_value.query_stream.return_value = iter([record])
    client.write_api.return_value.write.side_effect = OSError("write refused")
    with pytest.raises(OSError):
        cps.copy_bucket_data(client, "air_quality", "air_quality_staging", START, END)
    client.write_api.return_value.close.assert_called_once()


def test_a_missing_bucket_is_skipped_and_the_others_still_copy():
    client = MagicMock()
    missing = {"solar_prediction_staging"}
    client.buckets_api.return_value.find_bucket_by_name.side_effect = lambda name: (
        None if name in missing else MagicMock()
    )
    assert cps._existing(client, ["weather", "solar_prediction"]) == ["weather"]


def test_load_control_is_copied_only_with_overwrite():
    client = MagicMock()
    assert cps.fill_bucket_gaps(client, "load_control", "load_control_staging", START, END) == 0
    client.query_api.assert_not_called()


def test_only_windows_without_staging_data_are_copied():
    source = {("m", _at(0)), ("m", _at(1))}
    assert cps._gap_ranges(source, {("m", _at(1))}, 60, START, END) == [("m", START, _at(1))]
    assert cps._gap_ranges(source, source, 60, START, END) == []


def test_a_gap_of_one_measurement_is_not_hidden_by_another():
    source = {("plan", _at(0)), ("actual", _at(0))}
    ranges = cps._gap_ranges(source, {("plan", _at(0))}, 60, START, END)
    assert ranges == [("actual", START, _at(1))]


def test_adjacent_gaps_merge_and_staging_only_windows_are_ignored():
    source = {("m", _at(0, 15 * i)) for i in range(1, 4)}
    staging_only = {("m", _at(1, 30))}
    assert cps._gap_ranges(source, staging_only, 15, START, END) == [("m", _at(0, 15), _at(1))]


def test_the_last_two_windows_are_left_to_staging():
    source = {("m", _at(h)) for h in range(4)}
    assert cps._gap_ranges(source, set(), 60, START, END) == [("m", START, _at(2))]


def test_the_clipped_first_window_ends_on_the_grid():
    # Flux gives the first window the range start as its _start
    assert cps._window_start(START, 15) == _at(0)
    assert cps._window_start(_at(0, 22), 15) == _at(0, 15)


def test_the_window_query_counts_per_series_and_keeps_the_measurement():
    query = cps._window_counts_query("checkwatt", START, END, 15)
    assert 'aggregateWindow(every: 15m, fn: count, timeSrc: "_start"' in query
    assert 'keep(columns: ["_time", "_measurement"])' in query


def test_a_measurement_copy_filters_the_range():
    query = cps._build_range_query("checkwatt", START, END, "checkwatt")
    assert 'r._measurement == "checkwatt"' in query
    assert "_measurement" not in cps._build_range_query("checkwatt", START, END)


@pytest.mark.parametrize(
    "flag, chosen", [([], "fill_bucket_gaps"), (["--overwrite"], "copy_bucket_data")]
)
def test_overwrite_copies_the_whole_range_and_the_default_fills_gaps(flag, chosen):
    argv = ["copy_production_to_staging.py", "--days", "2", "--buckets", "checkwatt", *flag]
    with (
        patch.object(sys, "argv", argv),
        patch.object(cps, "_connect"),
        patch.object(cps, "get_config"),
        patch.object(cps, "fill_bucket_gaps", return_value=0) as fill,
        patch.object(cps, "copy_bucket_data", return_value=0) as full,
    ):
        assert cps.main() == 0
    used = {"fill_bucket_gaps": fill, "copy_bucket_data": full}
    assert used[chosen].call_count == 1
    assert sum(mock.call_count for mock in used.values()) == 1


def test_a_skipped_bucket_fails_the_run_after_the_others_are_copied():
    argv = ["copy_production_to_staging.py", "--days", "2", "--buckets", "weather", "checkwatt"]
    with (
        patch.object(sys, "argv", argv),
        patch.object(cps, "_connect"),
        patch.object(cps, "get_config"),
        patch.object(cps, "_existing", return_value=["weather"]),
        patch.object(cps, "fill_bucket_gaps", return_value=0) as fill,
    ):
        assert cps.main() == 1
    assert [c.args[1] for c in fill.call_args_list] == ["weather"]


def _record(measurement, time):
    record = MagicMock()
    record.get_measurement.return_value = measurement
    record.get_time.return_value = time
    return record


def test_fill_copies_the_gap_ranges_only():
    # Window _start values as Flux gives them: the first one clipped to the range start
    production = [START, _at(0, 15), _at(0, 30)]

    def windows(query):
        times = production if '"checkwatt"' in query else production[1:]
        return [MagicMock(records=[_record("checkwatt", t) for t in times])]

    client = MagicMock()
    client.query_api.return_value.query.side_effect = windows
    with patch.object(cps, "copy_bucket_data", return_value=7) as copy:
        copied = cps.fill_bucket_gaps(
            client, "checkwatt", "checkwatt_staging", START.replace(tzinfo=None), END
        )
    assert copied == 7
    copy.assert_called_once_with(
        client, "checkwatt", "checkwatt_staging", START, _at(0, 15), False, "checkwatt"
    )
