"""The smoke detector: pure decisions on minute readings."""

import datetime

import pytest

from src.control.smoke_detector import (
    REASON_BELOW,
    REASON_EMPTY,
    REASON_FOG,
    REASON_STALE,
    REASON_THIN,
    REASON_TRIGGER,
    Reading,
    SmokeSettings,
    baseline_at,
    evaluate,
    evaluate_reading,
)

UTC = datetime.timezone.utc
MINUTE = datetime.timedelta(minutes=1)
START = datetime.datetime(2026, 12, 1, 6, 0, tzinfo=UTC)
SETTINGS = SmokeSettings()


def quiet(count: int, pm25: float = 3.0, humidity=60.0, start=START) -> list:
    return [Reading(start + i * MINUTE, pm25, humidity) for i in range(count)]


def after(readings: list, pm25: float, humidity=60.0) -> list:
    """The readings plus one more minute."""
    return readings + [Reading(readings[-1].ts + MINUTE, pm25, humidity)]


def ramp(readings: list, step: float, count: int, humidity: float) -> list:
    """The readings plus `count` minutes rising by `step` ug/m3 a minute from 3."""
    last = readings[-1].ts
    return readings + [
        Reading(last + (i + 1) * MINUTE, 3.0 + step * (i + 1), humidity) for i in range(count)
    ]


def test_fast_plume_triggers_at_first_minute():
    readings = after(quiet(120), 60.0)
    decision = evaluate(readings, readings[-1].ts, SETTINGS)
    assert decision.trigger
    assert decision.reason == REASON_TRIGGER
    assert decision.base == 3.0
    assert decision.excess == 57.0


def test_excess_exactly_at_limit_does_not_trigger():
    readings = after(quiet(120), 23.0)
    decision = evaluate(readings, readings[-1].ts, SETTINGS)
    assert not decision.trigger
    assert decision.reason == REASON_BELOW


def test_thin_baseline_does_not_trigger():
    readings = after(quiet(89), 200.0)
    decision = evaluate(readings, readings[-1].ts, SETTINGS)
    assert not decision.trigger
    assert decision.reason == REASON_THIN
    assert decision.n_baseline == 89


def test_baseline_of_exactly_ninety_readings_is_enough():
    readings = after(quiet(90), 200.0)
    assert evaluate(readings, readings[-1].ts, SETTINGS).trigger


def test_baseline_excludes_the_current_reading_and_readings_older_than_180_minutes():
    old = quiet(30, pm25=500.0)
    recent = quiet(100, pm25=3.0, start=START + datetime.timedelta(minutes=200))
    readings = after(old + recent, 60.0)
    base, count = baseline_at(readings, len(readings) - 1, SETTINGS)
    assert base == 3.0
    assert count == 100


def test_baseline_is_a_median_so_a_past_plume_does_not_lift_it():
    readings = (
        quiet(60)
        + quiet(30, pm25=400.0, start=START + 60 * MINUTE)
        + quiet(60, start=START + 90 * MINUTE)
    )
    readings = after(readings, 50.0)
    decision = evaluate(readings, readings[-1].ts, SETTINGS)
    assert decision.base == 3.0
    assert decision.trigger


def test_old_reading_does_not_trigger():
    readings = after(quiet(120), 60.0)
    now = readings[-1].ts + datetime.timedelta(minutes=11)
    decision = evaluate(readings, now, SETTINGS)
    assert not decision.trigger
    assert decision.reason == REASON_STALE
    assert decision.stale


def test_reading_ten_minutes_old_is_fresh():
    readings = after(quiet(120), 60.0)
    now = readings[-1].ts + datetime.timedelta(minutes=10)
    assert evaluate(readings, now, SETTINGS).trigger


def test_reading_from_the_future_is_stale():
    readings = after(quiet(120), 60.0)
    decision = evaluate_reading(readings, len(readings) - 1, readings[-1].ts - MINUTE, SETTINGS)
    assert not decision.trigger
    assert decision.stale


def test_fresh_plume_minute_before_a_quiet_newest_minute_still_triggers():
    readings = after(after(quiet(120), 60.0), 3.0)
    decision = evaluate(readings, readings[-1].ts, SETTINGS)
    assert decision.trigger
    assert decision.pm25 == 60.0


def test_no_readings_gives_no_trigger():
    decision = evaluate([], START, SETTINGS)
    assert not decision.trigger
    assert decision.reason == REASON_EMPTY


def test_slow_rise_at_fog_humidity_is_skipped():
    # 5 ug/m3 a minute: at the first minute over the limit (excess 25) the excess
    # was 10 three minutes before, a rise of 15
    readings = ramp(quiet(120, humidity=97.0), 5.0, 5, 97.0)
    decision = evaluate(readings, readings[-1].ts, SETTINGS)
    assert decision.excess == 25.0
    assert decision.fog_skip
    assert not decision.trigger
    assert decision.reason == REASON_FOG


def test_fast_rise_at_fog_humidity_still_triggers():
    readings = after(quiet(120, humidity=97.0), 80.0, humidity=97.0)
    decision = evaluate(readings, readings[-1].ts, SETTINGS)
    assert decision.trigger
    assert not decision.fog_skip


def test_slow_rise_below_fog_humidity_triggers():
    readings = ramp(quiet(120, humidity=94.0), 5.0, 5, 94.0)
    assert evaluate(readings, readings[-1].ts, SETTINGS).trigger


def test_humidity_exactly_at_the_fog_limit_counts_as_fog():
    readings = ramp(quiet(120, humidity=95.0), 5.0, 5, 95.0)
    assert evaluate(readings, readings[-1].ts, SETTINGS).fog_skip


def test_fog_humidity_follows_the_settings():
    readings = ramp(quiet(120, humidity=94.0), 5.0, 5, 94.0)
    assert not evaluate(readings, readings[-1].ts, SmokeSettings(fog_humidity=90.0)).trigger


def test_fog_check_without_a_reading_three_minutes_back_does_not_skip():
    base = quiet(120, humidity=97.0)
    readings = base + [Reading(base[-1].ts + 10 * MINUTE, 40.0, 97.0)]
    decision = evaluate(readings, readings[-1].ts, SETTINGS)
    assert decision.trigger
    assert decision.fog_unknown


def test_missing_humidity_is_not_fog():
    readings = after(quiet(120, humidity=None), 60.0, humidity=None)
    assert evaluate(readings, readings[-1].ts, SETTINGS).trigger


def test_threshold_follows_the_settings():
    readings = after(quiet(120), 30.0)
    assert not evaluate(readings, readings[-1].ts, SmokeSettings(excess_ug=30.0)).trigger
    assert evaluate(readings, readings[-1].ts, SmokeSettings(excess_ug=25.0)).trigger


def test_unsorted_readings_are_refused():
    readings = quiet(120)
    readings[50], readings[51] = readings[51], readings[50]
    with pytest.raises(ValueError, match="strictly rising"):
        evaluate(readings, readings[-1].ts, SETTINGS)


def test_naive_now_is_refused():
    readings = after(quiet(120), 60.0)
    with pytest.raises(ValueError, match="timezone aware"):
        evaluate(readings, datetime.datetime(2026, 12, 1, 8, 0), SETTINGS)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"excess_ug": 0},
        {"min_baseline_readings": 200},
        {"fresh_minutes": 0},
        {"fog_lookback_minutes": 0},
        {"fog_rise_ug": -1.0},
    ],
)
def test_bad_settings_are_refused(kwargs):
    with pytest.raises(ValueError):
        SmokeSettings(**kwargs)


def test_fog_rise_limit_follows_the_settings():
    readings = ramp(quiet(120, humidity=97.0), 5.0, 5, 97.0)
    assert not evaluate(readings, readings[-1].ts, SmokeSettings(fog_rise_ug=10.0)).fog_skip


def test_reading_exactly_180_minutes_back_is_in_the_baseline():
    readings = [Reading(START, 500.0, 60.0)] + quiet(99, start=START + 81 * MINUTE)
    readings = after(readings, 60.0)
    assert (readings[-1].ts - START) / MINUTE == 180
    assert baseline_at(readings, len(readings) - 1, SETTINGS)[1] == 100
