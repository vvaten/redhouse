"""The quarter selection of design 12: cheapest N, caps per hour, the gap."""

import itertools
import random
import time

import pytest

from src.control import quarter_plan as qp


def _hours(q: int) -> list:
    return [i // 4 for i in range(q)]


def _caps(q: int, k: int = 4) -> dict:
    return {h: k for h in set(_hours(q))}


def _runs(on: list, lead: int) -> tuple:
    """(OFF runs before each ON, the tail run after the last ON)."""
    runs, run = [], lead
    for x in on:
        if x:
            runs.append(run)
            run = 0
        else:
            run += 1
    return runs, run


def _brute(costs, hours, caps, n, max_off, lead, end_counts):
    best = None
    for picks in itertools.combinations(range(len(costs)), n):
        on = [i in picks for i in range(len(costs))]
        # A gap already past the limit forces ON at the first quarter
        runs, tail = _runs(on, lead if max_off is None else min(lead, max_off))
        if max_off is not None:
            if any(r > max_off for r in runs) or (end_counts and tail > max_off):
                continue
        over = qp._over(on, hours, caps)
        key = (over, sum(c for c, x in zip(costs, on) if x))
        if best is None or key < best:
            best = key
    return best


def test_no_limits_pick_the_cheapest():
    costs = [5, 1, 4, 2, 8, 3, 7, 6]
    result = qp.plan(costs, _hours(8), _caps(8), 3)
    assert [i for i, x in enumerate(result.on) if x] == [1, 3, 5]
    assert result.cost == 6 and result.over_cap == 0


def test_the_hour_cap_spreads_the_quarters():
    """Hour 0 is cheapest but takes only 2 quarters."""
    costs = [1, 1, 1, 1, 5, 6, 7, 8]
    caps = {0: 2, 1: 4}
    result = qp.plan(costs, _hours(8), caps, 3)
    assert sum(result.on[:4]) == 2 and result.on[4]
    assert result.over_cap == 0


def test_over_cap_quarters_are_used_only_when_the_day_needs_them():
    costs = [1] * 8
    result = qp.plan(costs, _hours(8), {0: 2, 1: 2}, 6)
    assert sum(result.on) == 6 and result.over_cap == 2


def test_the_gap_limit_moves_heating_into_a_long_dear_stretch():
    """Cheap at both ends of the day; 4 h at most without heating."""
    costs = [1.0] * 8 + [9.0] * 80 + [1.0] * 8
    hours = _hours(96)
    free = qp.plan(costs, hours, _caps(96), 8)
    comfy = qp.plan(costs, hours, _caps(96), 8, max_off=16)
    assert qp.longest_off(list(free.on)) > 16
    assert qp.longest_off(list(comfy.on)) <= 16 and comfy.gap_kept
    assert comfy.cost > free.cost


def test_yesterdays_tail_opens_the_first_gap():
    """Yesterday's last ON was 3 h ago: today must heat within 1 h."""
    costs = [9.0] * 8 + [1.0] * 40
    result = qp.plan(costs, _hours(48), _caps(48), 4, max_off=16, lead_off=12, end_counts=False)
    first = result.on.index(True)
    assert first <= 4


def test_the_tail_counts_as_a_gap_unless_told_not_to():
    costs = [1.0] * 8 + [9.0] * 40
    counted = qp.plan(costs, _hours(48), _caps(48), 4, max_off=16)
    free = qp.plan(costs, _hours(48), _caps(48), 4, max_off=16, end_counts=False)
    assert len(counted.on) - 1 - max(i for i, x in enumerate(counted.on) if x) <= 16
    assert free.cost <= counted.cost


def test_an_impossible_gap_is_dropped():
    result = qp.plan([1.0] * 96, _hours(96), _caps(96), 1, max_off=8)
    assert not result.gap_kept and sum(result.on) == 1


def test_no_gap_limit_is_not_kept():
    assert not qp.plan([1.0] * 8, _hours(8), _caps(8), 2).gap_kept


@pytest.mark.parametrize("seed", range(40))
def test_matches_a_brute_force_search(seed):
    rng = random.Random(seed)
    q = rng.choice([8, 10, 12])
    costs = [round(rng.uniform(0, 10), 2) for _ in range(q)]
    hours = _hours(q)
    caps = {h: rng.choice([1, 2, 3, 4]) for h in set(hours)}
    n = rng.randint(1, 5)
    max_off = rng.choice([None, 2, 3, 4])
    lead = rng.randint(0, 3)
    end_counts = rng.choice([True, False])
    result = qp.plan(costs, hours, caps, n, max_off, lead, end_counts)
    expected = _brute(costs, hours, caps, n, max_off, lead, end_counts)
    if expected is None:
        assert not result.gap_kept
        return
    assert result.gap_kept or max_off is None
    assert (result.over_cap, pytest.approx(result.cost)) == expected


def test_the_first_hours_earlier_on_quarters_count_against_its_cap():
    """Two ON quarters before the window in hour 0 with a cap of 3: one more there."""
    costs = [1.0, 1.0, 9.0, 9.0, 9.0, 9.0]
    hours = [0, 0, 1, 1, 1, 1]
    result = qp.plan(costs, hours, {0: 3, 1: 4}, 2, lead_on=2)
    assert result.on[:2].count(True) == 1 and result.over_cap == 0
    with pytest.raises(ValueError):
        qp.plan(costs, hours, {0: 3, 1: 4}, 2, lead_on=4)


def test_bad_input_is_refused():
    with pytest.raises(ValueError):
        qp.plan([1.0], [0, 1], {0: 4, 1: 4}, 1)
    with pytest.raises(ValueError):
        qp.plan([1.0], [0], {0: 4}, 2)
    with pytest.raises(ValueError):
        qp.plan([1.0], [0], {}, 1)


def test_a_full_day_is_fast_enough():
    rng = random.Random(1)
    costs = [rng.uniform(0, 0.3) for _ in range(100)]
    started = time.perf_counter()
    qp.plan(costs, _hours(100), _caps(100, 3), 64, max_off=48, lead_off=10)
    assert time.perf_counter() - started < 5.0


def _on_runs(on: list, lead: int) -> list:
    """[(start index, length, OFF quarters before it)] for each ON run."""
    out, off, i = [], lead, 0
    while i < len(on):
        if not on[i]:
            off += 1
            i += 1
            continue
        j = i
        while j < len(on) and on[j]:
            j += 1
        out.append((i, j - i, off))
        off, i = 0, j
    return out


def _brute_rules(costs, hours, caps, n, soft, hard, penalty, block, shift, lead, lead_run=(0, 0)):
    """The lowest (over-cap * 1000 + cost + penalty) of the plans that keep
    every rule, or None. A block cut by the window end is short. The lead
    run is put before the window as ON quarters with its own OFF lead."""
    best = None
    for picks in itertools.combinations(range(len(costs)), n):
        on = [i in picks for i in range(len(costs))]
        runs, tail = _runs(on, min(lead, hard))
        if any(r > hard for r in runs) or tail > hard:
            continue
        run, run_gap = lead_run
        blocks = _on_runs([True] * run + on, run_gap if run else lead)
        if any(length < block and off >= soft for _, length, off in blocks):
            continue
        if shift is not None and sum(on[: shift[0]]) > shift[1]:
            continue
        total = qp._over(on, hours, caps) * qp.OVER_CAP_PENALTY + sum(
            c for c, x in zip(costs, on) if x
        )
        total += qp.gap_penalty_of(on, lead, soft, penalty)
        best = total if best is None or total < best else best
    return best


@pytest.mark.parametrize("seed", range(150))
def test_all_rules_match_a_brute_force_search(seed):
    rng = random.Random(seed)
    q = rng.choice([8, 10, 12])
    costs = [round(rng.uniform(0, 10), 2) for _ in range(q)]
    hours = _hours(q)
    caps = {h: rng.choice([2, 3, 4]) for h in set(hours)}
    n = rng.randint(1, 5)
    soft = rng.choice([2, 3])
    hard = soft + rng.choice([0, 1, 3])
    penalty = rng.choice([0.0, 4.0, 40.0])
    block = rng.choice([1, 2, 3])
    shift = rng.choice([None, (4, rng.randint(0, 3)), (q - 2, rng.randint(0, 3))])
    lead = rng.randint(0, 4)
    lead_run = (rng.randint(1, 2), rng.randint(0, 4)) if lead == 0 else (0, 0)
    result = qp.plan(
        costs, hours, caps, n, soft, lead, True, 0, hard, penalty, block, shift, lead_run
    )
    expected = _brute_rules(
        costs, hours, caps, n, soft, hard, penalty, block, shift, lead, lead_run
    )
    free = _brute_rules(costs, hours, caps, n, soft, hard, penalty, block, None, lead, lead_run)
    # The shift limit gives way when it alone puts quarters over a cap
    if expected is not None and free is not None and free // 1000 < expected // 1000:
        assert result.gap_kept and not result.shift_kept
        total = result.over_cap * qp.OVER_CAP_PENALTY + result.cost + result.gap_penalty
        assert total == pytest.approx(free)
        return
    if expected is None:
        assert not (result.gap_kept and result.shift_kept and (result.block_kept or block == 1))
        return
    assert result.gap_kept and result.shift_kept
    total = result.over_cap * qp.OVER_CAP_PENALTY + result.cost + result.gap_penalty
    assert total == pytest.approx(expected)


def _plateau(before: int, plateau: int, after: int, cheap: float = 1.0, dear: float = 9.0) -> list:
    return [cheap] * before + [dear] * plateau + [cheap] * after


def test_switched_off_rules_give_the_old_plan():
    rng = random.Random(7)
    for _ in range(30):
        q = rng.choice([12, 16, 24])
        costs = [round(rng.uniform(0, 10), 2) for _ in range(q)]
        caps = {h: rng.choice([2, 3, 4]) for h in set(_hours(q))}
        n, soft, lead = rng.randint(1, 8), rng.choice([3, 4, 6]), rng.randint(0, 5)
        old = qp.plan(costs, _hours(q), caps, n, soft, lead)
        off = qp.plan(
            costs, _hours(q), caps, n, soft, lead, max_off_hard=soft, gap_penalty=50.0, min_block=1
        )
        assert off.on == old.on and off.cost == old.cost
        assert off.gap_kept == old.gap_kept
        assert not old.gap_kept or off.gap_penalty == 0.0
        loose = qp.plan(costs, _hours(q), caps, n, soft, lead, shift=(q, n))
        assert loose.on == old.on


def test_a_penalty_trades_a_gap_past_the_soft_limit_for_a_dearer_quarter():
    """Soft 4 quarters, hard 12. Cheap quarters only at both ends of 24."""
    costs = [1.0, 9.0, 9.0, 9.0, 9.0, 9.0, 9.0, 9.0, 9.0, 9.0, 9.0, 9.0, 9.0, 1.0] + [9.0] * 10
    hours, caps = _hours(24), _caps(24)
    free = qp.plan(costs, hours, caps, 3, 4, max_off_hard=12, gap_penalty=0.0)
    paid = qp.plan(costs, hours, caps, 3, 4, max_off_hard=12, gap_penalty=40.0)
    assert qp.longest_off(list(free.on)) > 4
    assert qp.longest_off(list(paid.on)) <= qp.longest_off(list(free.on))
    assert paid.cost > free.cost
    assert paid.gap_penalty == pytest.approx(qp.gap_penalty_of(list(paid.on), 0, 4, 40.0))
    assert qp.gap_penalty_of(list(free.on), 0, 4, 40.0) > paid.gap_penalty


def test_the_hard_limit_is_never_passed_whatever_the_penalty():
    costs = _plateau(4, 40, 4)
    result = qp.plan(costs, _hours(48), _caps(48), 4, 8, max_off_hard=12, gap_penalty=0.0)
    assert qp.longest_off(list(result.on)) <= 12 and result.gap_kept


def test_each_late_off_quarter_costs_a_quarter_of_the_hourly_penalty():
    on = [True] + [False] * 10 + [True] + [False] * 3
    assert qp.gap_penalty_of(on, 0, 4, 8.0) == pytest.approx(6 * 2.0)
    lead_on = [False, False, True]
    assert qp.gap_penalty_of(lead_on, 4, 4, 8.0) == pytest.approx(2 * 2.0)
    assert qp.gap_penalty_of(lead_on, 0, 4, 8.0) == 0.0
    assert qp.gap_penalty_of(on, 0, None, 8.0) == 0.0


def test_the_penalty_is_dropped_with_the_hard_limit_when_no_plan_keeps_it():
    result = qp.plan([1.0] * 96, _hours(96), _caps(96), 1, 8, max_off_hard=12, gap_penalty=5.0)
    assert not result.gap_kept and sum(result.on) == 1
    assert result.gap_penalty > 0.0


def test_a_block_after_a_long_gap_is_at_least_the_minimum():
    """Alone, the quarter at index 20 is cheapest after 20 OFF quarters."""
    costs = [5.0] * 40
    costs[20] = 1.0
    costs[21] = 1.0
    costs[30] = 0.5
    lone = qp.plan(costs, _hours(40), _caps(40), 2, 8, lead_off=0, min_block=1)
    paired = qp.plan(costs, _hours(40), _caps(40), 2, 8, lead_off=0, min_block=2)
    for result in (lone, paired):
        for _, length, off in _on_runs(list(result.on), 0):
            assert off < 8 or length >= (1 if result is lone else 2)
    assert paired.block_kept
    assert paired.cost >= lone.cost
    assert all(length >= 2 for _, length, off in _on_runs(list(paired.on), 0) if off >= 8)


def test_lone_quarters_are_fine_without_a_long_gap_before_them():
    costs = [1.0 + 0.01 * i if i % 2 == 0 else 9.0 for i in range(24)]
    result = qp.plan(costs, _hours(24), _caps(24), 6, 16, min_block=2)
    assert [i for i, x in enumerate(result.on) if x] == [0, 2, 4, 6, 8, 10]


def test_the_lead_off_quarters_count_toward_the_long_gap():
    costs = [0.5, 9.0, 9.0, 9.0, 1.0, 1.0] + [9.0] * 10
    free = qp.plan(costs, _hours(16), _caps(16), 2, 8, lead_off=8, max_off_hard=48)
    assert free.on[:2] == (True, False)
    lone = qp.plan(costs, _hours(16), _caps(16), 2, 8, lead_off=8, max_off_hard=48, min_block=2)
    assert lone.on[:2] != (True, False) and lone.block_kept
    first = lone.on.index(True)
    assert lone.on[first + 1]


def test_a_short_run_on_at_the_window_start_after_a_long_gap_is_finished():
    """One ON quarter just before the window, after 40 OFF: the next must be ON."""
    costs = [9.0] + [1.0] * 15
    hours, caps = _hours(16), _caps(16)
    lone = qp.plan(costs, hours, caps, 1, 32, min_block=1, lead_run=(1, 40))
    assert lone.on[0] is False
    finished = qp.plan(costs, hours, caps, 1, 32, min_block=2, lead_run=(1, 40))
    assert finished.on[0] is True and finished.block_kept
    long_enough = qp.plan(costs, hours, caps, 1, 32, min_block=2, lead_run=(2, 40))
    assert long_enough.on[0] is False
    after_short_gap = qp.plan(costs, hours, caps, 1, 32, min_block=2, lead_run=(1, 4))
    assert after_short_gap.on[0] is False


def test_a_lead_run_with_off_quarters_after_it_is_refused():
    with pytest.raises(ValueError):
        qp.plan([1.0] * 4, _hours(4), _caps(4), 1, 2, lead_off=1, lead_run=(1, 4))
    with pytest.raises(ValueError):
        qp.plan([1.0] * 4, _hours(4), _caps(4), 1, 2, lead_run=(1, -1))


def test_a_block_cut_by_the_window_end_is_short():
    """The last quarter is cheap but alone after 37 OFF: a dear one is used."""
    costs = [1.0, 1.0] + [9.0] * 37 + [1.0]
    result = qp.plan(costs, _hours(40), _caps(40), 3, 24, 30, max_off_hard=48, min_block=2)
    assert result.on[-1] is False and sum(result.on) == 3 and result.block_kept
    assert result.cost == pytest.approx(11.0)


def test_the_shift_limit_keeps_the_later_day_for_the_later_day():
    """Hours 0-5 are cheap, hours 6-11 dear; 6 quarters must go to the later day at most 3 before it."""
    costs = [1.0] * 24 + [3.0] * 24
    free = qp.plan(costs, _hours(48), _caps(48), 8)
    capped = qp.plan(costs, _hours(48), _caps(48), 8, shift=(24, 3))
    assert sum(free.on[:24]) == 8
    assert sum(capped.on[:24]) == 3 and capped.shift_kept
    assert capped.cost == pytest.approx(3 * 1.0 + 5 * 3.0)


def test_a_shift_limit_no_plan_keeps_is_dropped():
    costs = [1.0] * 8 + [3.0] * 8
    result = qp.plan(costs, _hours(16), _caps(16), 12, shift=(8, 1))
    assert not result.shift_kept and sum(result.on) == 12


def test_the_shift_limit_gives_way_to_the_hour_caps():
    """Four hours of 2 quarters each hold 8; 6 ON with none before index 8
    fit only over the caps."""
    hours, caps = [0] * 4 + [1] * 4 + [2] * 4 + [3] * 4, {h: 2 for h in range(4)}
    result = qp.plan([1.0] * 16, hours, caps, 6, shift=(8, 0))
    assert result.over_cap == 0 and not result.shift_kept
    within = qp.plan([1.0] * 16, hours, caps, 4, shift=(8, 0))
    assert within.over_cap == 0 and within.shift_kept and sum(within.on[:8]) == 0


def test_a_short_run_needs_as_many_quarters_as_the_block_lacks():
    """Block 3, one quarter already on after a long gap: two more follow."""
    costs = [9.0, 9.0, 9.0] + [1.0] * 13
    result = qp.plan(costs, _hours(16), _caps(16), 2, 32, min_block=3, lead_run=(1, 40))
    assert result.on[:3] == (True, True, False) and result.block_kept
    two_on = qp.plan(costs, _hours(16), _caps(16), 2, 32, min_block=3, lead_run=(2, 40))
    assert two_on.on[0] is True and two_on.on[1] is False


def test_the_hard_limit_outlives_the_block_rule():
    """Two quarters in 131: two blocks of 2 cannot keep 12 h OFF at most,
    two lone quarters can."""
    costs = [1.0 + 0.01 * i for i in range(131)]
    lone = qp.plan(costs, _hours(131), _caps(131), 2, 32, 10, max_off_hard=48, min_block=1)
    paired = qp.plan(costs, _hours(131), _caps(131), 2, 32, 10, max_off_hard=48, min_block=2)
    assert lone.gap_kept and qp.longest_off(list(lone.on), 10) <= 48
    assert paired.on == lone.on and paired.gap_kept and not paired.block_kept


def test_a_window_shorter_than_the_gap_limit_still_plans():
    result = qp.plan(
        [8.5, 6.7, 4.9, -0.1, 5.7],
        [0, 0, 1, 1, 1],
        {0: 4, 1: 4},
        0,
        6,
        0,
        False,
        0,
        10,
        1.0,
        5,
        None,
        (3, 6),
    )
    assert sum(result.on) == 0


def test_the_kept_flags_name_only_rules_in_use():
    """Without a block rule no block is kept; without a shift limit none is lost."""
    costs = [1.0] * 96
    plain = qp.plan(costs, _hours(96), _caps(96), 8, 8, max_off_hard=12, min_block=1)
    assert plain.gap_kept and not plain.block_kept
    dropped = qp.plan(costs, _hours(96), _caps(96), 1, 8, max_off_hard=12)
    assert not dropped.gap_kept and dropped.shift_kept


def test_a_shift_index_outside_the_window_is_ignored():
    costs = [1.0] * 8
    assert qp.plan(costs, _hours(8), _caps(8), 3, shift=(0, 0)).shift_kept
    assert qp.plan(costs, _hours(8), _caps(8), 3, shift=(8, 0)).shift_kept


def test_a_negative_penalty_or_shift_limit_is_refused():
    with pytest.raises(ValueError):
        qp.plan([1.0] * 8, _hours(8), _caps(8), 2, 4, gap_penalty=-1.0)
    with pytest.raises(ValueError):
        qp.plan([1.0] * 8, _hours(8), _caps(8), 2, shift=(4, -1))


def test_a_bad_hard_limit_is_refused():
    with pytest.raises(ValueError):
        qp.plan([1.0] * 8, _hours(8), _caps(8), 2, 4, max_off_hard=3)
    with pytest.raises(ValueError):
        qp.plan([1.0] * 8, _hours(8), _caps(8), 2, 4, min_block=0)


def test_a_window_of_200_quarters_with_all_rules_is_fast():
    rng = random.Random(3)
    costs = [rng.uniform(0, 0.3) for _ in range(200)]
    started = time.perf_counter()
    qp.plan(
        costs,
        _hours(200),
        _caps(200, 3),
        60,
        32,
        10,
        max_off_hard=64,
        gap_penalty=0.1,
        min_block=2,
        shift=(80, 30),
    )
    assert time.perf_counter() - started < 10.0
