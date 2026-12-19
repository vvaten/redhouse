"""The load_control "actual" point: one load command that was sent."""

import datetime

from influxdb_client import Point


def actual_point(
    program_date: str, load_id: str, command: str, result: dict, reason: str, load_power_kw: float
) -> Point:
    """The point for a command sent at result["actual_time"]; power is counted only when ON."""
    # A naive datetime is read as UTC, which shifts the point by the offset
    timestamp = datetime.datetime.fromtimestamp(result["actual_time"], tz=datetime.timezone.utc)
    is_on = command == "ON"
    return (
        Point("load_control")
        .tag("program_date", program_date)
        .tag("load_id", load_id)
        .tag("data_type", "actual")
        .field("command", command)
        .field("power_kw", load_power_kw if is_on else 0.0)
        .field("is_on", is_on)
        .field("is_evu_off", command == "EVU")
        .field("scheduled_time", result["scheduled_time"])
        .field("actual_time", result["actual_time"])
        .field("delay_seconds", result["delay_seconds"])
        .field("success", result["success"])
        .field("reason", reason)
        .time(timestamp)
    )
