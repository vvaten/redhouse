"""Tests for the AirVisual Outdoor poll schedule and its rate rules."""

import bisect
import datetime
import json
import random

import pytest
import pytz

from src.data_collection import airvisual_schedule as sched
from src.data_collection.airvisual_config import validate_air_quality_section

HELSINKI = pytz.timezone("Europe/Helsinki")
UTC = datetime.timezone.utc
SECTION = {
    "day_start_local": "07:00",
    "day_end_local": "22:00",
    "day_interval_s": 120,
    "night_interval_s": 3000,
    "sweep_interval_s": 125,
    "phase_mode": "fixed",
    "poll_second": 20,
    "timestamp_offset_s": 20,
    "backoff_429_s": [900, 1800, 3600],
    "error_streak": 3,
    "error_wait_s": 600,
    "stale_alert_s": 600,
    "http_timeout_s": 20,
    "shared_dir": "/var/lib/redhouse-shared/airvisual_outdoor",
    "locations": [{"from_utc": "2025-11-01T00:00:00Z", "location": "main_entrance"}],
}
HOUR_S = 3600
GAP_AT_TRANSITION_S = 3000 + 120


def make_settings(**overrides):
    return validate_air_quality_section({**SECTION, **overrides})


def utc_s(year, month, day, hour=0, minute=0, second=0):
    return datetime.datetime(year, month, day, hour, minute, second, tzinfo=UTC).timestamp()


def local_s(year, month, day, hour=0, minute=0):
    naive = datetime.datetime(year, month, day, hour, minute)
    return HELSINKI.localize(naive, is_dst=False).timestamp()


def ok(remaining=None):
    return sched.Outcome(sched.OK, remaining)


def state_with_calls(calls, **changes):
    return {**sched.initial_state(), "calls": list(calls), **changes}


def run_day(settings, start_s, end_s):
    """Every call from start_s to end_s with a fast, clean server."""
    state = sched.initial_state()
    now, calls = start_s, []
    while True:
        poll = sched.next_poll(now, state, settings)
        if poll.when >= end_s:
            return calls
        state = sched.record_call(state, settings, poll.when, ok(), poll.when + 0.5)
        calls.append(poll.when)
        now = poll.when + 0.5


def max_in_window(calls):
    """The most calls in any (t - 3600, t] with t a call."""
    worst = 0
    for index, when in enumerate(calls):
        first = bisect.bisect_right(calls, when - HOUR_S)
        worst = max(worst, index + 1 - first)
    return worst


class TestDayWindow:
    @pytest.mark.parametrize(
        "moment, expected",
        [
            # Summer time, UTC+3: day starts at 04:00 UTC and ends before 19:00 UTC
            (utc_s(2026, 7, 1, 3, 59, 59), False),
            (utc_s(2026, 7, 1, 4, 0, 0), True),
            (utc_s(2026, 7, 1, 18, 59, 59), True),
            (utc_s(2026, 7, 1, 19, 0, 0), False),
            # Winter time, UTC+2: day starts at 05:00 UTC and ends before 20:00 UTC
            (utc_s(2026, 1, 15, 4, 59, 59), False),
            (utc_s(2026, 1, 15, 5, 0, 0), True),
            (utc_s(2026, 1, 15, 19, 59, 59), True),
            (utc_s(2026, 1, 15, 20, 0, 0), False),
        ],
    )
    def test_day_follows_the_helsinki_clock(self, moment, expected):
        assert sched.is_day(moment, make_settings()) is expected


class TestSlots:
    def test_day_slots_sit_on_the_poll_second_of_the_120_s_grid(self):
        settings = make_settings()
        poll = sched.next_poll(local_s(2026, 12, 2, 12, 0), sched.initial_state(), settings)
        assert poll.cadence == sched.CADENCE_DAY
        assert poll.interval_s == 120
        assert poll.scheduled
        assert poll.when % 120 == 20
        assert poll.when >= local_s(2026, 12, 2, 12, 0)

    def test_a_slot_at_now_is_taken(self):
        settings = make_settings()
        slot = local_s(2026, 12, 2, 12, 0) // 120 * 120 + 120 + 20
        assert sched.next_poll(slot, sched.initial_state(), settings).when == slot

    def test_the_sweep_polls_every_125_s_so_the_slot_moves_5_s_later_each_cycle(self):
        settings = make_settings(phase_mode="sweep")
        calls = run_day(settings, local_s(2026, 12, 2, 12, 0), local_s(2026, 12, 2, 13, 0))
        assert {b - a for a, b in zip(calls, calls[1:])} == {125}
        assert {(b - a) % 120 for a, b in zip(calls, calls[1:])} == {5}

    def test_night_slots_come_every_3000_s(self):
        settings = make_settings()
        calls = run_day(settings, local_s(2026, 12, 2, 23, 0), local_s(2026, 12, 3, 6, 0))
        assert {b - a for a, b in zip(calls, calls[1:])} == {3000}
        assert all(not sched.is_day(call, settings) for call in calls)

    def test_a_given_poll_second_moves_the_day_slots(self):
        settings = make_settings()
        now = local_s(2026, 12, 2, 12, 0)
        poll = sched.next_poll(now, sched.initial_state(), settings, poll_second=14)
        assert poll.when % 120 == 14
        assert now <= poll.when < now + 120

    def test_a_given_poll_second_moves_the_night_slots(self):
        settings = make_settings()
        poll = sched.next_poll(
            local_s(2026, 12, 2, 23, 0), sched.initial_state(), settings, poll_second=14
        )
        assert (poll.cadence, poll.when % 3000) == (sched.CADENCE_NIGHT, 14)

    def test_a_given_poll_second_moves_the_hold_slots(self):
        settings = make_settings()
        poll = sched.next_poll(
            local_s(2026, 12, 2, 23, 0), sched.initial_state(), settings, hold=True, poll_second=14
        )
        assert (poll.cadence, poll.when % 120) == (sched.CADENCE_HOLD, 14)

    @pytest.mark.parametrize(
        ("timestamp_second", "offset_s", "expected"),
        [(54, 20, 14), (49, 20, 9), (45, 20, 5), (53, 0, 53)],
    )
    def test_the_poll_second_is_the_timestamp_second_plus_the_offset(
        self, timestamp_second, offset_s, expected
    ):
        settings = make_settings(timestamp_offset_s=offset_s)
        timestamp_s = local_s(2026, 12, 2, 12, 0) + timestamp_second
        assert sched.poll_second_after(timestamp_s, settings) == expected

    def test_the_first_day_slot_follows_the_day_start_not_the_last_night_slot(self):
        settings = make_settings()
        poll = sched.next_poll(local_s(2026, 12, 3, 6, 59), sched.initial_state(), settings)
        assert poll.cadence == sched.CADENCE_DAY
        assert local_s(2026, 12, 3, 7, 0) <= poll.when < local_s(2026, 12, 3, 7, 2)

    def test_a_hold_keeps_the_day_cadence_at_night(self):
        settings = make_settings()
        now = local_s(2026, 12, 3, 2, 0)
        poll = sched.next_poll(now, sched.initial_state(), settings, hold=True)
        assert poll.cadence == sched.CADENCE_HOLD
        assert poll.interval_s == 120
        assert poll.when - now < 120

    def test_an_unscheduled_call_is_at_now_when_the_rules_allow(self):
        settings = make_settings()
        now = local_s(2026, 12, 2, 12, 0) + 33.3
        poll = sched.next_poll(now, sched.initial_state(), settings, unscheduled=True)
        assert (poll.when, poll.scheduled) == (now, False)


class TestAcrossClockChanges:
    """Slots count from the epoch, so a clock change adds or skips no slot."""

    @pytest.mark.parametrize("day", [(2026, 3, 29), (2026, 10, 25)])
    def test_no_night_gap_beyond_the_night_interval_plus_a_day_slot(self, day):
        settings = make_settings()
        before = datetime.date(*day) - datetime.timedelta(days=1)
        start = local_s(before.year, before.month, before.day, 12, 0)
        end = local_s(day[0], day[1], day[2], 23, 0) + 2 * HOUR_S
        calls = run_day(settings, start, end)
        night_gaps = [b - a for a, b in zip(calls, calls[1:]) if not sched.is_day(a, settings)]
        assert night_gaps
        assert max(night_gaps) <= GAP_AT_TRANSITION_S
        assert max(b - a for a, b in zip(calls, calls[1:])) <= GAP_AT_TRANSITION_S

    def test_the_repeated_hour_adds_no_slot_and_no_gap(self):
        settings = make_settings()
        calls = run_day(settings, local_s(2026, 10, 25, 0, 0), local_s(2026, 10, 25, 7, 0))
        # 00:00 to 07:00 is 8 h of epoch time that day: 28800 s, a call every 3000 s
        assert {b - a for a, b in zip(calls, calls[1:]) if b < calls[-1]} <= {3000}
        assert len(calls) in (9, 10)

    def test_the_skipped_hour_adds_no_gap_either(self):
        settings = make_settings()
        calls = run_day(settings, local_s(2026, 3, 29, 0, 0), local_s(2026, 3, 29, 7, 0))
        assert {b - a for a, b in zip(calls, calls[1:])} == {3000}

    def test_the_day_window_keeps_its_clock_time_on_both_change_days(self):
        settings = make_settings()
        for day in ((2026, 3, 29), (2026, 10, 25)):
            first_day_call = min(
                call
                for call in run_day(settings, local_s(*day, 5, 0), local_s(*day, 9, 0))
                if sched.is_day(call, settings)
            )
            assert local_s(*day, 7, 0) <= first_day_call < local_s(*day, 7, 2)


class TestRateRules:
    def test_a_call_waits_120_s_after_the_last_one(self):
        settings = make_settings()
        state = state_with_calls([1000.0])
        assert sched.next_poll(1010.0, state, settings, unscheduled=True).when == 1120.0

    def test_30_calls_in_3600_s_are_allowed_and_the_31st_waits(self):
        settings = make_settings()
        # A day slot grid, so 30 calls 120 s apart fill 3480 s
        first = local_s(2026, 12, 2, 12, 0) // 120 * 120 + 20
        calls = [first + 120 * i for i in range(30)]
        state = state_with_calls(calls)
        poll = sched.next_poll(calls[-1] + 1, state, settings, unscheduled=True)
        assert poll.when == calls[0] + HOUR_S

    def test_a_log_of_30_calls_closer_than_120_s_still_holds_the_31st_for_an_hour(self):
        """The 120 s gap alone would allow a call at 2860; the hourly limit does not."""
        settings = make_settings()
        calls = [1000.0 + 60 * i for i in range(30)]
        poll = sched.next_poll(calls[-1] + 1, state_with_calls(calls), settings, unscheduled=True)
        assert poll.when == calls[0] + HOUR_S

    def test_29_calls_in_the_window_leave_room_for_the_30th(self):
        settings = make_settings()
        calls = [1000.0 + 120 * i for i in range(29)]
        poll = sched.next_poll(calls[-1] + 1, state_with_calls(calls), settings, unscheduled=True)
        assert poll.when == calls[-1] + 120

    def test_steady_day_polling_keeps_all_slots_and_30_calls_an_hour(self):
        settings = make_settings()
        calls = run_day(settings, local_s(2026, 12, 2, 8, 0), local_s(2026, 12, 2, 12, 0))
        assert {b - a for a, b in zip(calls, calls[1:])} == {120}
        assert max_in_window(calls) == 30

    def test_the_log_keeps_the_slot_time_not_the_fetch_time(self):
        settings = make_settings()
        slot = local_s(2026, 12, 2, 12, 0) // 120 * 120 + 140
        state = sched.record_call(sched.initial_state(), settings, slot, ok(), slot + 1.9)
        assert state["calls"] == [slot]

    def test_the_log_drops_calls_older_than_an_hour_but_keeps_the_newest(self):
        settings = make_settings()
        state = state_with_calls([1000.0, 1600.0, 5000.0])
        state = sched.record_call(state, settings, 5120.0, ok(), 5121.0)
        assert state["calls"] == [1600.0, 5000.0, 5120.0]

    def test_a_late_slot_logged_out_of_order_stays_sorted(self):
        settings = make_settings()
        state = state_with_calls([1000.0, 2000.0])
        state = sched.record_call(state, settings, 1500.0, ok(), 2001.0)
        assert state["calls"] == [1000.0, 1500.0, 2000.0]

    @pytest.mark.parametrize("remaining", [None, 29, 3, 1])
    def test_a_count_above_0_does_not_hold_the_next_call_back(self, remaining):
        settings = make_settings()
        state = sched.record_call(sched.initial_state(), settings, 1000.0, ok(remaining), 1001.0)
        assert state["not_before"] == 0.0
        assert sched.next_poll(1002.0, state, settings, unscheduled=True).when == 1120.0

    def test_at_0_the_next_call_waits_for_the_next_full_hour(self):
        settings = make_settings()
        first = 7200.0 + 20
        state = sched.record_call(sched.initial_state(), settings, first, ok(29), first + 1)
        for number, remaining in enumerate(range(28, -1, -1), start=1):
            when = first + 120 * number
            state = sched.record_call(state, settings, when, ok(remaining), when + 1)
        assert (state["window_start"], state["window_remaining"]) == (first + 1, 0)
        assert state["not_before"] == 10800.0
        assert sched.next_poll(10000.0, state, settings, unscheduled=True).when == 10800.0 + 20

    def test_a_night_call_in_the_previous_hour_does_not_delay_the_day(self):
        """Both night calls count 29: the 07:00 call is in a new hour, so the
        window that runs out at 07:58 ends at 08:00."""
        settings = make_settings()
        night = local_s(2026, 12, 19, 6, 20) + 20
        state = sched.record_call(sched.initial_state(), settings, night, ok(29), night + 1)
        first = local_s(2026, 12, 19, 7, 0) + 20
        for number, remaining in enumerate(range(29, -1, -1)):
            when = first + 120 * number
            state = sched.record_call(state, settings, when, ok(remaining), when + 1)
        assert state["not_before"] == local_s(2026, 12, 19, 8, 0)
        poll = sched.next_poll(first + 120 * 29 + 1, state, settings)
        assert poll.when == local_s(2026, 12, 19, 8, 0) + 20

    def test_an_equal_count_in_a_later_hour_starts_a_new_window(self):
        settings = make_settings()
        state = sched.record_call(sched.initial_state(), settings, 1000.0, ok(29), 1001.0)
        state = sched.record_call(state, settings, 3700.0, ok(29), 3701.0)
        assert state["window_start"] == 3701.0

    def test_a_higher_count_starts_a_new_window_at_its_reply(self):
        settings = make_settings()
        state = sched.record_call(sched.initial_state(), settings, 1000.0, ok(5), 1001.0)
        state = sched.record_call(state, settings, 1200.0, ok(4), 1201.0)
        assert state["window_start"] == 1001.0
        state = sched.record_call(state, settings, 1400.0, ok(29), 1401.0)
        assert (state["window_start"], state["window_remaining"]) == (1401.0, 29)

    def test_an_equal_count_stays_in_the_window(self):
        settings = make_settings()
        state = sched.record_call(sched.initial_state(), settings, 1000.0, ok(5), 1001.0)
        state = sched.record_call(state, settings, 1200.0, ok(5), 1201.0)
        assert state["window_start"] == 1001.0

    def test_a_reply_after_the_window_end_starts_a_new_window(self):
        settings = make_settings()
        state = sched.record_call(sched.initial_state(), settings, 1000.0, ok(29), 1001.0)
        state = sched.record_call(state, settings, 4700.0, ok(29), 4701.0)
        assert state["window_start"] == 4701.0

    def test_a_reply_at_the_full_hour_starts_a_new_window(self):
        settings = make_settings()
        state = sched.record_call(sched.initial_state(), settings, 1000.0, ok(5), 1001.0)
        state = sched.record_call(state, settings, 3500.0, ok(5), 3599.5)
        assert state["window_start"] == 1001.0
        state = sched.record_call(state, settings, 3599.0, ok(5), 3600.0)
        assert state["window_start"] == 3600.0

    def test_a_reply_without_a_count_keeps_the_window(self):
        settings = make_settings()
        state = sched.record_call(sched.initial_state(), settings, 1000.0, ok(5), 1001.0)
        state = sched.record_call(state, settings, 1200.0, ok(), 1201.0)
        assert (state["window_start"], state["window_remaining"]) == (1001.0, 5)

    def test_a_first_count_of_0_waits_for_the_next_full_hour(self):
        settings = make_settings()
        state = sched.record_call(sched.initial_state(), settings, 1000.0, ok(0), 1001.0)
        assert state["not_before"] == 3600.0
        assert sched.next_poll(1002.0, state, settings, unscheduled=True).when == 3600.0

    def test_a_0_just_after_the_hour_retries_after_the_reset_guard(self):
        """The call may have counted in the old hour, or the server reset late."""
        settings = make_settings()
        state = sched.record_call(sched.initial_state(), settings, 3600.0, ok(0), 3605.0)
        assert state["not_before"] == 3600.0 + sched.RESET_GUARD_S

    def test_a_0_after_the_reset_guard_waits_for_the_next_full_hour(self):
        settings = make_settings()
        state = sched.record_call(sched.initial_state(), settings, 3618.0, ok(0), 3620.0)
        assert state["not_before"] == 7200.0

    def test_at_0_after_the_stored_window_ended_the_wait_ends_at_the_next_full_hour(self):
        settings = make_settings()
        state = {**sched.initial_state(), "window_start": 0.0, "window_remaining": 1}
        state = sched.record_call(state, settings, 5000.0, ok(0), 5001.0)
        assert (state["window_start"], state["not_before"]) == (5001.0, 7200.0)

    def test_an_error_reply_at_0_also_waits_for_the_end_of_the_window(self):
        settings = make_settings()
        state = sched.record_call(sched.initial_state(), settings, 1000.0, ok(3), 1001.0)
        outcome = sched.Outcome(sched.ERROR, remaining=0)
        state = sched.record_call(state, settings, 1200.0, outcome, 1201.0)
        assert state["not_before"] == 3600.0

    @pytest.mark.parametrize("start, end", [(0.0, 3600.0), (3599.9, 3600.0), (3600.0, 7200.0)])
    def test_the_window_ends_at_the_next_full_hour(self, start, end):
        assert sched.window_end(start) == end

    def test_a_429_at_0_keeps_its_own_back_off(self):
        settings = make_settings()
        state = sched.record_call(sched.initial_state(), settings, 1000.0, ok(3), 1001.0)
        outcome = sched.Outcome(sched.RATE_LIMITED, remaining=0)
        state = sched.record_call(state, settings, 1200.0, outcome, 1201.0)
        assert state["not_before"] == 1201.0 + 900

    def test_a_429_with_retry_after_waits_that_long(self):
        settings = make_settings()
        outcome = sched.Outcome(sched.RATE_LIMITED, retry_after_s=1234.0)
        state = sched.record_call(sched.initial_state(), settings, 1000.0, outcome, 1001.0)
        assert state["not_before"] == 1001.0 + 1234.0
        assert sched.next_poll(1500.0, state, settings, unscheduled=True).when == 2235.0

    def test_a_429_without_retry_after_backs_off_in_steps_and_ok_resets_them(self):
        settings = make_settings()
        state = sched.initial_state()
        waits = []
        for number in range(5):
            when = 10000.0 * (number + 1)
            outcome = sched.Outcome(sched.RATE_LIMITED)
            state = sched.record_call(state, settings, when, outcome, when)
            waits.append(state["not_before"] - when)
        assert waits == [900, 1800, 3600, 3600, 3600]
        state = sched.record_call(state, settings, 90000.0, ok(), 90000.0)
        assert state["backoff_index"] == 0
        outcome = sched.Outcome(sched.RATE_LIMITED)
        state = sched.record_call(state, settings, 99000.0, outcome, 99000.0)
        assert state["not_before"] == 99900.0

    def test_errors_get_no_retry_until_the_streak_then_a_long_wait(self):
        settings = make_settings()
        state = sched.initial_state()
        error = sched.Outcome(sched.ERROR)
        for number in (1, 2):
            state = sched.record_call(state, settings, 1000.0 * number, error, 1000.0 * number)
            assert state["not_before"] == 0.0
        state = sched.record_call(state, settings, 3000.0, error, 3000.0)
        assert state["not_before"] == 3600.0
        assert sched.next_poll(3100.0, state, settings).when >= 3600.0

    def test_an_ok_call_resets_the_error_streak(self):
        settings = make_settings()
        state = state_with_calls([], error_streak=2)
        state = sched.record_call(state, settings, 1000.0, ok(), 1000.0)
        state = sched.record_call(state, settings, 2000.0, sched.Outcome(sched.ERROR), 2000.0)
        assert (state["error_streak"], state["not_before"]) == (1, 0.0)

    def test_the_log_and_the_outcome_can_be_recorded_apart(self):
        settings = make_settings()
        logged = sched.log_call(sched.initial_state(), 1000.0)
        assert logged["calls"] == [1000.0] and logged["error_streak"] == 0
        done = sched.record_outcome(logged, settings, sched.Outcome(sched.ERROR), 1001.0)
        assert done == sched.record_call(
            sched.initial_state(), settings, 1000.0, sched.Outcome(sched.ERROR), 1001.0
        )

    def test_a_huge_retry_after_is_capped_at_a_day(self):
        settings = make_settings()
        outcome = sched.Outcome(sched.RATE_LIMITED, retry_after_s=1e12)
        state = sched.record_call(sched.initial_state(), settings, 1000.0, outcome, 1001.0)
        assert state["not_before"] == 1001.0 + sched.MAX_RETRY_AFTER_S

    def test_the_latest_wait_wins(self):
        settings = make_settings()
        state = state_with_calls([], not_before=50000.0)
        state = sched.record_call(state, settings, 1000.0, ok(0), 1001.0)
        assert state["not_before"] == 50000.0


class TestState:
    def test_a_missing_key_is_refused(self):
        for key in sched.STATE_KEYS:
            state = {k: v for k, v in sched.initial_state().items() if k != key}
            with pytest.raises(ValueError, match=key):
                sched.validate_state(state)

    def test_a_wrong_type_is_refused(self):
        for key, bad in (
            ("calls", "x"),
            ("calls", [True]),
            ("not_before", "1"),
            ("error_streak", -1),
            ("backoff_index", 1.5),
            ("alerts_sent", []),
            ("window_start", "1"),
            ("window_remaining", -1),
            ("window_remaining", 1.5),
            ("window_remaining", True),
        ):
            with pytest.raises(ValueError):
                sched.validate_state({**sched.initial_state(), key: bad})

    @pytest.mark.parametrize(
        "key, bad",
        [
            ("calls", [float("nan")]),
            ("calls", [float("inf")]),
            ("calls", [1.0, "2"]),
            ("not_before", float("nan")),
            ("not_before", float("inf")),
            ("not_before", "soon"),
            ("alerts_sent", {"stale": float("nan")}),
            ("alerts_sent", {"stale": "now"}),
            ("alerts_sent", {"stale": None}),
        ],
    )
    def test_a_value_that_is_not_a_finite_number_aborts_the_start(self, key, bad):
        with pytest.raises(ValueError, match=key):
            sched.validate_state({**sched.initial_state(), key: bad})

    def test_a_file_from_before_the_window_keys_reads_as_an_unknown_window(self):
        state = sched.initial_state()
        old = {k: v for k, v in state.items() if k not in sched.WINDOW_KEYS}
        assert sched.validate_state(old) == state

    def test_a_window_start_over_an_hour_ahead_of_the_clock_is_dropped(self):
        state = {**state_with_calls([]), "window_start": 4601.0, "window_remaining": 3}
        kept, dropped = sched.drop_future(state, 1000.0)
        assert (kept["window_start"], kept["window_remaining"], dropped) == (None, None, 1)
        state = {**state, "window_start": 4600.0}
        assert sched.drop_future(state, 1000.0) == (state, 0)

    def test_a_dropped_window_start_also_drops_the_wait_taken_from_it(self):
        state = {**state_with_calls([]), "window_start": 9000.0, "window_remaining": 0}
        state["not_before"] = 9000.0 + sched.WINDOW_S
        kept, dropped = sched.drop_future(state, 1000.0)
        assert (kept["not_before"], dropped) == (0.0, 2)

    def test_a_dropped_window_start_keeps_an_earlier_wait(self):
        state = {**state_with_calls([]), "window_start": 9000.0, "window_remaining": 0}
        state["not_before"] = 2000.0
        assert sched.drop_future(state, 1000.0)[0]["not_before"] == 2000.0

    def test_a_null_not_before_means_none(self):
        state = sched.validate_state({**sched.initial_state(), "not_before": None})
        assert state["not_before"] == 0.0

    def test_entries_over_an_hour_ahead_of_the_clock_are_dropped(self):
        state = state_with_calls([100.0, 5000.0, 4000.0 + 3601], not_before=1000.0 + 86401)
        kept, dropped = sched.drop_future(state, 1000.0)
        # 5000 and 7601 are over 4600 (an hour past the clock); 100 is not
        assert kept["calls"] == [100.0]
        assert (kept["not_before"], dropped) == (0.0, 3)

    def test_an_alert_time_over_an_hour_ahead_is_dropped_and_a_recent_one_kept(self):
        state = {**state_with_calls([]), "alerts_sent": {"stale": 5000.0, "old": 900.0}}
        kept, dropped = sched.drop_future(state, 1000.0)
        assert (kept["alerts_sent"], dropped) == ({"old": 900.0}, 1)

    def test_entries_within_an_hour_of_the_clock_are_kept(self):
        state = state_with_calls([100.0, 4600.0], not_before=1000.0 + 86400)
        kept, dropped = sched.drop_future(state, 1000.0)
        assert (kept, dropped) == (state, 0)

    def test_the_state_survives_a_json_round_trip(self):
        state = state_with_calls(
            [1.5, 2.5], error_streak=2, not_before=9.0, window_start=1.5, window_remaining=28
        )
        assert sched.validate_state(json.loads(json.dumps(state))) == state


class TestSimulatedRuns:
    """The call log never shows more than 30 calls in any 3600 s."""

    def simulate(self, settings, start_s, hours, seed):
        rng = random.Random(seed)
        end_s = start_s + hours * HOUR_S
        state = sched.initial_state()
        now, unscheduled, calls = start_s, True, []
        while now < end_s:
            # A smoke hold at night: day cadence for two hours of each night
            hold = sched.is_day(now, settings) is False and (int(now) // HOUR_S) % 5 == 0
            poll = sched.next_poll(now, state, settings, hold=hold, unscheduled=unscheduled)
            unscheduled = False
            ended = poll.when + rng.uniform(0.3, 2.5)
            roll = rng.random()
            if roll < 0.03:
                outcome = sched.Outcome(sched.RATE_LIMITED, retry_after_s=rng.choice([None, 600.0]))
            elif roll < 0.06:
                outcome = sched.Outcome(sched.ERROR)
            else:
                outcome = ok(rng.choice([None, None, 2, 25]))
            state = sched.record_call(state, settings, poll.when, outcome, ended)
            calls.append(poll.when)
            now = ended
            if rng.random() < 0.02:
                state = sched.validate_state(json.loads(json.dumps(state)))
                now += rng.uniform(1, 40)
                unscheduled = True
        return calls

    @pytest.mark.parametrize("phase_mode", ["sweep", "fixed"])
    @pytest.mark.parametrize("seed", [1, 2, 3])
    def test_72_hours_with_429s_errors_holds_and_restarts(self, phase_mode, seed):
        settings = make_settings(phase_mode=phase_mode)
        calls = self.simulate(settings, local_s(2026, 12, 1, 12, 0), 72, seed)
        assert len(calls) > 500
        assert max_in_window(calls) <= 30
        assert min(b - a for a, b in zip(calls, calls[1:])) >= 120

    def test_a_restart_just_after_a_call_causes_no_burst(self):
        settings = make_settings()
        calls = run_day(settings, local_s(2026, 12, 2, 8, 0), local_s(2026, 12, 2, 10, 0))
        state = state_with_calls(calls[-30:])
        restart = calls[-1] + 3.0
        first = sched.next_poll(restart, state, settings, unscheduled=True)
        assert first.when >= calls[-1] + 120
        assert first.when >= calls[-30] + HOUR_S
        state = sched.record_call(state, settings, first.when, ok(), first.when + 1)
        assert max_in_window(state["calls"]) <= 30
