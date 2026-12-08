"""The AirVisual Pro history importer. The tests build their own frames and patch the
parquet read: no parquet file and no pyarrow are needed."""

import datetime
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from src.data_collection import airvisual_pro_rows as rows
from src.tools import import_airvisual_pro as tool

UTC = datetime.timezone.utc
START = pd.Timestamp("2026-11-01T00:00:03", tz="UTC")
SECTION = {
    "host": "192.168.1.11",
    "share": "airvisual",
    "location": "office",
    "poll_interval_s": 60,
    "stale_alert_s": 600,
    "connection_timeout_s": 20,
    "state_file": "data/airvisual_pro_state.json",
    "lock_file": "data/airvisual_pro.lock",
}


def frame(count=4, step_s=10):
    """The parquet layout: a UTC time index and the columns of the 10 s table."""
    index = pd.DatetimeIndex([START + pd.Timedelta(seconds=step_s * n) for n in range(count)])
    return pd.DataFrame(
        {
            "pm25": [1.5 + n for n in range(count)],
            "pm10": [2.5] * count,
            "pm1": [1.0] * count,
            "outdoor_aqi_us": [33.0] * count,
            "temp_c": [20.5] * count,
            "humidity": [47.0] * count,
            "co2": [553.0 + n for n in range(count)],
        },
        index=index,
    )


def lines(points):
    return [point.to_line_protocol() for point in points]


def config():
    return SimpleNamespace(
        airvisual_pro_section=SECTION,
        influxdb_bucket_air_quality="air_quality_test",
        influxdb_org="org",
    )


def run(argv, data=None, influx=None):
    """main() with a fake config, the frame as the parquet file and a fake InfluxClient."""
    client = influx or MagicMock()
    data = frame() if data is None else data
    with patch.object(tool, "get_config", return_value=config()):
        with patch.object(tool, "InfluxClient", return_value=client):
            with patch.object(tool.pd, "read_parquet", return_value=data):
                return tool.main([str(Path("any.parquet")), *argv]), client


class TestLoadFrame:
    def load(self, data, start=None, stop=None):
        with patch.object(tool.pd, "read_parquet", return_value=data):
            return tool.load_frame(Path("any.parquet"), start, stop)

    def test_the_range_is_from_inclusive_to_exclusive(self):
        loaded = self.load(
            frame(), START + pd.Timedelta(seconds=10), START + pd.Timedelta(seconds=30)
        )
        assert list(loaded.index) == [
            START + pd.Timedelta(seconds=10),
            START + pd.Timedelta(seconds=20),
        ]

    def test_an_unsorted_frame_is_sorted_and_a_duplicate_time_keeps_the_last_row(self):
        data = frame(3)
        data = pd.concat([data.iloc[[2, 0, 1]], data.iloc[[1]].assign(pm25=99.0)])
        loaded = self.load(data)
        assert list(loaded.index) == sorted(set(loaded.index)) and len(loaded) == 3
        assert loaded["pm25"].iloc[1] == 99.0

    def test_a_row_with_every_value_missing_is_dropped(self):
        data = frame(3)
        data.iloc[1] = np.nan
        assert len(self.load(data)) == 2

    def test_only_the_stored_fields_are_kept(self):
        data = frame().assign(unknown=1.0)
        assert "unknown" not in self.load(data).columns

    def test_a_frame_with_no_stored_column_is_an_error(self):
        with pytest.raises(tool.ParquetError, match="none of the columns"):
            self.load(frame()[[]].assign(other=1.0))

    def test_an_index_that_is_not_a_time_is_an_error(self):
        with pytest.raises(tool.ParquetError, match="not a time"):
            self.load(frame().reset_index(drop=True))

    def test_a_time_index_without_a_zone_is_an_error(self):
        data = frame()
        data.index = data.index.tz_localize(None)
        with pytest.raises(tool.ParquetError, match="no time zone"):
            self.load(data)


class TestPoints:
    def test_a_row_becomes_a_point_with_the_tags_the_fields_and_the_second(self):
        points = tool.build_points(frame(1), "office")
        stamp = int(START.timestamp())
        assert lines(points) == [
            "airvisual_pro,device=pro,location=office "
            f"co2=553,humidity=47,outdoor_aqi_us=33,pm1=1,pm10=2.5,pm25=1.5,temp_c=20.5 {stamp}"
        ]

    def test_a_missing_value_leaves_its_field_out(self):
        data = frame(2)
        data.loc[data.index[0], "co2"] = np.nan
        first = lines(tool.build_points(data, "office"))[0]
        assert "co2" not in first and "pm25=1.5" in first

    @pytest.mark.parametrize("unit", ["s", "ms", "us", "ns"])
    def test_the_time_is_right_whatever_the_unit_of_the_index(self, unit):
        """The real parquet file has a millisecond index."""
        data = frame(1)
        data.index = data.index.as_unit(unit)
        assert lines(tool.build_points(data, "office"))[0].endswith(f" {int(START.timestamp())}")

    def test_a_nan_is_left_out_of_the_fields(self):
        assert tool.row_fields(["pm25", "co2"], [1.5, float("nan")]) == {"pm25": 1.5}

    def test_the_point_is_written_with_second_precision(self):
        assert tool.build_points(frame(1), "office")[0].write_precision == "s"

    def test_the_import_writes_the_same_point_as_the_live_logger(self):
        """The two share the series and the time key, so an overlap overwrites."""
        imported = tool.build_points(frame(1), "office")[0]
        live = rows.make_point(
            int(START.timestamp()),
            {
                "pm25": 1.5,
                "pm10": 2.5,
                "pm1": 1.0,
                "outdoor_aqi_us": 33.0,
                "temp_c": 20.5,
                "humidity": 47.0,
                "co2": 553.0,
            },
            "office",
        )
        assert imported.to_line_protocol() == live.to_line_protocol()

    def test_the_same_input_gives_the_same_points(self):
        assert lines(tool.build_points(frame(), "office")) == lines(
            tool.build_points(frame(), "office")
        )

    def test_batches_hold_at_most_the_batch_size_and_lose_no_row(self):
        with patch.object(tool, "BATCH_SIZE", 3):
            sizes = [len(batch) for batch in tool.batches(frame(8), "office")]
        assert sizes == [3, 3, 2]


class TestSummary:
    def test_the_report_has_the_rows_the_span_the_gaps_and_the_fields(self):
        data = pd.concat([frame(3), frame(2).shift(freq=pd.Timedelta(hours=2))])
        text = "\n".join(tool.summarize(data))
        assert "rows to import: 5" in text
        assert "span: 2026-11-01T00:00:03+00:00 to 2026-11-01T02:00:13+00:00" in text
        assert "gaps over 1 h: 1" in text
        assert "pm25=5" in text

    def test_an_empty_frame_reports_no_rows(self):
        assert tool.summarize(frame(0)) == ["rows to import: 0"]


class TestRun:
    def test_a_dry_run_writes_nothing_and_says_where_it_would_write(self, capsys):
        code, client = run([])
        assert code == 0
        client.write_with_retry.assert_not_called()
        out = capsys.readouterr().out
        assert "rows to import: 4" in out
        assert "dry run: would write 4 points to air_quality_test" in out

    def test_write_sends_batches_to_the_air_quality_bucket(self):
        with patch.object(tool, "BATCH_SIZE", 3):
            code, client = run(["--write"])
        assert code == 0
        calls = client.write_with_retry.call_args_list
        assert [len(call.kwargs["record"]) for call in calls] == [3, 1]
        assert {call.kwargs["bucket"] for call in calls} == {"air_quality_test"}
        assert {call.kwargs["org"] for call in calls} == {"org"}
        client.client.close.assert_called_once()

    def test_a_second_run_writes_the_same_points(self):
        sent = []
        for _ in range(2):
            _, client = run(["--write"])
            sent.append(
                [lines(call.kwargs["record"]) for call in client.write_with_retry.call_args_list]
            )
        assert sent[0] == sent[1] and sent[0]

    def test_write_honors_the_range(self):
        stop = (START + pd.Timedelta(seconds=20)).isoformat()
        _, client = run(["--write", "--to", stop])
        assert len(client.write_with_retry.call_args.kwargs["record"]) == 2

    def test_a_range_with_no_rows_is_an_error_and_writes_nothing(self, capsys):
        code, client = run(["--write", "--from", "2030-01-01T00:00:00Z"])
        assert code == 1
        assert "no rows to import" in capsys.readouterr().err
        client.write_with_retry.assert_not_called()

    def test_a_failed_write_is_not_swallowed_and_closes_the_client(self):
        client = MagicMock()
        client.write_with_retry.side_effect = RuntimeError("influx down")
        with pytest.raises(RuntimeError):
            run(["--write"], influx=client)
        client.client.close.assert_called_once()

    def test_staging_mode_may_not_write_to_the_production_bucket(self, capsys):
        cfg = config()
        cfg.influxdb_bucket_air_quality = "air_quality"
        client = MagicMock()
        with patch.dict(os.environ, {"STAGING_MODE": "true"}):
            with patch.object(tool, "get_config", return_value=cfg):
                with patch.object(tool, "InfluxClient", return_value=client):
                    with patch.object(tool.pd, "read_parquet", return_value=frame()):
                        assert tool.main(["any.parquet", "--write"]) == 1
        assert "PRODUCTION bucket" in capsys.readouterr().err
        client.write_with_retry.assert_not_called()

    def test_a_missing_pyarrow_is_an_error_message_not_a_traceback(self, capsys):
        with patch.object(tool, "get_config", return_value=config()):
            with patch.object(tool.pd, "read_parquet", side_effect=ImportError("pyarrow")):
                assert tool.main(["any.parquet"]) == 1
        assert "pyarrow" in capsys.readouterr().err

    def test_a_missing_file_is_an_error_message_not_a_traceback(self, capsys):
        with patch.object(tool, "get_config", return_value=config()):
            assert tool.main(["/nonexistent/airvisual_pro_10s.parquet"]) == 1
        assert "error:" in capsys.readouterr().err

    def test_a_range_that_ends_before_it_starts_is_refused(self):
        with pytest.raises(SystemExit) as caught:
            tool.parse_arguments(
                ["any.parquet", "--from", "2026-11-02T00:00:00Z", "--to", "2026-11-01T00:00:00Z"]
            )
        assert caught.value.code == 2

    def test_a_time_without_an_offset_is_refused(self):
        with pytest.raises(SystemExit) as caught:
            tool.parse_arguments(["any.parquet", "--from", "2026-11-01T00:00:00"])
        assert caught.value.code == 2
