"""The AirVisual phase report: delay, recommended poll second, window type."""

import datetime
import random
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.data_collection.airvisual_schedule import CADENCE_DAY, CADENCE_NIGHT
from src.tools import airvisual_phase_report as tool
from src.tools.airvisual_phase_report import (
    Poll,
    ReportError,
    age_peaks,
    availability_cdf,
    availability_tests,
    bin_tests,
    circular_spread,
    delay_quantile,
    format_report,
    isotonic,
    poll_from_values,
    rate_resets,
    recommend_poll_second,
    window_verdict,
)

UTC = datetime.timezone.utc
STAMP_S = 49
SWEEP_S = 125
# 2026-12-01 08:00:00 UTC, in the day window
START_S = 1_796_112_000.0


def simulate_ages(delay_of, count: int, interval_s: float = SWEEP_S, stamp_s: int = STAMP_S):
    """Ages the logger would see: reading k is stamped at minute k + stamp_s and is
    out `delay_of(rng)` seconds later. The newest out reading gives the age."""
    rng = random.Random(7)
    delays: dict = {}
    ages = []
    for index in range(count):
        now = START_S + index * interval_s
        stamp = int((now - stamp_s) // 60) * 60 + stamp_s
        while True:
            if stamp not in delays:
                delays[stamp] = delay_of(rng, stamp)
            if stamp + delays[stamp] <= now:
                break
            stamp -= 60
        ages.append(now - stamp)
    return ages


def poll(age, time_s=START_S, **changes):
    values = {
        "time_s": time_s,
        "http_status": 200,
        "cadence": CADENCE_DAY,
        "fetch_ms": 900.0,
        "slot_error_s": 0.01,
        "age_s": age,
        "clock_skew_s": -0.5,
        "got_new_minute": True,
        "rate_remaining": 20,
    }
    values.update(changes)
    return Poll(**values)


class TestAvailabilityTests:
    def test_a_young_newest_reading_gives_one_success(self):
        tests, negative, old, stalled = availability_tests([30.0])

        assert tests == [(30.0, True)]
        assert (negative, old, stalled) == (0, 0, 0)

    def test_an_age_over_a_minute_adds_a_failure_a_minute_earlier(self):
        tests = availability_tests([75.0])[0]

        assert tests == [(15.0, False), (75.0, True)]

    def test_every_earlier_stamp_of_an_old_age_is_a_failure(self):
        tests = availability_tests([130.0])[0]

        assert tests == [(70.0, False), (10.0, False), (130.0, True)]

    def test_negative_and_stalled_ages_are_left_out_and_counted(self):
        tests, negative, old, stalled = availability_tests([-1.0, 120.0, 700.0, 10.0])

        assert (10.0, True) in tests
        assert all(x < 600 for x, _ in tests)
        assert (negative, old, stalled) == (1, 2, 1)


class TestFit:
    def test_isotonic_pools_a_dip(self):
        assert isotonic([0.0, 0.8, 0.4, 1.0], [1, 1, 1, 1]) == pytest.approx([0.0, 0.6, 0.6, 1.0])

    def test_isotonic_weighs_by_tests(self):
        assert isotonic([0.9, 0.3], [1, 3]) == pytest.approx([0.45, 0.45])

    def test_the_cdf_never_falls_when_a_bin_dips(self):
        counts = {0: (10, 0), 1: (10, 8), 2: (10, 5), 3: (10, 10)}

        cdf = availability_cdf(counts)

        assert [cdf[i] for i in range(4)] == pytest.approx([0.0, 0.65, 0.65, 1.0])

    def test_delay_quantile_interpolates_between_bin_centers_and_rounds_up(self):
        cdf = {0: 0.0, 1: 0.4, 2: 0.96, 3: 1.0}

        assert delay_quantile(cdf, 0.5) == 9
        assert delay_quantile(cdf, 0.95) == 13
        assert delay_quantile(cdf, 0.99) == 17

    def test_delay_quantile_starts_from_zero_at_the_stamp(self):
        assert delay_quantile({0: 1.0}, 0.5) == 2

    def test_delay_quantile_is_none_when_no_bin_reaches_it(self):
        assert delay_quantile({0: 0.1, 1: 0.5}, 0.95) is None


class TestRecommendation:
    @pytest.mark.parametrize(
        "stamp, d99, expected", [(49, 30, 25), (49, 36, 30), (4, 30, 40), (49, 5, 0)]
    )
    def test_poll_second_is_stamp_plus_d99_plus_margin_rounded_up(self, stamp, d99, expected):
        assert recommend_poll_second(stamp, d99) == expected

    def test_a_known_delay_is_recovered_from_a_sweep(self):
        ages = simulate_ages(lambda rng, stamp: rng.uniform(20.0, 40.0), 3000)
        tests = availability_tests(ages)[0]
        cdf = availability_cdf(bin_tests(tests))

        d50 = delay_quantile(cdf, 0.5)
        d95 = delay_quantile(cdf, 0.95)
        d99 = delay_quantile(cdf, 0.99)

        assert abs(d50 - 30) <= 5
        assert abs(d95 - 39) <= 5
        assert abs(d99 - 40) <= 5
        # True D99 is 39.8 s, so the exact answer is 35; one 5 s step later is the bin resolution
        assert recommend_poll_second(STAMP_S, d99) in (35, 40)

    def test_a_slow_tail_moves_the_recommendation_later(self):
        def slow_tail(rng, stamp):
            return rng.uniform(20.0, 40.0) if rng.random() < 0.9 else rng.uniform(40.0, 55.0)

        ages = simulate_ages(slow_tail, 4000)
        tests = availability_tests(ages)[0]
        d99 = delay_quantile(availability_cdf(bin_tests(tests)), 0.99)

        assert abs(d99 - 55) <= 5

    def test_rare_very_late_readings_still_push_d99_out(self):
        def very_late(rng, stamp):
            return rng.uniform(130.0, 170.0) if rng.random() < 0.03 else rng.uniform(20.0, 40.0)

        ages = simulate_ages(very_late, 6000)
        d99 = delay_quantile(availability_cdf(bin_tests(availability_tests(ages)[0])), 0.99)

        assert d99 > 60


class TestShape:
    def test_one_block_of_ages_is_one_peak(self):
        ages = [float(a) for a in range(20, 80) for _ in range(10)]

        assert age_peaks(ages) == 1

    def test_two_separate_blocks_are_two_peaks(self):
        ages = [float(a) for a in range(20, 40) for _ in range(10)]
        ages += [float(a) for a in range(90, 110) for _ in range(10)]

        assert age_peaks(ages) == 2

    def test_no_ages_have_no_peak(self):
        assert age_peaks([]) == 0

    def test_a_sweep_of_steady_uploads_is_one_peak(self):
        ages = simulate_ages(lambda rng, stamp: rng.uniform(20.0, 40.0), 3000)

        assert age_peaks(ages) == 1

    def test_batched_uploads_are_flagged_in_the_report(self):
        # A batch every 5 minutes: a reading is out at the next batch time after its stamp
        def batched(rng, stamp):
            return (-(stamp + 25)) % 300 + 25

        ages = simulate_ages(batched, 3000)
        polls = [poll(age, START_S + 125 * i) for i, age in enumerate(ages)]

        report = "\n".join(format_report(polls, STAMP_S, include_night=False))

        assert "batched uploads" in report

    def test_steady_uploads_raise_no_batch_warning(self):
        ages = simulate_ages(lambda rng, stamp: rng.uniform(20.0, 40.0), 3000)
        polls = [poll(age, START_S + 125 * i) for i, age in enumerate(ages)]

        report = "\n".join(format_report(polls, STAMP_S, include_night=False))

        assert "batched" not in report
        assert ("recommended poll_second: 35" in report) or (
            "recommended poll_second: 40" in report
        )


class TestRateWindow:
    def test_a_jump_in_remaining_gives_its_minute_of_the_hour(self):
        # 10:56:00 and 11:01:00 UTC
        base = 1_796_122_560.0
        polls = [
            poll(10.0, base, rate_remaining=1),
            poll(10.0, base + 300, rate_remaining=29),
        ]

        assert rate_resets(polls) == [1]

    def test_a_jump_over_a_night_gap_is_no_reset(self):
        polls = [
            poll(10.0, START_S, rate_remaining=1),
            poll(10.0, START_S + 3000, rate_remaining=29),
        ]

        assert rate_resets(polls) == []

    def test_a_small_rise_is_no_reset(self):
        polls = [poll(10.0, START_S, rate_remaining=5), poll(10.0, START_S + 125, rate_remaining=9)]

        assert rate_resets(polls) == []

    def test_polls_without_remaining_are_skipped(self):
        polls = [
            poll(10.0, START_S, rate_remaining=1),
            poll(10.0, START_S + 100, rate_remaining=None),
            poll(10.0, START_S + 200, rate_remaining=29),
        ]

        assert len(rate_resets(polls)) == 1

    def test_resets_at_one_minute_are_a_fixed_window(self):
        assert "fixed hourly window" in window_verdict([1, 0, 2, 1])

    def test_two_resets_are_too_few_for_a_verdict(self):
        assert "unclear" in window_verdict([1, 1])

    def test_resets_at_scattered_minutes_are_unclear(self):
        assert "unclear" in window_verdict([1, 20, 40])

    def test_no_reset_means_sliding_or_too_little_data(self):
        assert "sliding" in window_verdict([])

    def test_the_spread_wraps_around_the_hour(self):
        assert circular_spread([58, 59, 0, 1]) <= 3


class TestFormatReport:
    def test_night_polls_are_left_out_by_default(self):
        polls = [poll(30.0), poll(30.0, cadence=CADENCE_NIGHT, age_s=95.0)]

        report = "\n".join(format_report(polls, STAMP_S, include_night=False))
        with_night = "\n".join(format_report(polls, STAMP_S, include_night=True))

        assert "used: 1 (night polls left out)" in report
        assert "used: 2" in with_night

    def test_error_polls_are_counted_and_not_used(self):
        polls = [
            poll(30.0),
            poll(None, http_status=429, got_new_minute=None, clock_skew_s=None),
            poll(None, http_status=500),
        ]

        report = "\n".join(format_report(polls, STAMP_S, include_night=False))

        assert "HTTP 429 replies: 1, other errors: 1" in report
        assert "used: 1" in report

    def test_no_usable_poll_raises(self):
        with pytest.raises(ReportError, match="no poll with a reading"):
            format_report([poll(None, http_status=500)], STAMP_S, include_night=False)

    def test_a_thin_sweep_is_warned_about(self):
        report = "\n".join(format_report([poll(30.0)], STAMP_S, include_night=False))

        assert "warning: bins under" in report
        assert "warning: only 1 polls" in report

    def test_old_ages_are_warned_about(self):
        polls = [poll(30.0)] + [poll(200.0) for _ in range(3)]

        report = "\n".join(format_report(polls, STAMP_S, include_night=False))

        assert "75 % of the polls found a newest reading" in report

    def test_the_table_has_one_row_per_poll_second(self):
        report = format_report([poll(75.0)], STAMP_S, include_night=False)

        rows = [line for line in report if line.startswith(" ") and " s    " in line]

        assert len(rows) == 1
        assert "15- 20 s" in rows[0]

    def test_a_d99_of_a_minute_or_more_is_warned_about(self):
        report = "\n".join(format_report([poll(70.0)], STAMP_S, include_night=False))

        assert "warning: D99 is a minute or more" in report

    def test_the_recommendation_follows_the_data(self):
        polls = [poll(70.0) for _ in range(5)]

        report = "\n".join(format_report(polls, STAMP_S, include_night=False))

        assert "D99: 72 s" in report
        assert "recommended poll_second: 10" in report


class TestPollFromValues:
    def test_a_row_with_every_field(self):
        values = {
            "http_status": 200.0,
            "cadence": 0.0,
            "fetch_ms": 1000.0,
            "slot_error_s": 0.2,
            "newest_age_s": 40.0,
            "clock_skew_s": -1.0,
            "got_new_minute": 1.0,
            "rate_remaining": 28.0,
        }

        result = poll_from_values(START_S, values)

        assert result.http_status == 200
        assert result.age_s == 40.0
        assert result.got_new_minute is True
        assert result.rate_remaining == 28

    def test_an_error_row_has_no_age(self):
        values = {"http_status": 500, "cadence": 0, "fetch_ms": 100.0, "slot_error_s": 0.0}

        result = poll_from_values(START_S, values)

        assert result.age_s is None
        assert result.got_new_minute is None

    def test_a_missing_required_field_raises(self):
        with pytest.raises(ReportError, match="lacks the field 'fetch_ms'"):
            poll_from_values(START_S, {"http_status": 200, "cadence": 0, "slot_error_s": 0.0})


def _record(when: datetime.datetime, values: dict, value=None):
    return SimpleNamespace(get_time=lambda: when, values=values, get_value=lambda: value)


def _influx(records: list):
    influx = MagicMock()
    influx.query_with_retry.return_value = [SimpleNamespace(records=records)]
    return influx


class TestQueries:
    def test_polls_are_read_from_the_bucket_for_the_phase_mode_and_sorted(self):
        start = datetime.datetime(2026, 12, 8, tzinfo=UTC)
        later = start + datetime.timedelta(minutes=5)
        row = {"http_status": 200, "cadence": 0, "fetch_ms": 900.0, "slot_error_s": 0.0}
        influx = _influx([_record(later, row), _record(start, row)])

        polls = tool.fetch_polls(influx, "air_quality_staging", start, later, "sweep")

        query = influx.query_with_retry.call_args[0][0]
        assert 'from(bucket: "air_quality_staging")' in query
        assert 'r._measurement == "airvisual_poll"' in query
        assert 'r.phase_mode == "sweep"' in query
        assert "range(start: 2026-12-08T00:00:00Z, stop: 2026-12-08T00:05:00Z)" in query
        assert [p.time_s for p in polls] == [start.timestamp(), later.timestamp()]

    def test_the_stamp_second_is_the_most_common_one(self):
        when = datetime.datetime(2026, 12, 8, tzinfo=UTC)
        influx = _influx([_record(when, {}, 4.0), _record(when, {}, 4.0), _record(when, {}, 49.0)])

        stamp = tool.fetch_stamp_second(influx, "air_quality", when, when)

        assert stamp == 4
        assert 'r._field == "stamp_s"' in influx.query_with_retry.call_args[0][0]

    def test_no_readings_raise(self):
        when = datetime.datetime(2026, 12, 8, tzinfo=UTC)

        with pytest.raises(ReportError, match="no airvisual_outdoor readings"):
            tool.fetch_stamp_second(_influx([]), "air_quality", when, when)


class TestArguments:
    def test_the_timestamp_phase_mode_can_be_read(self):
        assert tool.parse_arguments(["--phase-mode", "timestamp"]).phase_mode == "timestamp"

    def test_the_range_defaults_to_the_last_days(self):
        now = datetime.datetime(2026, 12, 8, 12, tzinfo=UTC)
        args = tool.parse_arguments(["--days", "2"])

        start, stop = tool.time_range(args, now)

        assert stop == now
        assert start == now - datetime.timedelta(days=2)

    def test_a_time_without_an_offset_is_refused(self):
        args = tool.parse_arguments(["--from", "2026-12-08T00:00:00"])

        with pytest.raises(ReportError, match="no UTC offset"):
            tool.time_range(args, datetime.datetime(2026, 12, 9, tzinfo=UTC))

    def test_a_start_after_the_end_is_refused(self):
        args = tool.parse_arguments(
            ["--from", "2026-12-08T10:00:00Z", "--to", "2026-12-08T09:00:00Z"]
        )

        with pytest.raises(ReportError, match="before the end"):
            tool.time_range(args, datetime.datetime(2026, 12, 9, tzinfo=UTC))

    def test_a_bucket_with_a_trailing_newline_is_refused(self):
        with pytest.raises(SystemExit):
            tool.parse_arguments(["--bucket", "air_quality\n"])

    def test_an_infinite_number_of_days_is_refused(self):
        with pytest.raises(SystemExit):
            tool.parse_arguments(["--days", "inf"])

    def test_a_bucket_with_a_quote_is_refused(self):
        with pytest.raises(SystemExit):
            tool.parse_arguments(["--bucket", 'x"); drop'])
