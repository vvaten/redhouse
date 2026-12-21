"""The air quality fields of the analytics tiers: queries, record mapping, the window read.

The AirVisual Outdoor (outside the indoor spell) and the AirVisual Pro (office)
give a mean per window, and PM2.5 and CO2 also a maximum. The live tiers take
one window, the backfill a whole range with aggregateWindow.
"""

import datetime
from collections.abc import Iterable
from typing import Optional

from influxdb_client import Point

from src.common.logger import setup_logger
from src.data_collection.airvisual_pro_rows import MEASUREMENT as PRO_MEASUREMENT
from src.data_collection.airvisual_readings import MEASUREMENT as OUTDOOR_MEASUREMENT

logger = setup_logger(__name__, "analytics_base.log")

# The location tag of the Outdoor while it stood inside the house
INDOOR_LOCATION = "indoor"
MEAN = "mean"
MAX = "max"

# (measurement, field) -> analytics field of the window mean
MEAN_NAMES = {
    (OUTDOOR_MEASUREMENT, "pm25"): "aq_outdoor_pm25",
    (OUTDOOR_MEASUREMENT, "pm10"): "aq_outdoor_pm10",
    (OUTDOOR_MEASUREMENT, "pm1"): "aq_outdoor_pm1",
    (OUTDOOR_MEASUREMENT, "temp_c"): "aq_outdoor_temp",
    (OUTDOOR_MEASUREMENT, "humidity"): "aq_outdoor_humidity",
    (OUTDOOR_MEASUREMENT, "pressure_pa"): "aq_outdoor_pressure",
    (PRO_MEASUREMENT, "pm25"): "aq_office_pm25",
    (PRO_MEASUREMENT, "pm10"): "aq_office_pm10",
    (PRO_MEASUREMENT, "pm1"): "aq_office_pm1",
    (PRO_MEASUREMENT, "co2"): "aq_office_co2",
    (PRO_MEASUREMENT, "temp_c"): "aq_office_temp",
    (PRO_MEASUREMENT, "humidity"): "aq_office_humidity",
}
# (measurement, field) -> analytics field of the window maximum
MAX_NAMES = {
    (OUTDOOR_MEASUREMENT, "pm25"): "aq_outdoor_pm25_max",
    (PRO_MEASUREMENT, "pm25"): "aq_office_pm25_max",
    (PRO_MEASUREMENT, "co2"): "aq_office_co2_max",
}
AIR_QUALITY_FIELDS = tuple(MEAN_NAMES.values()) + tuple(MAX_NAMES.values())
# The analytics tiers write this field in every window
PRESENT_FIELD = "self_consumption_ratio"
# The Outdoor polls every 50 min at night, so its rows come late: a live run
# rewrites the air quality fields of the windows this far back
REFRESH_LOOKBACK = datetime.timedelta(hours=2)


def _filter(names: dict) -> str:
    """A Flux predicate that keeps the given (measurement, field) pairs."""
    parts = []
    for measurement in (OUTDOOR_MEASUREMENT, PRO_MEASUREMENT):
        fields = [field for m, field in names if m == measurement]
        if not fields:
            continue
        test = " or ".join(f'r._field == "{field}"' for field in fields)
        where = f'r._measurement == "{measurement}" and ({test})'
        if measurement == OUTDOOR_MEASUREMENT:
            where += f' and r.location != "{INDOOR_LOCATION}"'
        parts.append(f"({where})")
    return " or ".join(parts)


def _source(bucket: str, start: datetime.datetime, stop: datetime.datetime, names: dict) -> str:
    return (
        f'from(bucket: "{bucket}")\n'
        f"  |> range(start: {start.isoformat()}, stop: {stop.isoformat()})\n"
        f"  |> filter(fn: (r) => {_filter(names)})\n"
        '  |> group(columns: ["_measurement", "_field"])\n'
    )


def window_query(bucket: str, start: datetime.datetime, stop: datetime.datetime) -> str:
    """The means and maximums of one window, as the results "mean" and "max"."""
    return (
        _source(bucket, start, stop, MEAN_NAMES)
        + f'  |> mean()\n  |> yield(name: "{MEAN}")\n'
        + _source(bucket, start, stop, MAX_NAMES)
        + f'  |> max()\n  |> yield(name: "{MAX}")\n'
    )


def range_query(
    bucket: str, start: datetime.datetime, stop: datetime.datetime, interval_minutes: int
) -> str:
    """The means and maximums of every window of a range, labelled with the window start."""
    windows = f'every: {interval_minutes}m, timeSrc: "_start", createEmpty: false'
    return (
        _source(bucket, start, stop, MEAN_NAMES)
        + f'  |> aggregateWindow({windows}, fn: mean)\n  |> yield(name: "{MEAN}")\n'
        + _source(bucket, start, stop, MAX_NAMES)
        + f'  |> aggregateWindow({windows}, fn: max)\n  |> yield(name: "{MAX}")\n'
    )


def field_name(measurement: str, field: str, result: str) -> Optional[str]:
    """The analytics field of a query row; None for a row this module did not ask for."""
    names = MEAN_NAMES if result == MEAN else MAX_NAMES if result == MAX else {}
    key = (measurement, field)
    return names[key] if key in names else None


def record_row(record) -> tuple:
    """(time, measurement, field, result, value) of an InfluxDB query record. A mean()
    or max() over the whole window has no _time: its time is None."""
    values = record.values
    return (
        values["_time"] if "_time" in values else None,
        values["_measurement"],
        record.get_field(),
        values["result"],
        record.get_value(),
    )


def window_metrics(rows: Iterable[tuple]) -> dict:
    """{analytics field: value} of one window's rows; rows without a value are left out."""
    metrics = {}
    for _, measurement, field, result, value in rows:
        name = field_name(measurement, field, result)
        if name is not None and value is not None:
            metrics[name] = float(value)
    return metrics


def range_metrics(rows: Iterable[tuple]) -> dict:
    """{window start: {analytics field: value}} of a range's rows."""
    by_window: dict = {}
    for row in rows:
        metrics = window_metrics([row])
        if metrics:
            by_window.setdefault(row[0], {}).update(metrics)
    return by_window


def fetch_window(influx, bucket: str, start: datetime.datetime, stop: datetime.datetime):
    """The fields of one window; None when there is no data or the read fails, as for
    the other optional sources, so the window is still written."""
    try:
        tables = influx.query_with_retry(window_query(bucket, start, stop))
        metrics = window_metrics(record_row(r) for table in tables for r in table.records)
    except Exception as error:
        logger.error(f"Error fetching air quality data: {type(error).__name__}: {error}")
        return None
    return metrics or None


def add_fields(metrics: dict, raw_data: dict) -> None:
    """Add the window's air quality fields, when the raw data has any."""
    if "air_quality" in raw_data and raw_data["air_quality"]:
        metrics.update(raw_data["air_quality"])


def analytics_windows(influx, bucket: str, start, stop) -> set:
    """The start times of the analytics points of a range."""
    query = (
        f'from(bucket: "{bucket}")\n'
        f"  |> range(start: {start.isoformat()}, stop: {stop.isoformat()})\n"
        f'  |> filter(fn: (r) => r._measurement == "analytics" and r._field == "{PRESENT_FIELD}")\n'
        '  |> keep(columns: ["_time"])\n'
    )
    return {r.get_time() for table in influx.query_with_retry(query) for r in table.records}


def window_points(by_window: dict, existing: set) -> list:
    """One point of air quality fields per window that already has an analytics point:
    InfluxDB merges them into it."""
    points = []
    for window_start in sorted(by_window):
        if window_start not in existing:
            continue
        point = Point("analytics")
        for name, value in by_window[window_start].items():
            point = point.field(name, value)
        points.append(point.time(window_start))
    return points


def refresh_range(influx, config, tier_bucket: str, start, stop, minutes: int, write: bool):
    """Rewrite the air quality fields of the tier's windows in a range.
    (windows with air quality, analytics windows, points written or to write)."""
    query = range_query(config.influxdb_bucket_air_quality, start, stop, minutes)
    rows = (record_row(r) for table in influx.query_with_retry(query) for r in table.records)
    by_window = range_metrics(rows)
    existing = analytics_windows(influx, tier_bucket, start, stop)
    points = window_points(by_window, existing)
    if write and points:
        influx.write_with_retry(bucket=tier_bucket, org=config.influxdb_org, record=points)
    return len(by_window), len(existing), len(points)


def refresh_recent(influx, config, tier_bucket: str, window_end, minutes: int, write: bool):
    """Rewrite the air quality fields of the last REFRESH_LOOKBACK before window_end with
    the rows that came in late. Never raises: the energy windows stand."""
    try:
        start = window_end - REFRESH_LOOKBACK
        counts = refresh_range(influx, config, tier_bucket, start, window_end, minutes, write)
        logger.info(f"Air quality refreshed in {counts[2]} windows of {tier_bucket}")
    except Exception as error:
        logger.error(f"Cannot refresh the air quality fields: {type(error).__name__}: {error}")
