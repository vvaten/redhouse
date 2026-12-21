"""
Bulk data fetching and processing for analytics backfill.

Pre-fetches a full day of source data in a few queries, then slices locally
into windows -- ~96x fewer queries than the per-window approach. InfluxDB
takes the per-window means of the minute-level sensor data.
"""

import datetime

from influxdb_client import Point

from src.aggregation import air_quality_fields
from src.aggregation.analytics_base import WEATHER_FIELDS, WEATHER_FILTER, emeters_point
from src.aggregation.quarter_prices import (
    PRICE_LOOKBACK,
    bill_periods,
    ceil_hour,
    floor_hour,
    spot_points,
)
from src.common.influx_client import InfluxClient


def bulk_fetch_emeters(client: InfluxClient, config, start, end) -> list:
    """Fetch all emeters_5min data for a range in one query."""
    bucket = config.influxdb_bucket_emeters_5min
    query = f"""
from(bucket: "{bucket}")
  |> range(start: {start.isoformat()}, stop: {end.isoformat()})
  |> filter(fn: (r) => r._measurement == "energy")
  |> pivot(rowKey:["_time"], columnKey: ["_field"], valueColumn: "_value")
"""
    tables = client.query_with_retry(query)
    return [emeters_point(record) for table in tables for record in table.records]


def bulk_fetch_spotprices(client: InfluxClient, config, start, end) -> list:
    """The spot price points of the whole hours that the range touches, with
    the price in force at their start. Points before 2023-09-06 have no
    price_sell; they get one with today's buyback margin."""
    bucket = config.influxdb_bucket_spotprice
    margin = config.spot_prices_config["production_buyback_margin"]
    query = f"""
from(bucket: "{bucket}")
  |> range(start: {(floor_hour(start) - PRICE_LOOKBACK).isoformat()}, stop: {ceil_hour(end).isoformat()})
  |> filter(fn: (r) => r._measurement == "spot")
  |> pivot(rowKey:["_time"], columnKey: ["_field"], valueColumn: "_value")
"""
    return spot_points(client.query_with_retry(query), margin)


def _window_means(
    client: InfluxClient, query: str, interval_minutes: int, rename=lambda field: field
) -> dict:
    """{window start: {renamed field: mean}}, with InfluxDB taking the mean
    of each window, as the live aggregators do with mean()."""
    query += (
        f"  |> aggregateWindow(every: {interval_minutes}m, fn: mean,"
        ' timeSrc: "_start", createEmpty: false)\n'
    )
    means: dict = {}
    for table in client.query_with_retry(query):
        for record in table.records:
            name = rename(record.get_field())
            means.setdefault(record.get_time(), {})[name] = record.get_value()
    return means


def bulk_fetch_weather(client: InfluxClient, config, start, end, interval_minutes: int) -> dict:
    """The weather means per window of a range."""
    bucket = config.influxdb_bucket_weather
    query = f"""
from(bucket: "{bucket}")
  |> range(start: {start.isoformat()}, stop: {end.isoformat()})
  |> filter(fn: (r) => r._measurement == "weather")
  |> filter(fn: (r) => {WEATHER_FILTER})
"""
    return _window_means(client, query, interval_minutes, WEATHER_FIELDS.__getitem__)


def bulk_fetch_humidities(client: InfluxClient, config, start, end, interval_minutes: int) -> dict:
    """The humidity means per window of a range, named hum_<sensor>."""
    bucket = config.influxdb_bucket_temperatures
    query = f"""
from(bucket: "{bucket}")
  |> range(start: {start.isoformat()}, stop: {end.isoformat()})
  |> filter(fn: (r) => r._measurement == "humidities")
"""
    return _window_means(client, query, interval_minutes, lambda field: f"hum_{field}")


def bulk_fetch_temperatures(
    client: InfluxClient, config, start, end, interval_minutes: int
) -> dict:
    """The temperature means per window of a range."""
    bucket = config.influxdb_bucket_temperatures
    query = f"""
from(bucket: "{bucket}")
  |> range(start: {start.isoformat()}, stop: {end.isoformat()})
  |> filter(fn: (r) => r._measurement == "temperatures")
"""
    return _window_means(client, query, interval_minutes)


def bulk_fetch_air_quality(client: InfluxClient, config, start, end, interval_minutes: int) -> dict:
    """The air quality means and maximums per window of a range. Optional, as in the
    live tiers: a failed read leaves the fields out and the energy windows stand."""
    try:
        bucket = config.influxdb_bucket_air_quality
        query = air_quality_fields.range_query(bucket, start, end, interval_minutes)
        tables = client.query_with_retry(query)
        rows = [air_quality_fields.record_row(r) for table in tables for r in table.records]
    except Exception as error:
        print(f"  WARNING no air quality {start.isoformat()}: {type(error).__name__}: {error}")
        return {}
    return air_quality_fields.range_metrics(rows)


def slice_emeters(all_emeters: list, window_start, window_end) -> list:
    """Slice pre-fetched emeters data into a single window."""
    return [p for p in all_emeters if window_start <= p["time"] < window_end]


def _of_window(means: dict, window_start):
    return means[window_start] if window_start in means else None


# raw data key -> the bulk read of its per-window values
WINDOW_SOURCES = {
    "weather": bulk_fetch_weather,
    "temperatures": bulk_fetch_temperatures,
    "humidities": bulk_fetch_humidities,
    "air_quality": bulk_fetch_air_quality,
}


def fetch_and_process_day(
    client: InfluxClient,
    config,
    aggregator,
    day_start,
    day_end,
    interval_minutes: int,
    iter_windows_fn,
    write_to_influx: bool,
) -> tuple:
    """Fetch all source data for one day, process windows, return points.

    Returns (points_list, ok_count, skip_count).
    """
    emeters = bulk_fetch_emeters(client, config, day_start, day_end)
    spotprices = bulk_fetch_spotprices(client, config, day_start, day_end)
    means = {
        name: fetch(client, config, day_start, day_end, interval_minutes)
        for name, fetch in WINDOW_SOURCES.items()
    }

    return process_day_windows(
        aggregator,
        emeters,
        spotprices,
        means,
        day_start,
        day_end,
        interval_minutes,
        iter_windows_fn,
        write_to_influx,
    )


def process_day_windows(
    aggregator,
    emeters: list,
    spotprices: list,
    means: dict,
    day_start,
    day_end,
    interval_minutes: int,
    iter_windows_fn,
    write_to_influx: bool,
) -> tuple:
    """Process all windows within a day from pre-fetched data. `means` holds
    {raw data key: {window start: fields}} of the WINDOW_SOURCES.

    Returns (points_list, ok_count, skip_count).
    """
    const_interval = datetime.timedelta(minutes=interval_minutes)
    points = []
    day_ok = 0
    day_skip = 0

    for window_end in iter_windows_fn(day_start, day_end, interval_minutes):
        window_start = window_end - const_interval
        emeters_slice = slice_emeters(emeters, window_start, window_end)
        if not emeters_slice:
            day_skip += 1
            continue

        raw_data = {
            "emeters": emeters_slice,
            "spotprice": bill_periods(spotprices, window_start, window_end),
        }
        raw_data.update({name: _of_window(m, window_start) for name, m in means.items()})

        metrics = aggregator.calculate_metrics(raw_data, window_start, window_end)
        if not metrics:
            day_skip += 1
            continue
        used = sum(1 for p in emeters_slice if p["consumption_diff"] is not None)
        if used < interval_minutes // 5:
            print(f"  PARTIAL {window_start.isoformat()} {used}/{interval_minutes // 5}")
        if "net_cost" not in metrics:
            # A rewrite keeps the costs an earlier run stored for this window
            print(f"  NO PRICE {window_start.isoformat()}")

        if write_to_influx:
            point = Point("analytics")
            for field_name, value in metrics.items():
                if field_name != "time" and value is not None:
                    point.field(field_name, value)
            point.time(window_start)
            points.append(point)

        day_ok += 1

    return points, day_ok, day_skip
