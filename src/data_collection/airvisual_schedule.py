"""When the AirVisual Outdoor logger calls the IQAir device API, and what a
reply or an error does to the next call. Pure: no clock, no file, no network."""

import bisect
import datetime
import math
from dataclasses import dataclass
from typing import Optional

from src.common.local_time import HELSINKI
from src.data_collection.airvisual_config import CLOCK_FORMAT, MIN_POLL_INTERVAL_S, MINUTE_S

CADENCE_DAY = 0
CADENCE_NIGHT = 1
CADENCE_HOLD = 2

OK = "ok"
RATE_LIMITED = "rate_limited"
ERROR = "error"

# The device API resets its call count at the top of every clock hour
WINDOW_S = 3600
# A 0 this soon after the hour may predate the reset: retry once this far past it
RESET_GUARD_S = 20
# X-RateLimit-Limit of the device API
MAX_CALLS_PER_WINDOW = 30
# A longer Retry-After is a mistake, and an endless wait would stop the logger
MAX_RETRY_AFTER_S = 86400.0
# Day, night, day: three steps at most, or the settings are inconsistent
MAX_STEPS = 4

STATE_KEYS = (
    "calls",
    "error_streak",
    "backoff_index",
    "not_before",
    "alerts_sent",
    "window_start",
    "window_remaining",
)
# The keys a state file had before the logger followed the server's call window
WINDOW_KEYS = ("window_start", "window_remaining")


@dataclass(frozen=True)
class Poll:
    """The next call. `when` is its slot time, or its real time when it is
    unscheduled; the call log records it either way."""

    when: float
    cadence: int
    interval_s: int
    scheduled: bool


@dataclass(frozen=True)
class Outcome:
    """What one call came to."""

    kind: str
    remaining: Optional[int] = None
    retry_after_s: Optional[float] = None


def initial_state() -> dict:
    return {
        "calls": [],
        "error_streak": 0,
        "backoff_index": 0,
        "not_before": 0.0,
        "alerts_sent": {},
        "window_start": None,
        "window_remaining": None,
    }


def validate_state(state: object) -> dict:
    """The state read from the file; a missing key or a wrong type raises ValueError."""
    if not isinstance(state, dict):
        raise ValueError("the rate state is not a JSON object")
    if not any(key in state for key in WINDOW_KEYS):
        # A file from before the window keys: the server's window is not known yet
        state = {**state, "window_start": None, "window_remaining": None}
    for key in STATE_KEYS:
        if key not in state:
            raise ValueError(f"the rate state lacks '{key}'")
    _check_types(state)
    validated = dict(state)
    validated["not_before"] = 0.0 if state["not_before"] is None else float(state["not_before"])
    validated["calls"] = sorted(float(call) for call in state["calls"])
    return validated


def _check_types(state: dict) -> None:
    calls = state["calls"]
    if not isinstance(calls, list) or not all(_is_finite(call) for call in calls):
        raise ValueError("the rate state 'calls' must be a list of finite epoch seconds")
    if state["not_before"] is not None and not _is_finite(state["not_before"]):
        raise ValueError("the rate state 'not_before' must be a finite number or null")
    for key in ("error_streak", "backoff_index"):
        if isinstance(state[key], bool) or not isinstance(state[key], int) or state[key] < 0:
            raise ValueError(f"the rate state '{key}' must be a non-negative integer")
    alerts = state["alerts_sent"]
    if not isinstance(alerts, dict) or not all(_is_finite(sent) for sent in alerts.values()):
        raise ValueError("the rate state 'alerts_sent' must be an object of finite epoch seconds")
    _check_window_types(state)


def _check_window_types(state: dict) -> None:
    if state["window_start"] is not None and not _is_finite(state["window_start"]):
        raise ValueError("the rate state 'window_start' must be a finite number or null")
    remaining = state["window_remaining"]
    if remaining is not None and (
        isinstance(remaining, bool) or not isinstance(remaining, int) or remaining < 0
    ):
        raise ValueError("the rate state 'window_remaining' must be a non-negative integer or null")


def _is_finite(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def drop_future(state: dict, now: float) -> tuple:
    """(state, number dropped) without the entries that the clock of now says
    cannot be right: a call or a mail more than an hour ahead of `now`, and a wait
    further ahead than the longest Retry-After. `now` must come from a synchronized clock. The wall clock was wrong when they were
    written (the Pi has no RTC). A wait of an hour or two is a real 429 back-off."""
    limit = now + WINDOW_S
    calls = [call for call in state["calls"] if call <= limit]
    dropped = len(state["calls"]) - len(calls)
    updated = {**state, "calls": calls}
    if state["not_before"] > now + MAX_RETRY_AFTER_S:
        updated["not_before"] = 0.0
        dropped += 1
    # A mail stamped by a clock that ran ahead would hold back the later mails
    alerts = {kind: sent for kind, sent in state["alerts_sent"].items() if sent <= limit}
    dropped += len(state["alerts_sent"]) - len(alerts)
    updated["alerts_sent"] = alerts
    if state["window_start"] is not None and state["window_start"] > limit:
        if updated["not_before"] > state["window_start"]:
            # The wait for the end of that window came from the same wrong clock
            updated["not_before"] = 0.0
            dropped += 1
        updated["window_start"] = None
        updated["window_remaining"] = None
        dropped += 1
    return updated, dropped


def _local_clock(seconds: float) -> datetime.time:
    return datetime.datetime.fromtimestamp(seconds, HELSINKI).time()


def _clock_setting(settings: dict, key: str) -> datetime.time:
    return datetime.datetime.strptime(str(settings[key]), CLOCK_FORMAT).time()


def is_day(seconds: float, settings: dict) -> bool:
    """Day by the Helsinki clock, so the window follows summer time."""
    start = _clock_setting(settings, "day_start_local")
    end = _clock_setting(settings, "day_end_local")
    return start <= _local_clock(seconds) < end


def _local_boundary(seconds: float, clock: datetime.time, days_ahead: int) -> float:
    local = datetime.datetime.fromtimestamp(seconds, HELSINKI)
    date = local.date() + datetime.timedelta(days=days_ahead)
    return float(
        HELSINKI.localize(datetime.datetime.combine(date, clock), is_dst=False).timestamp()
    )


def _next_boundary(seconds: float, settings: dict, key: str) -> float:
    """The first Helsinki `key` clock time after `seconds`."""
    clock = _clock_setting(settings, key)
    boundary = _local_boundary(seconds, clock, 0)
    if boundary <= seconds:
        boundary = _local_boundary(seconds, clock, 1)
    return boundary


def _grid_slot(seconds: float, interval_s: int, offset_s: int) -> float:
    """The first slot at or after `seconds`; slots sit at k * interval + offset."""
    return math.ceil((seconds - offset_s) / interval_s) * interval_s + offset_s


def earliest_call(state: dict) -> float:
    """The earliest time the rate rules allow a call: 120 s after the last
    call, at most 30 calls in 3600 s, and any wait a reply or an error set."""
    calls = state["calls"]
    earliest = float(state["not_before"])
    if calls:
        earliest = max(earliest, calls[-1] + MIN_POLL_INTERVAL_S)
    if len(calls) >= MAX_CALLS_PER_WINDOW:
        earliest = max(earliest, calls[-MAX_CALLS_PER_WINDOW] + WINDOW_S)
    return earliest


def _day_interval(settings: dict) -> int:
    key = "sweep_interval_s" if settings["phase_mode"] == "sweep" else "day_interval_s"
    return int(settings[key])


def next_poll(
    now: float,
    state: dict,
    settings: dict,
    hold: bool = False,
    unscheduled: bool = False,
    poll_second: Optional[int] = None,
) -> Poll:
    """The next call at or after `now`. The latest of the rate rules and the
    slot grid wins. `hold` keeps the day cadence at night. `unscheduled` asks
    for a call as soon as the rate rules allow, such as the one at start-up.
    `poll_second` moves the grid; None means the configured poll_second."""
    start = max(now, earliest_call(state))
    day_s = _day_interval(settings)
    offset_s = int(settings["poll_second"]) if poll_second is None else poll_second
    if hold:
        return _poll_on_grid(start, day_s, offset_s, CADENCE_HOLD, unscheduled)
    if unscheduled:
        cadence = CADENCE_DAY if is_day(start, settings) else CADENCE_NIGHT
        interval_s = day_s if cadence == CADENCE_DAY else int(settings["night_interval_s"])
        return Poll(start, cadence, interval_s, False)
    for _ in range(MAX_STEPS):
        if is_day(start, settings):
            slot = _grid_slot(start, day_s, offset_s)
            limit = _next_boundary(start, settings, "day_end_local")
            cadence, interval_s = CADENCE_DAY, day_s
        else:
            interval_s = int(settings["night_interval_s"])
            slot = _grid_slot(start, interval_s, offset_s)
            limit = _next_boundary(start, settings, "day_start_local")
            cadence = CADENCE_NIGHT
        if slot < limit:
            return Poll(slot, cadence, interval_s, True)
        start = limit
    raise ValueError("no poll slot found: check day_start_local and day_end_local")


def _poll_on_grid(
    start: float, interval_s: int, offset_s: int, cadence: int, unscheduled: bool
) -> Poll:
    if unscheduled:
        return Poll(start, cadence, interval_s, False)
    slot = _grid_slot(start, interval_s, offset_s)
    return Poll(slot, cadence, interval_s, True)


def poll_second_after(timestamp_s: float, settings: dict) -> int:
    """The poll second timestamp_offset_s after the second of a reading's timestamp."""
    return (int(timestamp_s) + int(settings["timestamp_offset_s"])) % MINUTE_S


def log_call(state: dict, when: float) -> dict:
    """The state with a call at `when` (its slot time) in the call log. It is
    logged before the call goes out, so a stop during the call cannot lose it."""
    updated = dict(state)
    calls = list(state["calls"])
    bisect.insort(calls, float(when))
    updated["calls"] = [call for call in calls if call > calls[-1] - WINDOW_S]
    return updated


def record_call(state: dict, settings: dict, when: float, outcome: Outcome, now: float) -> dict:
    """The state after a call logged at `when` (its slot time) that ended at `now`."""
    return record_outcome(log_call(state, when), settings, outcome, now)


def record_outcome(state: dict, settings: dict, outcome: Outcome, now: float) -> dict:
    """The state after the call that ended at `now`, which is in the log already."""
    updated = dict(state)
    not_before = float(state["not_before"])
    if outcome.kind == OK:
        updated["error_streak"] = 0
        updated["backoff_index"] = 0
    elif outcome.kind == RATE_LIMITED:
        backoff_s = _backoff_wait_s(state, settings, outcome)
        updated["backoff_index"] = int(state["backoff_index"]) + 1
        not_before = max(not_before, now + backoff_s)
    else:
        updated["error_streak"] = int(state["error_streak"]) + 1
        if updated["error_streak"] >= int(settings["error_streak"]):
            not_before = max(not_before, now + int(settings["error_wait_s"]))
    if outcome.remaining is not None:
        updated.update(_follow_window(state, outcome.remaining, now))
    if budget_empty(outcome):
        not_before = max(not_before, budget_wait_end(now))
    updated["not_before"] = not_before
    return updated


def budget_empty(outcome: Outcome) -> bool:
    """The reply says no call is left in the server's window. A 429 has its own back-off."""
    return outcome.kind != RATE_LIMITED and outcome.remaining is not None and outcome.remaining <= 0


def window_end(start: float) -> float:
    """The end of the server's window that holds `start`: the next full hour."""
    return float((math.floor(start / WINDOW_S) + 1) * WINDOW_S)


def budget_wait_end(reply_s: float) -> float:
    """When a call may go after a reply at `reply_s` counted 0."""
    hour_start = window_end(reply_s) - WINDOW_S
    if reply_s < hour_start + RESET_GUARD_S:
        return hour_start + RESET_GUARD_S
    return hour_start + WINDOW_S


def _follow_window(state: dict, remaining: int, now: float) -> dict:
    """The server's window is the clock hour. A reply in a later hour, or with a
    count above the last one, is in a new window that starts at this reply."""
    last = state["window_remaining"]
    start = state["window_start"]
    if last is None or start is None or remaining > last or now >= window_end(start):
        start = now
    return {"window_start": start, "window_remaining": remaining}


def _backoff_wait_s(state: dict, settings: dict, outcome: Outcome) -> float:
    if outcome.retry_after_s is not None:
        return min(float(outcome.retry_after_s), MAX_RETRY_AFTER_S)
    steps = settings["backoff_429_s"]
    return float(steps[min(int(state["backoff_index"]), len(steps) - 1)])
