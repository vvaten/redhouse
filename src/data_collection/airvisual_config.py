"""The air_quality section of config.yaml, validated, and the location table."""

import bisect
import datetime
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Union

# In shared_dir: the logger holds the lock for its life, and keeps its rate state
LOCK_NAME = "outdoor.lock"
STATE_NAME = "outdoor_state.json"
LOCATIONS = ("main_entrance", "indoor", "air_intake")
# timestamp: the poll second follows the timestamp second of the newest reading
PHASE_MODES = ("sweep", "fixed", "timestamp")

SCALAR_KEYS = (
    "day_start_local",
    "day_end_local",
    "day_interval_s",
    "night_interval_s",
    "sweep_interval_s",
    "phase_mode",
    "poll_second",
    "timestamp_offset_s",
    "error_streak",
    "error_wait_s",
    "stale_alert_s",
    "http_timeout_s",
    "shared_dir",
)
LIST_KEYS = ("backoff_429_s", "locations")
POSITIVE_INT_KEYS = (
    "day_interval_s",
    "night_interval_s",
    "sweep_interval_s",
    "error_streak",
    "error_wait_s",
    "stale_alert_s",
    "http_timeout_s",
)
# The device API allows 30 calls an hour, so a poll every 120 s is the fastest
MIN_POLL_INTERVAL_S = 120
MINUTE_S = 60
CLOCK_FORMAT = "%H:%M"


@dataclass(frozen=True)
class LocationPeriod:
    """The unit hangs at `location` from `from_utc` until the next period."""

    from_utc: datetime.datetime
    location: str


def parse_utc(text: str) -> datetime.datetime:
    """Parse an ISO time that ends in Z or has an offset; a naive time is an error."""
    # Python 3.9 fromisoformat does not accept the Z suffix
    parsed = datetime.datetime.fromisoformat(text.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"time '{text}' has no UTC offset or Z")
    return parsed.astimezone(datetime.timezone.utc)


def parse_locations(entries: Any) -> tuple:
    """Validate the period table: known names, from_utc strictly ascending."""
    if not isinstance(entries, list) or not entries:
        raise ValueError("air_quality.locations must be a non-empty list")
    periods = []
    for number, entry in enumerate(entries, start=1):
        for key in ("from_utc", "location"):
            if not isinstance(entry, dict) or key not in entry:
                raise ValueError(f"air_quality.locations entry {number} lacks '{key}'")
        name = entry["location"]
        if name not in LOCATIONS:
            raise ValueError(
                f"air_quality.locations entry {number}: unknown location '{name}', "
                f"expected one of {', '.join(LOCATIONS)}"
            )
        periods.append(LocationPeriod(parse_utc(str(entry["from_utc"])), name))
    for earlier, later in zip(periods, periods[1:]):
        if later.from_utc <= earlier.from_utc:
            raise ValueError(
                f"air_quality.locations must be sorted by from_utc: "
                f"{later.from_utc.isoformat()} does not follow {earlier.from_utc.isoformat()}"
            )
    return tuple(periods)


def _int_at_least(section: dict, key: str, minimum: int) -> int:
    value = section[key]
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"air_quality.{key} must be an integer >= {minimum}, got {value!r}")
    return value


def _clock(section: dict, key: str) -> datetime.time:
    value = section[key]
    try:
        return datetime.datetime.strptime(str(value), CLOCK_FORMAT).time()
    except ValueError:
        raise ValueError(f"air_quality.{key} must be 'HH:MM', got {value!r}") from None


def _check_timestamp_phase(section: dict) -> None:
    offset_s = _int_at_least(section, "timestamp_offset_s", 0)
    if offset_s >= MINUTE_S:
        raise ValueError(f"air_quality.timestamp_offset_s {offset_s} must be below {MINUTE_S}")
    if section["phase_mode"] != "timestamp":
        return
    # Only a whole number of minutes keeps every slot on the same second
    for key in ("day_interval_s", "night_interval_s"):
        if section[key] % MINUTE_S:
            raise ValueError(
                f"air_quality.{key} {section[key]} must be whole minutes with phase_mode timestamp"
            )


def _check_shared_dir(shared_dir: str) -> None:
    # The Pi path, or a native one: the offline tools read the Pi config on Windows
    if not (PurePosixPath(shared_dir).is_absolute() or Path(shared_dir).is_absolute()):
        raise ValueError(f"air_quality.shared_dir '{shared_dir}' must be absolute")


def validate_air_quality_section(section: dict) -> dict:
    """The section with the location table parsed; a missing key raises ValueError."""
    for key in SCALAR_KEYS + LIST_KEYS:
        if key not in section:
            raise ValueError(f"Required config key 'air_quality.{key}' not found in config.yaml")
    if section["phase_mode"] not in PHASE_MODES:
        raise ValueError(
            f"air_quality.phase_mode '{section['phase_mode']}' must be one of "
            f"{', '.join(PHASE_MODES)}"
        )
    _check_shared_dir(str(section["shared_dir"]))
    for key in POSITIVE_INT_KEYS:
        _int_at_least(section, key, 1)
    for key in ("day_interval_s", "night_interval_s", "sweep_interval_s"):
        _int_at_least(section, key, MIN_POLL_INTERVAL_S)
    poll_second = _int_at_least(section, "poll_second", 0)
    if poll_second >= section["day_interval_s"]:
        raise ValueError(
            f"air_quality.poll_second {poll_second} must be below day_interval_s "
            f"{section['day_interval_s']}"
        )
    _check_timestamp_phase(section)
    if _clock(section, "day_start_local") >= _clock(section, "day_end_local"):
        raise ValueError("air_quality.day_start_local must be before day_end_local")
    backoff = section["backoff_429_s"]
    if not isinstance(backoff, list) or not backoff:
        raise ValueError(f"air_quality.backoff_429_s must be a non-empty list, got {backoff!r}")
    for step in backoff:
        if isinstance(step, bool) or not isinstance(step, int) or step < 1:
            raise ValueError(f"air_quality.backoff_429_s must hold positive integers, got {step!r}")
    validated = dict(section)
    validated["locations"] = parse_locations(section["locations"])
    return validated


def location_at(when: Union[int, float, datetime.datetime], locations: tuple) -> str:
    """The location of the unit at `when`: epoch seconds or an aware datetime."""
    if isinstance(when, datetime.datetime):
        if when.tzinfo is None:
            raise ValueError("location_at needs an aware datetime")
        instant = when
    else:
        instant = datetime.datetime.fromtimestamp(when, tz=datetime.timezone.utc)
    index = bisect.bisect_right([period.from_utc for period in locations], instant) - 1
    if index < 0:
        raise ValueError(
            f"{instant.isoformat()} is before the first location period "
            f"({locations[0].from_utc.isoformat()})"
        )
    return str(locations[index].location)
