"""The IQAir device API reply, as readings and as InfluxDB points. Pure."""

import datetime
import email.utils
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Optional

import influxdb_client
from influxdb_client import WritePrecision

from src.common.logger import setup_logger
from src.data_collection.airvisual_config import location_at

logger = setup_logger(__name__)

MEASUREMENT = "airvisual_outdoor"
POLL_MEASUREMENT = "airvisual_poll"
DEVICE_TAG = "outdoor"
UTC = datetime.timezone.utc
MINUTE_S = 60

# Reading key -> field, for a plain number; the nested ones are read apart
PLAIN_FIELDS = {"pr": "pressure_pa", "hm": "humidity", "tp": "temp_c"}
# One type per poll field, so a field never changes type in InfluxDB
POLL_FIELD_TYPES = {
    "http_status": int,
    "rate_limit": int,
    "rate_remaining": int,
    "retry_after_s": float,
    "n_readings": int,
    "n_new": int,
    "newest_age_s": float,
    "delay_lo_s": float,
    "delay_hi_s": float,
    "got_new_minute": int,
    "fetch_ms": float,
    "clock_skew_s": float,
    "poll_second": int,
    "slot_error_s": float,
    "interval_s": int,
    "cadence": int,
}


class ParseError(ValueError):
    """The reply cannot be stored: the call is rejected as a whole."""


@dataclass(frozen=True)
class Reading:
    """One minute of the device. `ts` is the stamp of the reading (second :49);
    its minute is the time key, the same as the dashboard export has."""

    ts: datetime.datetime
    fields: Mapping[str, float]

    @property
    def minute(self) -> datetime.datetime:
        return self.ts.replace(second=0, microsecond=0)


@dataclass(frozen=True)
class RateHeaders:
    limit: Optional[int]
    remaining: Optional[int]
    retry_after_s: Optional[float]
    date_s: Optional[float]


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _parse_ts(value: object) -> datetime.datetime:
    if not isinstance(value, str):
        raise ParseError("a reading has no 'ts' text")
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ParseError("a reading has a 'ts' that is not an ISO time") from None
    if parsed.tzinfo is None:
        raise ParseError("a reading has a 'ts' without a UTC offset")
    return parsed.astimezone(UTC)


def _number(value: object, name: str) -> float:
    if not _is_number(value):
        raise ParseError(f"reading field '{name}' is not a number")
    return float(value)  # type: ignore[arg-type]


def _nested(reading: dict, key: str, inner: str, name: str, missing: list) -> Optional[float]:
    """reading[key][inner] as a number; None, and noted in `missing`, when absent or null."""
    node = reading[key] if key in reading else None
    if not isinstance(node, dict) or inner not in node or node[inner] is None:
        missing.append(name)
        return None
    return _number(node[inner], name)


def _fields_of(reading: dict, missing: list) -> dict:
    """The fields of one reading; ts and pm25 are required, the rest may be null."""
    if "pm25" not in reading or not isinstance(reading["pm25"], dict):
        raise ParseError("a reading has no 'pm25' object")
    pm25 = reading["pm25"]
    if "conc" not in pm25 or pm25["conc"] is None:
        raise ParseError("a reading has no pm25 concentration")
    fields = {"pm25": _number(pm25["conc"], "pm25")}
    pm1 = reading["pm1"] if "pm1" in reading else None
    # A plain number in historical, an object in current
    if isinstance(pm1, dict):
        found = _nested(reading, "pm1", "conc", "pm1", missing)
    elif pm1 is None:
        missing.append("pm1")
        found = None
    else:
        found = _number(pm1, "pm1")
    wanted = {
        "pm1": found,
        "pm10": _nested(reading, "pm10", "conc", "pm10", missing),
        "aqi_us": _nested(reading, "pm25", "aqius", "aqi_us", missing),
        "aqi_cn": _nested(reading, "pm25", "aqicn", "aqi_cn", missing),
    }
    for key, name in PLAIN_FIELDS.items():
        if key not in reading or reading[key] is None:
            missing.append(name)
            wanted[name] = None
        else:
            wanted[name] = _number(reading[key], name)
    fields.update({name: value for name, value in wanted.items() if value is not None})
    return fields


def parse_response(body: Any) -> list:
    """The readings of `historical.instant`, oldest first, one per minute.

    A missing ts or pm25 raises ParseError and rejects the call. Another
    null or missing field is left out, with one warning for the call."""
    if not isinstance(body, dict) or "historical" not in body:
        raise ParseError("the reply has no 'historical' object")
    historical = body["historical"]
    if not isinstance(historical, dict) or "instant" not in historical:
        raise ParseError("the reply has no 'historical.instant' list")
    instant = historical["instant"]
    if not isinstance(instant, list) or not instant:
        raise ParseError("'historical.instant' is not a list with readings")
    by_minute: dict = {}
    missing: list = []
    for raw in instant:
        if not isinstance(raw, dict) or "ts" not in raw:
            raise ParseError("a reading has no 'ts'")
        ts = _parse_ts(raw["ts"])
        fields = _fields_of(raw, missing)
        fields["stamp_s"] = float(ts.second)
        reading = Reading(ts, fields)
        # Two stamps in one minute: the later one is the reading of that minute
        if reading.minute not in by_minute or ts > by_minute[reading.minute].ts:
            by_minute[reading.minute] = reading
    if missing:
        counts = {name: missing.count(name) for name in sorted(set(missing))}
        logger.warning(f"Readings with a null or missing field, left out: {counts}")
    return [by_minute[minute] for minute in sorted(by_minute)]


def readings_to_points(readings: list, locations: tuple) -> list:
    """One point per reading, keyed by its minute: a second write of the same
    minute overwrites it with the same values."""
    points = []
    for reading in readings:
        point = influxdb_client.Point(MEASUREMENT)
        point = point.tag("location", location_at(reading.minute, locations))
        point = point.tag("device", DEVICE_TAG)
        for name, value in reading.fields.items():
            point = point.field(name, float(value))
        points.append(point.time(reading.minute, WritePrecision.S))
    return points


def poll_point(phase_mode: str, when_s: float, fields: Mapping[str, float]) -> Any:
    """The point of one API call, at the time the call started."""
    point = influxdb_client.Point(POLL_MEASUREMENT).tag("phase_mode", phase_mode)
    for name, value in fields.items():
        point = point.field(name, POLL_FIELD_TYPES[name](value))
    return point.time(round(when_s * 1000), WritePrecision.MS)


def _header_number(value: Optional[str], name: str, kind: type) -> Optional[Any]:
    if value is None:
        return None
    try:
        number = kind(value.strip())
    except ValueError:
        number = None
    if number is None or not math.isfinite(number) or number < 0:
        logger.warning(f"Header {name} is not a number of zero or more")
        return None
    return number


def parse_headers(headers: Mapping[str, str]) -> RateHeaders:
    """The rate limit headers and the server clock; an absent header is None."""
    lowered = {name.lower(): value for name, value in headers.items()}

    def pick(name: str) -> Optional[str]:
        return lowered[name] if name in lowered else None

    date_s = None
    date_text = pick("date")
    if date_text is not None:
        try:
            date_s = email.utils.parsedate_to_datetime(date_text).timestamp()
        except (TypeError, ValueError):
            logger.warning("Header Date is not an HTTP date")
    return RateHeaders(
        limit=_header_number(pick("x-ratelimit-limit"), "X-RateLimit-Limit", int),
        remaining=_header_number(pick("x-ratelimit-remaining"), "X-RateLimit-Remaining", int),
        retry_after_s=_header_number(pick("retry-after"), "Retry-After", float),
        date_s=date_s,
    )
