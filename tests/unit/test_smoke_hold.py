"""Tests for the smoke hold state machine. The detector runs for real on built
readings, so a test covers the pair as the logger uses them."""

import datetime
from pathlib import Path

import pytest

from src.control import smoke_detector as detector
from src.control import smoke_hold as hold

UTC = datetime.timezone.utc
MINUTE = datetime.timedelta(minutes=1)
T0 = datetime.datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
SETTINGS = hold.HoldSettings()
DETECTOR = detector.SmokeSettings()
BASELINE = 5.0
PLUME = 60.0


def minute(number):
    return T0 + number * MINUTE


def readings_with(values):
    """One reading per minute from T0; a None value leaves the minute out."""
    return [
        detector.Reading(ts=minute(i), pm25=value)
        for i, value in enumerate(values)
        if value is not None
    ]


def quiet(count=120):
    return [BASELINE] * count


def evaluate(state, values, now=None, relay_on=None, mode=hold.MODE_DRY_RUN, daytime=True):
    """One evaluation at `now` (default: 30 s after the newest minute of `values`)."""
    readings = readings_with(values)
    when = minute(len(values) - 1) + datetime.timedelta(seconds=30) if now is None else now
    decision = detector.evaluate(readings, when, DETECTOR)
    return hold.step(state, decision, readings, when, relay_on, SETTINGS, mode, daytime=daytime)


def started():
    """A hold that started on a plume minute at minute 120; its frozen base is 5."""
    result = evaluate(hold.HoldState(), quiet() + [PLUME])
    assert result.event == hold.EVENT_START
    return result.state


class TestStart:
    def test_a_quiet_minute_leaves_the_hold_idle(self):
        result = evaluate(hold.HoldState(), quiet() + [BASELINE])
        assert result.state == hold.HoldState()
        assert result.event == hold.EVENT_NONE
        assert result.would_off is False

    def test_a_trigger_starts_a_hold_that_would_stop_the_ac(self):
        result = evaluate(hold.HoldState(), quiet() + [PLUME])
        assert result.event == hold.EVENT_START
        assert result.would_off is True
        assert result.state.active is True
        assert result.state.start == minute(120) + datetime.timedelta(seconds=30)

    def test_the_baseline_is_frozen_at_the_start(self):
        state = started()
        assert state.frozen_base == BASELINE
        # Smoke goes on: the rolling baseline rises, the frozen one stays
        values = quiet() + [PLUME] * 30
        result = evaluate(state, values)
        assert result.state.frozen_base == BASELINE

    def test_a_thin_baseline_never_starts_a_hold(self):
        result = evaluate(hold.HoldState(), [BASELINE] * 50 + [PLUME])
        assert result.event == hold.EVENT_NONE

    def test_a_stale_reading_never_starts_a_hold(self):
        values = quiet() + [PLUME]
        result = evaluate(hold.HoldState(), values, now=minute(120) + 20 * MINUTE)
        assert result.event == hold.EVENT_NONE
        assert result.state.active is False

    def test_a_trigger_at_night_starts_no_hold(self):
        result = evaluate(hold.HoldState(), quiet() + [PLUME], daytime=False)
        assert result.event == hold.EVENT_NONE
        assert result.reason == hold.REASON_NIGHT
        assert result.would_off is False
        assert result.state == hold.HoldState()

    def test_a_hold_that_runs_into_the_night_goes_on_and_ends_as_by_day(self):
        state = started()
        smoke_goes_on = evaluate(state, quiet() + [PLUME] * 2, daytime=False)
        assert (smoke_goes_on.state.active, smoke_goes_on.reason) == (True, "retrigger")
        values = quiet() + [PLUME] + [BASELINE] * 14
        cleared = evaluate(state, values, now=state.start + 15 * MINUTE, daytime=False)
        assert cleared.event == hold.EVENT_END_CLEARED


class TestRelease:
    def test_the_hold_stays_before_15_minutes_even_when_the_air_is_clean(self):
        state = started()
        values = quiet() + [PLUME] + [BASELINE] * 13
        # 14 min after the start
        result = evaluate(state, values, now=state.start + 14 * MINUTE)
        assert result.event == hold.EVENT_NONE
        assert result.state.active is True
        assert result.reason == "holding"

    def test_the_hold_ends_after_15_minutes_with_10_readings_near_the_base(self):
        state = started()
        values = quiet() + [PLUME] + [BASELINE] * 14
        result = evaluate(state, values, now=state.start + 15 * MINUTE)
        assert result.event == hold.EVENT_END_CLEARED
        assert result.state == hold.HoldState()
        assert result.hold_minutes == 15.0

    def test_a_reading_exactly_5_over_the_base_counts_as_near(self):
        state = started()
        values = quiet() + [PLUME] + [BASELINE + 5.0] * 14
        result = evaluate(state, values, now=state.start + 15 * MINUTE)
        assert result.event == hold.EVENT_END_CLEARED

    def test_one_reading_over_base_plus_5_in_the_last_10_keeps_the_hold(self):
        state = started()
        tail = [BASELINE] * 14
        tail[6] = BASELINE + 5.1
        result = evaluate(state, quiet() + [PLUME] + tail, now=state.start + 15 * MINUTE)
        assert result.event == hold.EVENT_NONE
        assert result.state.active is True

    def test_a_missing_minute_in_the_last_10_keeps_the_hold(self):
        state = started()
        tail = [BASELINE] * 14
        tail[7] = None
        result = evaluate(state, quiet() + [PLUME] + tail, now=state.start + 15 * MINUTE)
        assert result.event == hold.EVENT_NONE

    def test_a_high_reading_just_before_the_window_does_not_keep_the_hold(self):
        state = started()
        # Newest is minute 135; the window is minutes 126 to 135; minute 125 is outside
        values = quiet() + [PLUME] + [BASELINE] * 4 + [PLUME] + [BASELINE] * 10
        result = evaluate(state, values, now=state.start + 15 * MINUTE)
        assert result.event == hold.EVENT_END_CLEARED

    def test_the_oldest_minute_of_the_window_counts(self):
        state = started()
        # Newest is minute 135; minute 126 is the 10th reading back
        # Over the near limit, under the trigger limit
        values = quiet() + [PLUME] + [BASELINE] * 5 + [15.0] + [BASELINE] * 9
        result = evaluate(state, values, now=state.start + 15 * MINUTE)
        assert result.event == hold.EVENT_NONE

    def test_a_new_trigger_extends_the_hold(self):
        state = started()
        values = quiet() + [PLUME] + [BASELINE] * 13 + [PLUME]
        result = evaluate(state, values, now=state.start + 15 * MINUTE)
        assert result.event == hold.EVENT_NONE
        assert result.state.active is True
        assert result.reason == "retrigger"
        # The start does not move
        assert result.state.start == state.start

    def test_a_hold_can_start_again_after_it_ended(self):
        state = started()
        values = quiet() + [PLUME] + [BASELINE] * 14
        ended = evaluate(state, values, now=state.start + 15 * MINUTE)
        again = evaluate(ended.state, quiet(240) + [PLUME])
        assert again.event == hold.EVENT_START


class TestStaleData:
    def stale_step(self, state, notified=False):
        state = hold.HoldState(True, state.start, state.frozen_base, False, notified)
        values = quiet() + [PLUME]
        return evaluate(state, values, now=minute(120) + 30 * MINUTE)

    def test_stale_data_keeps_the_hold_and_asks_for_a_mail(self):
        result = self.stale_step(started())
        assert result.state.active is True
        assert result.event == hold.EVENT_NONE
        assert result.stale_notice is True
        assert result.reason == "stale_in_hold"

    def test_the_stale_mail_is_asked_for_once_per_episode(self):
        first = self.stale_step(started())
        second = self.stale_step(first.state, notified=first.state.stale_notified)
        assert second.stale_notice is False
        assert second.state.stale_notified is True

    def test_a_fresh_reading_ends_the_episode_so_the_next_one_mails_again(self):
        state = hold.HoldState(True, minute(120), BASELINE, False, True)
        fresh = evaluate(state, quiet() + [PLUME, PLUME])
        assert fresh.state.stale_notified is False
        again = self.stale_step(fresh.state)
        assert again.stale_notice is True

    def test_no_readings_at_all_counts_as_stale(self):
        state = started()
        decision = detector.evaluate([], minute(150), DETECTOR)
        result = hold.step(
            state, decision, [], minute(150), None, SETTINGS, hold.MODE_DRY_RUN, daytime=True
        )
        assert result.state.active is True
        assert result.stale_notice is True

    def test_stale_data_never_ends_the_hold_however_old_it_is(self):
        state = started()
        values = quiet() + [PLUME] + [BASELINE] * 20
        result = evaluate(state, values, now=minute(141) + 5 * 60 * MINUTE)
        assert result.state.active is True
        assert result.event == hold.EVENT_NONE


class TestManualOn:
    def test_a_relay_on_after_a_stop_ends_the_hold_as_manual(self):
        state = hold.HoldState(True, minute(120), BASELINE, switched_off=True)
        result = evaluate(state, quiet() + [PLUME], relay_on=True)
        assert result.event == hold.EVENT_END_MANUAL
        assert result.state == hold.HoldState()
        assert result.would_off is False

    def test_a_relay_still_off_keeps_the_hold(self):
        state = hold.HoldState(True, minute(120), BASELINE, switched_off=True)
        result = evaluate(state, quiet() + [PLUME], relay_on=False)
        assert result.state.active is True

    def test_an_unknown_relay_state_keeps_the_hold(self):
        state = hold.HoldState(True, minute(120), BASELINE, switched_off=True)
        result = evaluate(state, quiet() + [PLUME], relay_on=None)
        assert result.state.active is True

    def test_the_relay_is_on_in_a_dry_run_hold_and_that_is_not_a_manual_on(self):
        # Nothing was stopped, so the relay is on as it always was
        state = started()
        assert state.switched_off is False
        result = evaluate(state, quiet() + [PLUME], relay_on=True)
        assert result.state.active is True
        assert result.event == hold.EVENT_NONE

    def test_a_later_plume_starts_a_new_hold_after_a_manual_end(self):
        state = hold.HoldState(True, minute(120), BASELINE, switched_off=True)
        ended = evaluate(state, quiet() + [PLUME], relay_on=True)
        again = evaluate(ended.state, quiet(240) + [PLUME], relay_on=True)
        assert again.event == hold.EVENT_START


class TestModes:
    @pytest.mark.parametrize("mode", ["act_off_only", "act", "off", ""])
    def test_only_dry_run_exists(self, mode):
        with pytest.raises(ValueError, match="not implemented"):
            evaluate(hold.HoldState(), quiet() + [PLUME], mode=mode)

    def test_a_naive_now_is_refused(self):
        readings = readings_with(quiet() + [PLUME])
        decision = detector.evaluate(readings, minute(120), DETECTOR)
        with pytest.raises(ValueError, match="timezone"):
            hold.step(
                hold.HoldState(),
                decision,
                readings,
                datetime.datetime(2026, 12, 8, 12, 0),
                None,
                SETTINGS,
                hold.MODE_DRY_RUN,
                daytime=True,
            )

    def test_the_module_imports_nothing_that_can_switch_the_ac(self):
        source = Path(hold.__file__).read_text(encoding="utf-8")
        imports = [line for line in source.splitlines() if line.startswith(("import", "from"))]
        assert imports == [
            "import datetime",
            "from dataclasses import dataclass",
            "from typing import Optional",
            "from src.control import smoke_detector as detector",
        ]


class TestSettings:
    @pytest.mark.parametrize(
        "kwargs",
        [{"min_hold_minutes": 0}, {"release_minutes": 0}, {"near_base_ug": -1.0}],
    )
    def test_a_bad_value_is_refused(self, kwargs):
        with pytest.raises(ValueError):
            hold.HoldSettings(**kwargs)

    def test_an_active_hold_needs_its_start_and_base(self):
        with pytest.raises(ValueError, match="start and frozen_base"):
            hold.HoldState(active=True)


class TestSavedState:
    def test_a_state_survives_the_round_trip(self):
        state = started()
        again = hold.state_from_json(hold.state_to_json(state))
        assert again == state

    def test_an_idle_state_survives_the_round_trip(self):
        assert hold.state_from_json(hold.state_to_json(hold.HoldState())) == hold.HoldState()

    def test_a_missing_key_is_an_error(self):
        data = hold.state_to_json(started())
        del data["frozen_base"]
        with pytest.raises(ValueError, match="frozen_base"):
            hold.state_from_json(data)

    def test_a_wrong_type_is_an_error(self):
        data = hold.state_to_json(started())
        data["active"] = "yes"
        with pytest.raises(ValueError, match="active"):
            hold.state_from_json(data)

    def test_an_active_state_without_a_start_is_an_error(self):
        data = hold.state_to_json(started())
        data["start"] = None
        with pytest.raises(ValueError, match="start"):
            hold.state_from_json(data)

    def test_a_start_without_a_time_zone_is_an_error(self):
        data = hold.state_to_json(started())
        data["start"] = "2026-12-08T12:00:00"
        with pytest.raises(ValueError, match="timezone"):
            hold.state_from_json(data)

    def test_a_non_object_is_an_error(self):
        with pytest.raises(ValueError, match="object"):
            hold.state_from_json([])
