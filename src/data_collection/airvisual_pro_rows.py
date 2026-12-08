"""The rows of the AirVisual Pro values file, as InfluxDB points. Pure.

A row is `Date;Time;Timestamp;...;` with a trailing semicolon. Date and Time are
local, so only the Timestamp column (epoch seconds, UTC) is used.
"""

import datetime
import math
from dataclasses import dataclass
from typing import Optional

import influxdb_client
from influxdb_client import WritePrecision

MEASUREMENT = "airvisual_pro"
DEVICE_TAG = "pro"
SEPARATOR = ";"
TIMESTAMP_COLUMN = "Timestamp"
HEADER_START = "Date;"
# The device holds data from 2023-09; a row before 2023 is a reset clock, not a reading
MIN_TIMESTAMP_S = int(datetime.datetime(2023, 1, 1, tzinfo=datetime.timezone.utc).timestamp())
# A corrupt Timestamp far in the future would make InfluxDB reject the whole write
# batch, and the logger would retry that chunk for ever
MAX_TIMESTAMP_S = int(datetime.datetime(2100, 1, 1, tzinfo=datetime.timezone.utc).timestamp())

# File column -> field. Every field is a float, so none changes type in InfluxDB.
FIELD_COLUMNS = {
    "PM2_5(ug/m3)": "pm25",
    "AQI(US)": "aqi_us",
    "AQI(CN)": "aqi_cn",
    "PM10(ug/m3)": "pm10",
    "PM1(ug/m3)": "pm1",
    "Outdoor AQI(US)": "outdoor_aqi_us",
    "Outdoor AQI(CN)": "outdoor_aqi_cn",
    "Temperature(C)": "temp_c",
    "Humidity(%RH)": "humidity",
    "CO2(ppm)": "co2",
}
FIELD_NAMES = tuple(FIELD_COLUMNS.values())
# The header of the live file; a chunk read from the middle of a file has none
STANDARD_COLUMNS = (
    "Date",
    "Time",
    TIMESTAMP_COLUMN,
    "PM2_5(ug/m3)",
    "AQI(US)",
    "AQI(CN)",
    "PM10(ug/m3)",
    "PM1(ug/m3)",
    "Outdoor AQI(US)",
    "Outdoor AQI(CN)",
    "Temperature(C)",
    "Temperature(F)",
    "Humidity(%RH)",
    "CO2(ppm)",
)


class RowError(ValueError):
    """A row or a header that cannot be used; the message says why."""


@dataclass(frozen=True)
class Row:
    timestamp_s: int
    fields: dict


def parse_header(line: str) -> tuple:
    """The column names of a header line; a header without a Timestamp column is an error."""
    columns = tuple(name.strip() for name in line.rstrip("\r\n").split(SEPARATOR))
    if TIMESTAMP_COLUMN not in columns:
        raise RowError(f"the header has no {TIMESTAMP_COLUMN} column")
    return columns


def is_header(line: str) -> bool:
    return line.startswith(HEADER_START)


def parse_row(line: str, columns: tuple) -> Optional[Row]:
    """The row of a data line. An empty cell leaves its field out; None when no field is
    left. A cell that is not a number, or a bad Timestamp, raises RowError."""
    cells = line.rstrip("\r\n").split(SEPARATOR)
    if len(cells) < len(columns):
        raise RowError(f"the row has {len(cells)} cells, the header {len(columns)}")
    values = dict(zip(columns, cells))
    try:
        timestamp_s = int(values[TIMESTAMP_COLUMN])
    except ValueError:
        raise RowError("the Timestamp is not an integer") from None
    if not MIN_TIMESTAMP_S <= timestamp_s < MAX_TIMESTAMP_S:
        raise RowError(f"the Timestamp {timestamp_s} is outside 2023 to 2099")
    fields = {}
    for column, name in FIELD_COLUMNS.items():
        if column not in values or values[column].strip() == "":
            continue
        try:
            number = float(values[column])
        except ValueError:
            raise RowError(f"column {column} is not a number") from None
        if not math.isfinite(number):
            raise RowError(f"column {column} is not finite")
        fields[name] = number
    return Row(timestamp_s, fields) if fields else None


def make_point(timestamp_s: int, fields: dict, location: str):
    """One point; the live logger and the import write the same time key and tags."""
    point = influxdb_client.Point(MEASUREMENT).tag("location", location).tag("device", DEVICE_TAG)
    for name in FIELD_NAMES:
        if name in fields:
            point = point.field(name, float(fields[name]))
    return point.time(int(timestamp_s), WritePrecision.S)
