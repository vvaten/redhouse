"""The air quality backfill of the analytics tiers."""

import datetime
from unittest.mock import Mock

from deployment import backfill_air_quality_analytics as tool

UTC = datetime.timezone.utc
DAY = datetime.datetime(2026, 12, 20, tzinfo=UTC)


def _at(hour, minute=0):
    return DAY + datetime.timedelta(hours=hour, minutes=minute)


def air_row(time, measurement, field, result, value):
    row = Mock(values={"_time": time, "_measurement": measurement, "result": result})
    row.get_field.return_value = field
    row.get_value.return_value = value
    return row


def analytics_row(time):
    row = Mock()
    row.get_time.return_value = time
    return row


class FakeClient:
    """Answers the air quality query with `air` and the analytics query with `existing`."""

    def __init__(self, air, existing, fail_on=None):
        self.air = air
        self.existing = existing
        self.fail_on = fail_on
        self.writes = []
        self.queries = []

    def query_with_retry(self, query):
        self.queries.append(query)
        if self.fail_on is not None and f"start: {self.fail_on.isoformat()}" in query:
            raise TimeoutError("read timed out")
        if '"analytics"' in query:
            return [Mock(records=[analytics_row(t) for t in self.existing])]
        return [Mock(records=self.air)]

    def write_with_retry(self, bucket, org, record):
        self.writes.append((bucket, record))


def config():
    return Mock(
        influxdb_bucket_air_quality="air_quality",
        influxdb_bucket_analytics_15min="analytics_15min",
        influxdb_bucket_analytics_1hour="analytics_1hour",
        influxdb_org="org",
    )


AIR = [
    air_row(_at(10), "airvisual_outdoor", "pm25", "mean", 8.0),
    air_row(_at(10), "airvisual_pro", "co2", "max", 600.0),
    air_row(_at(11), "airvisual_pro", "co2", "mean", 550.0),
]


def test_only_windows_with_an_analytics_point_get_the_fields():
    client = FakeClient(AIR, existing={_at(10), _at(12)})
    line = tool.fill_day(client, config(), "1hour", DAY, DAY + tool.DAY, write=True)
    assert line == "  2026-12-20: 2 air quality windows, 2 analytics windows, 1 written"
    ((bucket, points),) = client.writes
    assert bucket == "analytics_1hour"
    (point,) = points
    protocol = point.to_line_protocol()
    assert protocol.startswith("analytics aq_office_co2_max=600,aq_outdoor_pm25=8 ")
    assert protocol.endswith(str(int(_at(10).timestamp() * 1e9)))


def test_the_tier_sets_the_window_and_the_bucket():
    client = FakeClient(AIR, existing={_at(10)})
    tool.fill_day(client, config(), "15min", DAY, DAY + tool.DAY, write=True)
    air_query = [q for q in client.queries if '"air_quality"' in q][0]
    assert "aggregateWindow(every: 15m" in air_query
    assert client.writes[0][0] == "analytics_15min"


def test_a_dry_run_writes_nothing():
    client = FakeClient(AIR, existing={_at(10), _at(11)})
    line = tool.fill_day(client, config(), "1hour", DAY, DAY + tool.DAY, write=False)
    assert line.endswith("2 to write")
    assert client.writes == []


def test_a_failed_day_is_reported_and_the_next_days_still_run(capsys):
    client = FakeClient(AIR, existing={_at(10)}, fail_on=DAY + tool.DAY)
    failed = tool.fill_tier(client, config(), "1hour", DAY, DAY + 3 * tool.DAY, write=True)
    assert failed == 1
    out = capsys.readouterr().out
    assert "ERROR 2026-12-21: TimeoutError: read timed out" in out
    assert "2026-12-22: " in out
    assert len(client.writes) == 2


def test_run_stops_at_the_last_complete_window_and_fails_on_a_failed_day(capsys):
    client = FakeClient([], existing=set(), fail_on=DAY)
    args = tool.parse_args(["--tier", "15min", "--start", "2026-12-20"])
    code = tool.run(args, client, config(), now=_at(10, 7))
    assert code == 1
    out = capsys.readouterr().out
    assert "DRY RUN" in out
    assert f"15min: {DAY.isoformat()} -> {_at(10).isoformat()}" in out


def test_both_tiers_by_default_from_the_first_pro_row():
    args = tool.parse_args([])
    assert args.tier == "both"
    assert args.start == tool.FIRST_DATA
    assert not args.write
    client = FakeClient([], existing=set())
    end = tool.FIRST_DATA + datetime.timedelta(hours=2)
    assert tool.run(tool.parse_args(["--end", end.isoformat()]), client, config(), end) == 0
    assert len([q for q in client.queries if '"air_quality"' in q]) == 2


def test_times_without_a_zone_are_utc():
    assert tool.parse_time("2025-11-27") == datetime.datetime(2025, 11, 27, tzinfo=UTC)
    assert tool.parse_time("2026-12-21T12:00:00Z") == datetime.datetime(
        2026, 12, 21, 12, tzinfo=UTC
    )
    assert tool.parse_time("2026-12-21T14:00:00+02:00") == datetime.datetime(
        2026, 12, 21, 12, tzinfo=UTC
    )
    assert tool.floor_to(_at(10, 59), 60) == _at(10)
