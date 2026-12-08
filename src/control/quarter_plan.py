"""Pick the pump's ON quarters: the cheapest N, with a cap per hour and a
longest gap without heating (design 12).

Pure functions. An exact dynamic program over the quarters: the state is
(quarters chosen, OFF quarters since the last ON, ON quarters in the
current hour). Quarters over an hour's cap are allowed but cost
OVER_CAP_PENALTY each, so the plan uses them only when the day needs them.
"""

from dataclasses import dataclass
from typing import Optional

import numpy as np

QUARTERS_PER_HOUR = 4
OVER_CAP_PENALTY = 1000.0


@dataclass(frozen=True)
class QuarterPlan:
    on: tuple
    cost: float
    over_cap: int
    gap_kept: bool
    gap_penalty: float = 0.0
    shift_kept: bool = True
    block_kept: bool = False


def _check(costs: list, hours: list, caps: dict, n: int) -> None:
    if len(costs) != len(hours):
        raise ValueError("costs and hours differ in length")
    if not 0 <= n <= len(costs):
        raise ValueError(f"Cannot pick {n} of {len(costs)} quarters")
    missing = sorted({h for h in hours if h not in caps})
    if missing:
        raise ValueError(f"No cap for hours {missing}")


@dataclass(frozen=True)
class Rules:
    """What a plan must keep. gap: the soft OFF limit in quarters (None: no
    gap rules); hard: the OFF limit no plan may pass (None: the soft one);
    penalty: EUR per OFF quarter past the soft limit; min_block: the least
    length of an ON run that starts after at least gap OFF quarters;
    shift: (index of the first quarter of the later day, the most ON
    quarters before it) or None."""

    gap: Optional[int] = None
    hard: Optional[int] = None
    penalty: float = 0.0
    min_block: int = 1
    shift: Optional[tuple] = None


def _solve(
    costs: list, hours: list, caps: dict, n: int, rules: Rules, lead: tuple, tail_free: bool
):
    """The best plan as a list of bools, or None when no plan keeps the rules.

    The state is (quarters chosen, gap state, ON quarters in the hour). Gap
    state 0: the last quarter is ON. 1 to hard: that many OFF quarters since
    the last ON. hard + 1 ("over"): a tail past the hard limit, no ON may
    follow it. Over + k (k = 1 to min_block - 1): the last quarter is ON and
    starts a block that needs k more ON quarters. A block cut by the end of
    the window counts as short: it is not a plan. lead: (OFF quarters, ON
    quarters in the hour, (ON run, OFF before it)) before the window."""
    if rules.hard is None:
        raise ValueError("The hard OFF limit is required")
    hard = rules.hard
    soft = hard if rules.gap is None else rules.gap
    block = rules.min_block if rules.gap is not None else 1
    over = hard + 1
    shape = (n + 1, over + block, QUARTERS_PER_HOUR + 1)
    dp = np.full(shape, np.inf)
    lead_off, lead_on, (run, run_gap) = lead
    start = min(lead_off, hard)
    # A short run on at the window start after a long gap must reach the minimum
    if 0 < run < block and run_gap >= soft:
        start = over + block - run
    dp[0, start, lead_on] = 0.0
    off_cost = _off_cost(rules, soft, over)
    targets = _on_targets(soft, hard, block, over)
    shift_at, shift_max = (None, None) if rules.shift is None else rules.shift
    steps = []
    for i in range(len(costs)):
        if i == shift_at:
            dp[shift_max + 1 :] = np.inf
        reset_from = None
        if i > 0 and hours[i] != hours[i - 1]:
            dp, reset_from = _new_hour(dp)
        # Past the hour's cap each ON quarter costs the penalty
        price = np.array(
            [costs[i] + (OVER_CAP_PENALTY if c >= caps[hours[i]] else 0.0) for c in range(4)]
        )
        dp, on_from, stay = _step(dp, price, off_cost, targets, hard)
        steps.append((reset_from, on_from, stay))
    allowed = list(range(over + (1 if tail_free else 0)))
    final = dp[n][allowed, :]
    if not np.isfinite(final).any():
        return None
    g, c = np.unravel_index(np.argmin(final), final.shape)
    return _back(steps, n, allowed[int(g)], int(c), over)


def _new_hour(dp: np.ndarray) -> tuple:
    """(the table with the hour's ON count reset, the count each state had)."""
    collapsed = np.full(dp.shape, np.inf)
    collapsed[:, :, 0] = dp.min(axis=2)
    return collapsed, dp.argmin(axis=2)


def _off_cost(rules: Rules, soft: int, over: int) -> np.ndarray:
    """The comfort cost of the OFF quarter that makes the gap g long."""
    quarter = rules.penalty / QUARTERS_PER_HOUR if rules.gap is not None else 0.0
    return np.array([quarter if g > soft else 0.0 for g in range(over + 1)])


def _step(dp: np.ndarray, price: np.ndarray, off_cost: np.ndarray, targets: dict, hard: int):
    """One quarter: (the new table, {ON state: where it came from}, whether
    the tail state stays)."""
    over = hard + 1
    new = np.full(dp.shape, np.inf)
    # OFF: the gap grows by one; at the limit it enters the tail state
    new[:, 1:over, :] = dp[:, : over - 1, :] + off_cost[1:over][None, :, None]
    stay = dp[:, over, :] < dp[:, hard, :]
    new[:, over, :] = np.where(stay, dp[:, over, :], dp[:, hard, :]) + off_cost[over]
    # ON: the gap closes
    on_from = {}
    for target, sources in targets.items():
        choices = dp[:, sources, :]
        on_from[target] = sources[choices.argmin(axis=1)]
        new[1:, target, 1:] = choices.min(axis=1)[:-1, :-1] + price
    return new, on_from, stay


def _on_targets(soft: int, hard: int, block: int, over: int) -> dict:
    """{state after an ON quarter: the states it can come from}."""
    if block == 1:
        return {0: np.arange(0, hard + 1)}
    targets = {0: np.array([*range(0, soft), over + 1])}
    targets[over + block - 1] = np.arange(soft, hard + 1)
    for k in range(1, block - 1):
        targets[over + k] = np.array([over + k + 1])
    return targets


def _back(steps: list, n: int, g: int, c: int, over: int) -> list:
    on = [False] * len(steps)
    for i in range(len(steps) - 1, -1, -1):
        reset_from, on_from, stay = steps[i]
        if g == 0 or g > over:
            on[i] = True
            g = int(on_from[g][n - 1, c - 1])
            n, c = n - 1, c - 1
        elif g == over:
            g = over if stay[n, c] else over - 1
        else:
            g -= 1
        if reset_from is not None:
            c = int(reset_from[n, g])
    return on


def plan(
    costs: list,
    hours: list,
    caps: dict,
    n: int,
    max_off: Optional[int] = None,
    lead_off: int = 0,
    end_counts: bool = True,
    lead_on: int = 0,
    max_off_hard: Optional[int] = None,
    gap_penalty: float = 0.0,
    min_block: int = 1,
    shift: Optional[tuple] = None,
    lead_run: tuple = (0, 0),
) -> QuarterPlan:
    """The cheapest n ON quarters. costs: EUR of one ON quarter each; hours:
    the hour key of each quarter; caps: {hour key: ON quarters that fit}.
    max_off: the soft limit of OFF quarters in a row (None: no limit);
    lead_off: OFF quarters before the first one; end_counts: the tail is a
    gap too; lead_on: ON quarters the first quarter's hour already has
    before it. max_off_hard: the OFF limit no plan may pass (None: max_off);
    gap_penalty: EUR per OFF quarter past max_off; min_block: the least
    length of an ON run after at least max_off OFF quarters; shift: (index
    of the first quarter of the later day, most ON quarters before it);
    lead_run: (ON quarters of a run on just before the first quarter, OFF
    quarters before that run). Without a plan that keeps the rules, they
    drop in turn: the shift limit, the block, the hard limit, then all."""
    _check(costs, hours, caps, n)
    if not 0 <= lead_on < QUARTERS_PER_HOUR:
        raise ValueError(f"lead_on must be 0 to 3, not {lead_on}")
    hard = max_off if max_off_hard is None else max_off_hard
    _check_gap_rules(max_off, hard, min_block, gap_penalty, shift)
    if min(lead_run) < 0 or (lead_run[0] > 0 and lead_off != 0):
        raise ValueError(f"A lead run {lead_run} needs lead_off 0, not {lead_off}")
    if shift is not None and not 0 < shift[0] < len(costs):
        shift = None
    loose = len(costs) + lead_off
    rungs = _ladder(max_off, hard, gap_penalty, min_block, shift, loose)
    lead = (lead_off, lead_on, lead_run)
    on, kept = _first_plan(costs, hours, caps, n, rungs, lead, not end_counts)
    over = _over(on, hours, caps, {hours[0]: lead_on} if hours else {})
    return QuarterPlan(
        on=tuple(on),
        cost=_cost(on, costs),
        over_cap=over,
        gap_kept=kept[0],
        gap_penalty=gap_penalty_of(on, lead_off, max_off, gap_penalty),
        shift_kept=kept[1] or shift is None,
        block_kept=kept[2] and min_block > 1,
    )


def _first_plan(costs, hours, caps, n, rungs: list, lead: tuple, tail_free: bool) -> tuple:
    """(the plan of the first rung that has one, that rung's kept flags). The
    shift limit is a preference: it gives way when it alone puts quarters
    over an hour's cap."""
    already = {hours[0]: lead[1]} if hours else {}
    for i, (rules, kept) in enumerate(rungs):
        on = _solve(costs, hours, caps, n, rules, lead, tail_free)
        if on is None:
            continue
        if rules.shift is not None and _over(on, hours, caps, already) > 0:
            looser, looser_kept = rungs[i + 1]
            other = _solve(costs, hours, caps, n, looser, lead, tail_free)
            if other is not None and _over(other, hours, caps, already) < _over(
                on, hours, caps, already
            ):
                return other, looser_kept
        return on, kept
    raise RuntimeError("No plan without a gap limit: a bug")


def _check_gap_rules(
    max_off: Optional[int], hard: Optional[int], min_block: int, penalty: float, shift
) -> None:
    if penalty < 0 or (shift is not None and shift[1] < 0):
        raise ValueError("gap_penalty and the shift limit must not be negative")
    if min_block < 1:
        raise ValueError("min_block must be 1 or more")
    if max_off is not None and (hard is None or hard < max_off or max_off < 1):
        raise ValueError("max_off_hard must not be under max_off, which must be 1 or more")


def _ladder(max_off, hard, penalty: float, min_block: int, shift, loose: int) -> list:
    """[(rules, (gap limit, shift limit, block) kept)]: each rung drops one
    more rule than the one before; the hard limit outlives the block."""
    limit = hard if max_off is not None else loose
    gap = max_off is not None
    rungs = [(Rules(max_off, limit, penalty, min_block, shift), (gap, True, gap))]
    if shift is not None:
        rungs.append((Rules(max_off, limit, penalty, min_block), (gap, False, gap)))
    if gap and min_block > 1:
        rungs.append((Rules(max_off, limit, penalty, 1), (True, False, False)))
    if gap:
        rungs.append((Rules(max_off, loose, 0.0, min_block), (False, False, True)))
    rungs.append((Rules(None, loose, 0.0, 1), (False, False, False)))
    return rungs


def gap_penalty_of(on: list, lead_off: int, soft: Optional[int], per_hour: float) -> float:
    """EUR of comfort penalty: each OFF quarter past the soft limit, the
    lead counted into the first gap, costs a quarter of per_hour."""
    if soft is None:
        return 0.0
    late, run = 0, lead_off
    for x in on:
        run = 0 if x else run + 1
        late += run > soft
    return late * per_hour / QUARTERS_PER_HOUR


def _cost(on: list, costs: list) -> float:
    return float(sum(c for c, x in zip(costs, on) if x))


def _over(on: list, hours: list, caps: dict, already: Optional[dict] = None) -> int:
    used: dict = dict(already) if already else {}
    for h, x in zip(hours, on):
        if x:
            used[h] = (used[h] if h in used else 0) + 1
    return sum(max(0, k - caps[h]) for h, k in used.items())


def longest_off(on: list, lead_off: int = 0) -> int:
    """The longest run of OFF quarters, the lead counted into the first."""
    best = run = lead_off
    for x in on:
        run = 0 if x else run + 1
        best = max(best, run)
    return best
