"""The live analytics runners refresh the air quality fields of recent windows."""

import datetime
from unittest.mock import MagicMock

import pytest

from src.aggregation import run_analytics_1hour, run_analytics_15min

UTC = datetime.timezone.utc
WINDOW_END = datetime.datetime(2026, 12, 21, 23, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("runner", "aggregator_name", "bucket", "minutes"),
    [
        (run_analytics_15min, "Analytics15MinAggregator", "analytics_15min", 15),
        (run_analytics_1hour, "Analytics1HourAggregator", "analytics_1hour", 60),
    ],
)
@pytest.mark.parametrize("dry_run", [False, True])
def test_each_run_refreshes_the_recent_windows(
    monkeypatch, runner, aggregator_name, bucket, minutes, dry_run
):
    config = MagicMock(
        influxdb_bucket_analytics_15min="analytics_15min",
        influxdb_bucket_analytics_1hour="analytics_1hour",
    )
    client = MagicMock()
    aggregator = MagicMock(config=config)
    aggregator.aggregate_window.return_value = {"consumption_avg": 1.0}
    refresh = MagicMock()
    monkeypatch.setattr(runner, "get_config", lambda: config)
    monkeypatch.setattr(runner, "InfluxClient", lambda _config: client)
    monkeypatch.setattr(runner, aggregator_name, lambda _client, _config: aggregator)
    monkeypatch.setattr(runner, "find_gaps", lambda *args: [])
    monkeypatch.setattr(runner.air_quality_fields, "refresh_recent", refresh)

    assert runner.run_aggregation(WINDOW_END, dry_run=dry_run) is True

    refresh.assert_called_once_with(client, config, bucket, WINDOW_END, minutes, not dry_run)
    client.close.assert_called_once()
