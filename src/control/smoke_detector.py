"""Outdoor smoke plume detector (pure code, design 12 section 6.1).

A reading triggers when its combined PM2.5 is more than `excess_ug` above
the median of the previous 180 minutes, the reading is fresh, and it is
not a fog rise. Below `instant_excess_ug` the minute before must also be
over the limit, so a one-minute puff does not trigger. The caller owns the
buffer and the hold state; this module reads nothing and switches nothing.
"""

import datetime
import statistics
from dataclasses import dataclass
from typing import Optional

MINUTE = datetime.timedelta(minutes=1)

REASON_TRIGGER = "trigger"
REASON_BELOW = "below_threshold"
REASON_THIN = "thin_baseline"
REASON_STALE = "stale"
REASON_FOG = "fog_skip"
REASON_EMPTY = "no_readings"
REASON_UNCONFIRMED = "unconfirmed"


@dataclass(frozen=True)
class Reading:
    """One minute of the Outdoor unit; `ts` is the UTC minute start."""

    ts: datetime.datetime
    pm25: float
    humidity: Optional[float] = None


@dataclass(frozen=True)
class SmokeSettings:
    """Tuned from the dry run and the intake replay of 2026-11-22 to 2026-12-21."""

    excess_ug: float = 25.0
    # 1: the first minute over the limit triggers. 2: the minute before must be over too.
    confirm_minutes: int = 2
    # An excess at or above this triggers at the first minute. None: always confirm.
    instant_excess_ug: Optional[float] = 40.0
    baseline_minutes: int = 180
    min_baseline_readings: int = 90
    fresh_minutes: int = 10
    fog_humidity: float = 95.0
    fog_lookback_minutes: int = 3
    # A rise under this in the lookback, at fog humidity, is fog. None: excess_ug.
    fog_rise_ug: Optional[float] = None

    def __post_init__(self):
        if self.excess_ug <= 0:
            raise ValueError(f"excess_ug must be positive, got {self.excess_ug}")
        for name in ("baseline_minutes", "min_baseline_readings", "fresh_minutes"):
            if getattr(self, name) < 1:
                raise ValueError(f"{name} must be at least 1, got {getattr(self, name)}")
        if self.min_baseline_readings > self.baseline_minutes:
            raise ValueError("min_baseline_readings cannot exceed baseline_minutes")
        if self.fog_lookback_minutes < 1:
            raise ValueError("fog_lookback_minutes must be at least 1")
        if self.fog_rise_ug is not None and self.fog_rise_ug <= 0:
            raise ValueError(f"fog_rise_ug must be positive, got {self.fog_rise_ug}")
        self._check_confirmation()

    def _check_confirmation(self) -> None:
        if self.confirm_minutes not in (1, 2):
            raise ValueError(f"confirm_minutes must be 1 or 2, got {self.confirm_minutes}")
        instant = self.instant_excess_ug
        if self.confirm_minutes == 2 and instant is not None and instant <= self.excess_ug:
            raise ValueError(
                f"instant_excess_ug ({instant}) must be above excess_ug ({self.excess_ug}), "
                "or every minute over the limit triggers at once"
            )

    @property
    def fog_rise_limit_ug(self) -> float:
        return self.excess_ug if self.fog_rise_ug is None else self.fog_rise_ug


@dataclass(frozen=True)
class Decision:
    """The verdict on one reading. `base` and `excess` are None on a thin baseline."""

    trigger: bool
    reason: str
    ts: Optional[datetime.datetime] = None
    pm25: Optional[float] = None
    base: Optional[float] = None
    excess: Optional[float] = None
    humidity: Optional[float] = None
    n_baseline: int = 0
    fog_skip: bool = False
    stale: bool = False
    # Fog check needed the reading 3 min back and it was missing or had no baseline
    fog_unknown: bool = False


def check_sorted(readings: list) -> None:
    """Raise ValueError unless the readings have strictly rising timestamps."""
    for before, after in zip(readings, readings[1:]):
        if after.ts <= before.ts:
            raise ValueError(
                f"readings must have strictly rising timestamps: "
                f"{after.ts.isoformat()} follows {before.ts.isoformat()}"
            )


def baseline_at(readings: list, index: int, settings: SmokeSettings) -> tuple:
    """(median PM2.5, reading count) of the window before readings[index].

    The window is the baseline_minutes before its timestamp, the reading
    itself excluded. The median is None below min_baseline_readings.
    """
    start = readings[index].ts - settings.baseline_minutes * MINUTE
    values = []
    for position in range(index - 1, -1, -1):
        if readings[position].ts < start:
            break
        values.append(readings[position].pm25)
    if len(values) < settings.min_baseline_readings:
        return None, len(values)
    return statistics.median(values), len(values)


def _fog_state(readings: list, index: int, excess: float, settings: SmokeSettings) -> tuple:
    """(fog_skip, fog_unknown) for a reading that is over the excess limit."""
    reading = readings[index]
    if reading.humidity is None or reading.humidity < settings.fog_humidity:
        return False, False
    earlier_ts = reading.ts - settings.fog_lookback_minutes * MINUTE
    for position in range(index - 1, -1, -1):
        if readings[position].ts == earlier_ts:
            base, _ = baseline_at(readings, position, settings)
            if base is None:
                break
            rise = excess - (readings[position].pm25 - base)
            return rise < settings.fog_rise_limit_ug, False
        if readings[position].ts < earlier_ts:
            break
    # Smoke is the costly miss: with no reference the reading is not skipped
    return False, True


def _confirmed(readings: list, index: int, excess: float, settings: SmokeSettings) -> bool:
    """True when the reading needs no second minute, or the minute before is over the limit."""
    if settings.confirm_minutes == 1:
        return True
    if settings.instant_excess_ug is not None and excess >= settings.instant_excess_ug:
        return True
    if index == 0 or readings[index - 1].ts != readings[index].ts - MINUTE:
        return False
    base, _ = baseline_at(readings, index - 1, settings)
    return base is not None and readings[index - 1].pm25 - base > settings.excess_ug


def evaluate_reading(
    readings: list, index: int, now: datetime.datetime, settings: SmokeSettings
) -> Decision:
    """The decision on readings[index]; `readings` is sorted by time."""
    reading = readings[index]
    age = now - reading.ts
    stale = age < datetime.timedelta(0) or age > settings.fresh_minutes * MINUTE
    base, count = baseline_at(readings, index, settings)
    common = {
        "ts": reading.ts,
        "pm25": reading.pm25,
        "humidity": reading.humidity,
        "n_baseline": count,
        "stale": stale,
    }
    if base is None:
        return Decision(trigger=False, reason=REASON_THIN, **common)
    excess = reading.pm25 - base
    common.update(base=base, excess=excess)
    if excess <= settings.excess_ug:
        return Decision(trigger=False, reason=REASON_BELOW, **common)
    if stale:
        return Decision(trigger=False, reason=REASON_STALE, **common)
    fog_skip, fog_unknown = _fog_state(readings, index, excess, settings)
    if fog_skip:
        return Decision(trigger=False, reason=REASON_FOG, fog_skip=True, **common)
    if not _confirmed(readings, index, excess, settings):
        return Decision(trigger=False, reason=REASON_UNCONFIRMED, fog_unknown=fog_unknown, **common)
    return Decision(trigger=True, reason=REASON_TRIGGER, fog_unknown=fog_unknown, **common)


def evaluate(readings: list, now: datetime.datetime, settings: SmokeSettings) -> Decision:
    """The decision for a fetch: the earliest fresh reading that triggers, else the newest.

    A call brings one or two new minutes, so a plume minute that arrives
    with a later one still counts while it is fresh.
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone aware")
    if not readings:
        return Decision(trigger=False, reason=REASON_EMPTY)
    check_sorted(readings)
    oldest_fresh = None
    for index in range(len(readings) - 1, -1, -1):
        if now - readings[index].ts > settings.fresh_minutes * MINUTE:
            break
        oldest_fresh = index
    if oldest_fresh is not None:
        for index in range(oldest_fresh, len(readings)):
            decision = evaluate_reading(readings, index, now, settings)
            if decision.trigger:
                return decision
    return evaluate_reading(readings, len(readings) - 1, now, settings)
