"""The air quality fields of the analytics tiers."""

import datetime
from unittest.mock import Mock

from src.aggregation import air_quality_fields as aq

UTC = datetime.timezone.utc
START = datetime.datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
STOP = START + datetime.timedelta(minutes=15)
OUT = "airvisual_outdoor"
PRO = "airvisual_pro"


def record(measurement, field, result, value, time=None):
    values = {"_measurement": measurement, "result": result, "_value": value, "_field": field}
    if time is not None:
        values["_time"] = time
    row = Mock(values=values)
    row.get_field.return_value = field
    row.get_value.return_value = value
    return row


def test_the_field_set_is_the_agreed_one():
    assert set(aq.AIR_QUALITY_FIELDS) == {
        "aq_outdoor_pm25",
        "aq_outdoor_pm10",
        "aq_outdoor_pm1",
        "aq_outdoor_temp",
        "aq_outdoor_humidity",
        "aq_outdoor_pressure",
        "aq_outdoor_pm25_max",
        "aq_office_pm25",
        "aq_office_pm10",
        "aq_office_pm1",
        "aq_office_co2",
        "aq_office_temp",
        "aq_office_humidity",
        "aq_office_pm25_max",
        "aq_office_co2_max",
    }


def test_window_query_reads_both_units_without_the_indoor_spell():
    query = aq.window_query("air_quality", START, STOP)
    assert query.count('from(bucket: "air_quality")') == 2
    assert f"range(start: {START.isoformat()}, stop: {STOP.isoformat()})" in query
    assert 'r._measurement == "airvisual_outdoor"' in query
    assert 'r._measurement == "airvisual_pro"' in query
    assert query.count('r.location != "indoor"') == 2
    assert 'r._field == "pressure_pa"' in query
    assert 'group(columns: ["_measurement", "_field"])' in query
    assert 'mean()\n  |> yield(name: "mean")' in query
    assert 'max()\n  |> yield(name: "max")' in query


def test_the_max_part_asks_only_for_pm25_and_co2():
    max_part = aq.window_query("air_quality", START, STOP).split('yield(name: "mean")')[1]
    assert 'r._field == "pm25"' in max_part
    assert 'r._field == "co2"' in max_part
    assert 'r._field == "humidity"' not in max_part


def test_range_query_labels_each_window_with_its_start():
    query = aq.range_query("air_quality_staging", START, STOP, 60)
    assert 'from(bucket: "air_quality_staging")' in query
    assert 'aggregateWindow(every: 60m, timeSrc: "_start", createEmpty: false, fn: mean)' in query
    assert 'aggregateWindow(every: 60m, timeSrc: "_start", createEmpty: false, fn: max)' in query


def test_field_names_follow_the_result():
    assert aq.field_name(OUT, "pm25", "mean") == "aq_outdoor_pm25"
    assert aq.field_name(OUT, "pm25", "max") == "aq_outdoor_pm25_max"
    assert aq.field_name(PRO, "co2", "max") == "aq_office_co2_max"
    assert aq.field_name(PRO, "humidity", "max") is None
    assert aq.field_name(PRO, "aqi_us", "mean") is None
    assert aq.field_name(PRO, "pm25", "_result") is None


def test_record_row_has_no_time_for_a_whole_window_mean():
    assert aq.record_row(record(PRO, "co2", "mean", 550.0)) == (None, PRO, "co2", "mean", 550.0)
    with_time = aq.record_row(record(PRO, "co2", "max", 600.0, START))
    assert with_time == (START, PRO, "co2", "max", 600.0)


def test_window_metrics_skip_unknown_fields_and_missing_values():
    rows = [
        (None, OUT, "pm25", "mean", 8),
        (None, OUT, "pm25", "max", 12.0),
        (None, PRO, "co2", "mean", None),
        (None, PRO, "aqi_us", "mean", 20.0),
    ]
    assert aq.window_metrics(rows) == {"aq_outdoor_pm25": 8.0, "aq_outdoor_pm25_max": 12.0}


def test_range_metrics_group_the_rows_by_window_start():
    later = START + datetime.timedelta(minutes=15)
    rows = [
        (START, OUT, "pm25", "mean", 8.0),
        (START, PRO, "co2", "max", 600.0),
        (later, OUT, "pm25", "mean", 9.0),
        (later, PRO, "aqi_us", "mean", 20.0),
    ]
    assert aq.range_metrics(rows) == {
        START: {"aq_outdoor_pm25": 8.0, "aq_office_co2_max": 600.0},
        later: {"aq_outdoor_pm25": 9.0},
    }


def test_fetch_window_returns_the_fields():
    influx = Mock()
    influx.query_with_retry.return_value = [
        Mock(records=[record(OUT, "pm25", "mean", 8.0), record(PRO, "co2", "max", 600.0)])
    ]
    fields = aq.fetch_window(influx, "air_quality", START, STOP)
    assert fields == {"aq_outdoor_pm25": 8.0, "aq_office_co2_max": 600.0}
    assert 'from(bucket: "air_quality")' in influx.query_with_retry.call_args.args[0]


def test_fetch_window_without_data_is_none():
    influx = Mock()
    influx.query_with_retry.return_value = []
    assert aq.fetch_window(influx, "air_quality", START, STOP) is None


def test_a_failed_read_is_none_and_logged(caplog):
    influx = Mock()
    influx.query_with_retry.side_effect = OSError("timed out")
    assert aq.fetch_window(influx, "air_quality", START, STOP) is None
    assert "Error fetching air quality data: OSError: timed out" in caplog.text


def test_add_fields_adds_only_present_data():
    metrics = {"consumption_avg": 1.0}
    aq.add_fields(metrics, {"air_quality": {"aq_office_co2": 550.0}})
    assert metrics == {"consumption_avg": 1.0, "aq_office_co2": 550.0}
    aq.add_fields(metrics, {"air_quality": None})
    aq.add_fields(metrics, {})
    assert metrics == {"consumption_avg": 1.0, "aq_office_co2": 550.0}


class RefreshClient:
    """Air quality rows for two windows; an analytics point only at START."""

    def __init__(self, fail=False):
        self.fail = fail
        self.queries = []
        self.writes = []

    def query_with_retry(self, query):
        self.queries.append(query)
        if self.fail:
            raise TimeoutError("read timed out")
        if '"analytics"' in query:
            row = Mock()
            row.get_time.return_value = START
            return [Mock(records=[row])]
        return [
            Mock(
                records=[
                    record(OUT, "pm25", "mean", 8.0, START),
                    record(OUT, "pm25", "mean", 9.0, STOP),
                ]
            )
        ]

    def write_with_retry(self, bucket, org, record):
        self.writes.append((bucket, org, record))


def refresh_config():
    return Mock(influxdb_bucket_air_quality="air_quality", influxdb_org="org")


def test_refresh_range_writes_only_windows_with_an_analytics_point():
    client = RefreshClient()
    counts = aq.refresh_range(client, refresh_config(), "analytics_15min", START, STOP, 15, True)
    assert counts == (2, 1, 1)
    ((bucket, org, points),) = client.writes
    assert (bucket, org) == ("analytics_15min", "org")
    assert points[0].to_line_protocol() == (
        f"analytics aq_outdoor_pm25=8 {int(START.timestamp())}000000000"
    )
    assert f'r._field == "{aq.PRESENT_FIELD}"' in client.queries[1]


def test_refresh_range_without_write_writes_nothing():
    client = RefreshClient()
    assert aq.refresh_range(client, refresh_config(), "a", START, STOP, 15, False) == (2, 1, 1)
    assert client.writes == []


def test_refresh_recent_reads_the_last_two_hours():
    client = RefreshClient()
    aq.refresh_recent(client, refresh_config(), "analytics_1hour", STOP, 60, True)
    expected = f"range(start: {(STOP - aq.REFRESH_LOOKBACK).isoformat()}, stop: {STOP.isoformat()})"
    assert expected in client.queries[0]
    assert "aggregateWindow(every: 60m" in client.queries[0]
    assert len(client.writes) == 1


def test_refresh_recent_never_raises(caplog):
    aq.refresh_recent(RefreshClient(fail=True), refresh_config(), "a", STOP, 15, True)
    assert "Cannot refresh the air quality fields: TimeoutError: read timed out" in caplog.text
