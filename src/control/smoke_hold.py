"""Smoke hold state machine (pure code, design 12 section 6.2).

idle -> hold on a detector trigger, with the baseline frozen. hold -> idle
when the hold is old enough and the newest readings are near the frozen
baseline. This module reads nothing and switches nothing: it only says what
the hold is, and the caller acts on it. Only the `dry_run` mode exists, so
there is no code that stops the AC.
"""

import datetime
from dataclasses import dataclass
from typing import Optional

from src.control import smoke_detector as detector

MINUTE = datetime.timedelta(minutes=1)

MODE_DRY_RUN = "dry_run"

EVENT_NONE = "none"
EVENT_START = "start"
EVENT_END_CLEARED = "end_cleared"
EVENT_END_MANUAL = "end_manual"

# A trigger outside the day window: no hold starts
REASON_NIGHT = "night_trigger"

STATE_KEYS = ("active", "start", "frozen_base", "switched_off", "stale_notified")


@dataclass(frozen=True)
class HoldSettings:
    """The values of design 12 section 6.2 and owner decision 8."""

    min_hold_minutes: int = 15
    release_minutes: int = 10
    near_base_ug: float = 5.0

    def __post_init__(self):
        for name in ("min_hold_minutes", "release_minutes"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be at least 1, got {getattr(self, name)}")
        if self.near_base_ug < 0:
            raise ValueError(f"near_base_ug must not be negative, got {self.near_base_ug}")


@dataclass(frozen=True)
class HoldState:
    """`switched_off` is set only by a caller that stopped the AC; nothing in
    this module sets it."""

    active: bool = False
    start: Optional[datetime.datetime] = None
    frozen_base: Optional[float] = None
    switched_off: bool = False
    # Set at the first stale evaluation of a hold, so the mail goes out once per episode
    stale_notified: bool = False

    def __post_init__(self):
        if self.active and (self.start is None or self.frozen_base is None):
            raise ValueError("an active hold needs start and frozen_base")
        if self.active and self.start is not None and self.start.tzinfo is None:
            raise ValueError("hold start must be timezone aware")


@dataclass(frozen=True)
class HoldStep:
    """What one evaluation did. `would_off` is true on the step that starts a hold."""

    state: HoldState
    event: str
    reason: str
    would_off: bool = False
    stale_notice: bool = False
    hold_minutes: float = 0.0


def state_to_json(state: HoldState) -> dict:
    return {
        "active": state.active,
        "start": None if state.start is None else state.start.isoformat(),
        "frozen_base": state.frozen_base,
        "switched_off": state.switched_off,
        "stale_notified": state.stale_notified,
    }


def state_from_json(data: object) -> HoldState:
    """Read a saved state; a missing key or a wrong type is an error."""
    if not isinstance(data, dict):
        raise ValueError("the hold state must be a JSON object")
    for key in STATE_KEYS:
        if key not in data:
            raise ValueError(f"the hold state lacks '{key}'")
    for key in ("active", "switched_off", "stale_notified"):
        if not isinstance(data[key], bool):
            raise ValueError(f"the hold state '{key}' must be true or false, got {data[key]!r}")
    start = data["start"]
    if start is not None:
        if not isinstance(start, str):
            raise ValueError(f"the hold state 'start' must be an ISO time, got {start!r}")
        start = datetime.datetime.fromisoformat(start)
    base = data["frozen_base"]
    if base is not None and (isinstance(base, bool) or not isinstance(base, (int, float))):
        raise ValueError(f"the hold state 'frozen_base' must be a number, got {base!r}")
    return HoldState(
        active=data["active"],
        start=start,
        frozen_base=None if base is None else float(base),
        switched_off=data["switched_off"],
        stale_notified=data["stale_notified"],
    )


def _minutes_since(start: datetime.datetime, now: datetime.datetime) -> float:
    return (now - start) / MINUTE


def _near_base(readings: list, frozen_base: float, settings: HoldSettings) -> bool:
    """The last release_minutes minutes, newest included, are all present and near the base."""
    newest = readings[-1].ts
    by_minute = {reading.ts: reading.pm25 for reading in readings}
    for back in range(settings.release_minutes):
        key = newest - back * MINUTE
        if key not in by_minute or by_minute[key] > frozen_base + settings.near_base_ug:
            return False
    return True


def step(
    state: HoldState,
    decision: detector.Decision,
    readings: list,
    now: datetime.datetime,
    relay_on: Optional[bool],
    settings: HoldSettings,
    mode: str,
    *,
    daytime: bool,
) -> HoldStep:
    """One evaluation: the next state and what happened.

    `decision` is the detector's verdict on `readings` at `now`. `relay_on` is
    what the 3EM reports, None when unknown. `daytime`: a hold starts only by
    day (owner 2026-12-08); a hold that runs at the day's end continues.
    """
    if mode != MODE_DRY_RUN:
        raise ValueError(f"smoke hold mode '{mode}' is not implemented, only '{MODE_DRY_RUN}'")
    if now.tzinfo is None:
        raise ValueError("now must be timezone aware")
    if not state.active:
        if not decision.trigger:
            return HoldStep(state, EVENT_NONE, decision.reason)
        if not daytime:
            return HoldStep(state, EVENT_NONE, REASON_NIGHT)
        if decision.base is None:
            raise ValueError("a trigger decision must carry its baseline")
        started = HoldState(active=True, start=now, frozen_base=decision.base)
        return HoldStep(started, EVENT_START, decision.reason, would_off=True)
    assert state.start is not None and state.frozen_base is not None
    held = _minutes_since(state.start, now)
    # The caller stopped the AC and the 3EM now reports it on: a person turned it on
    if state.switched_off and relay_on is True:
        return HoldStep(HoldState(), EVENT_END_MANUAL, "manual_on", hold_minutes=held)
    stale = decision.ts is None or decision.stale
    if stale:
        notice = not state.stale_notified
        kept = HoldState(
            True, state.start, state.frozen_base, state.switched_off, stale_notified=True
        )
        return HoldStep(kept, EVENT_NONE, "stale_in_hold", stale_notice=notice, hold_minutes=held)
    # A fresh reading ends the episode, so the next one mails again
    kept = HoldState(True, state.start, state.frozen_base, state.switched_off, False)
    if decision.trigger:
        return HoldStep(kept, EVENT_NONE, "retrigger", hold_minutes=held)
    old_enough = held >= settings.min_hold_minutes
    if old_enough and _near_base(readings, state.frozen_base, settings):
        return HoldStep(HoldState(), EVENT_END_CLEARED, "cleared", hold_minutes=held)
    return HoldStep(kept, EVENT_NONE, "holding", hold_minutes=held)
