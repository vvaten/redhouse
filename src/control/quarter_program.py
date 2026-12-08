"""The pump program in quarters (design 12).

The window to plan, its ON quarters, the runs they form, and the rest of
today's program re-planned together with tomorrow's. Schedule entries are
dicts with an epoch "timestamp", a "command" and "duration_minutes".
"""

import copy
import datetime
import math
from dataclasses import dataclass
from typing import Optional

import pandas as pd

from src.common.local_time import HELSINKI
from src.control import quarter_plan as qp
from src.control.program_shape import MOVED_KEY

QUARTER_S = 15 * 60
QUARTER_H = 0.25


@dataclass(frozen=True)
class PlanRules:
    """The rules beside max_off_h; the defaults keep none of them. max_off_hard_h:
    the OFF limit no plan may pass (None: max_off_h); gap_penalty_eur_per_h:
    comfort cost of an OFF hour past max_off_h; min_block_quarters: the
    least ON run after max_off_h without heating; max_shift_share: the most
    of the day's own quarters to place before it."""

    max_off_hard_h: Optional[float] = None
    gap_penalty_eur_per_h: float = 0.0
    min_block_quarters: int = 1
    max_shift_share: float = 1.0


@dataclass(frozen=True)
class Selection:
    runs: pd.DataFrame
    on_index: pd.DatetimeIndex
    cost_eur: float
    free_cost_eur: float
    gap_kept: bool
    quarters: int
    gap_penalty_eur: float = 0.0
    shift_kept: bool = True
    block_kept: bool = False


@dataclass(frozen=True)
class TodayPart:
    """The re-planned rest of today: entries from start, the day's program
    date, and the ON quarters the re-plan moved into the next day."""

    entries: list
    start: int
    program_date: str
    moved: int


@dataclass(frozen=True)
class Window:
    """Epoch [start, stop) to plan; carried: ON quarters of the day before
    that the window takes over; lead_on: ON quarters of the start's hour
    before it; evu_from: start of an EVU block running into the window;
    lead_run: (ON quarters of the run on at the start, OFF quarters before
    that run), see run_before."""

    start: int
    stop: int
    carried: int
    lead: int
    today: Optional[dict]
    lead_on: int = 0
    evu_from: Optional[int] = None
    lead_run: tuple = (0, 0)


def next_quarter(now: int) -> int:
    return now - now % QUARTER_S + QUARTER_S


def plan_window(day_start: int, day_stop: int, before: Optional[dict], load_id: str, now) -> Window:
    """The window for a day's program. With now (a live run) and the day
    before's program, the rest of that day is planned too."""
    program = before if before is not None and load_id in before["loads"] else None
    entries = [] if program is None else program["loads"][load_id]["schedule"]
    start, carried, today = day_start, 0, None
    if now is not None and program is not None:
        carried = moved_to_next_day(program)
    if now is not None and program is not None and next_quarter(now) < day_start:
        start, today = next_quarter(now), program
        carried = len(on_quarters(entries, start, day_start)) + moved_to_next_day(program)
    hour_start = start - start % 3600
    return Window(
        start=start,
        stop=day_stop,
        carried=carried,
        lead=lead_off(last_on_end(entries, start), start),
        today=today,
        lead_on=len(on_quarters(entries, hour_start, start)),
        evu_from=running_evu_start(entries, start),
        lead_run=run_before(entries, start, _midnight_before(day_start)),
    )


def _midnight_before(day_start: int) -> int:
    """Epoch of the local midnight that starts the day before day_start."""
    day = datetime.datetime.fromtimestamp(day_start - 1, HELSINKI).date()
    return int(HELSINKI.localize(datetime.datetime.combine(day, datetime.time())).timestamp())


def moved_to_next_day(program: dict) -> int:
    """ON quarters an earlier re-plan of the day moved into the next day; a
    later plan of the next day must count them again."""
    return int(program[MOVED_KEY]) if MOVED_KEY in program else 0


def running_evu_start(entries: list, at: int) -> Optional[int]:
    """The start of the run of touching EVU entries that reaches at, or None."""
    evu = {
        int(e["timestamp"]): int(e["timestamp"]) + _minutes(e) * 60
        for e in entries
        if e["command"] == "EVU"
    }
    ends = {stop: t for t, stop in evu.items()}
    covering = [t for t, stop in evu.items() if t < at <= stop]
    if not covering:
        return None
    start, seen = covering[0], set()
    while start in ends and start not in seen:
        seen.add(start)
        start = ends[start]
    return start


def _minutes(entry: dict) -> int:
    if "duration_minutes" not in entry or entry["duration_minutes"] is None:
        raise ValueError(f"Schedule entry at {entry['timestamp']} has no duration")
    return int(entry["duration_minutes"])


def on_quarters(entries: list, start: int, stop: int) -> set:
    """Quarter starts in [start, stop) that the ON entries cover."""
    out: set = set()
    for e in entries:
        if e["command"] != "ON":
            continue
        t = int(e["timestamp"])
        end = t + _minutes(e) * 60
        first = t - t % QUARTER_S + (QUARTER_S if t % QUARTER_S else 0)
        out.update(q for q in range(first, end, QUARTER_S) if start <= q < stop)
    return out


def last_on_end(entries: list, before: int) -> Optional[int]:
    """When the last ON before the time ended (cut at the time), or None."""
    ends = [
        min(int(e["timestamp"]) + _minutes(e) * 60, before)
        for e in entries
        if e["command"] == "ON" and int(e["timestamp"]) < before
    ]
    return max(ends) if ends else None


def run_before(entries: list, at: int, since: int) -> tuple:
    """(ON quarters of the run that ends at at, OFF quarters before that run).
    The entries start at since; with no ON before the run, the OFF count is
    the quarters from since, the least it can be."""
    on = on_quarters(entries, 0, at)
    run = 0
    while at - (run + 1) * QUARTER_S in on:
        run += 1
    if run == 0:
        return 0, 0
    run_start = at - run * QUARTER_S
    earlier = [q for q in on if q < run_start]
    last_end = max(earlier) + QUARTER_S if earlier else since
    return run, max(0, run_start - last_end) // QUARTER_S


def lead_off(last_end: Optional[int], start: int) -> int:
    """OFF quarters between the last ON and the window; 0 when unknown."""
    return 0 if last_end is None else max(0, (start - last_end) // QUARTER_S)


def hour_key(t: pd.Timestamp) -> pd.Timestamp:
    return t.tz_convert("UTC").floor("h").tz_convert(HELSINKI)


def select(
    priorities: pd.DataFrame,
    n: int,
    caps: dict,
    max_off_h,
    lead: int,
    lead_on: int = 0,
    rules: PlanRules = PlanRules(),
    day_start: Optional[int] = None,
    day_quarters: int = 0,
    carried: int = 0,
    lead_run: tuple = (0, 0),
) -> Selection:
    """The window's ON quarters. priorities: one row per quarter, indexed by
    aware quarter start, heating_prio in EUR per hour of ON. caps: {hour
    start: ON quarters allowed}, keyed as hour_key gives. day_start (epoch),
    day_quarters (the day's own quarters) and carried: with day_start, at
    most carried + floor(max_shift_share * day_quarters) ON quarters fall
    before it. lead_run: see Window. Without a rule-keeping plan the rules
    drop, see qp.plan."""
    costs = list(priorities["heating_prio"] * QUARTER_H)
    hours = [hour_key(t) for t in priorities.index]
    max_off = None if max_off_h is None else int(round(max_off_h * 4))
    hard = None if rules.max_off_hard_h is None else int(round(rules.max_off_hard_h * 4))
    shift = _shift_limit(priorities.index, day_start, day_quarters, carried, rules)
    chosen = qp.plan(
        costs,
        hours,
        caps,
        n,
        max_off,
        lead,
        lead_on=lead_on,
        max_off_hard=hard,
        gap_penalty=rules.gap_penalty_eur_per_h,
        min_block=rules.min_block_quarters,
        shift=shift,
        lead_run=lead_run,
    )
    if max_off is None and shift is None:
        free = chosen
    else:
        free = qp.plan(costs, hours, caps, n, None, lead, lead_on=lead_on)
    flags = pd.Series(chosen.on, index=priorities.index)
    return Selection(
        runs=runs(priorities.loc[flags.to_numpy()]),
        on_index=priorities.index[flags.to_numpy()],
        cost_eur=_real_cost(chosen.on, costs),
        free_cost_eur=_real_cost(free.on, costs),
        gap_kept=chosen.gap_kept,
        quarters=n,
        gap_penalty_eur=chosen.gap_penalty,
        shift_kept=chosen.shift_kept,
        block_kept=chosen.block_kept,
    )


def _shift_limit(
    index: pd.Index, day_start: Optional[int], day_quarters: int, carried: int, rules
) -> Optional[tuple]:
    """(index of the day's first quarter, most ON quarters before it). A
    retry after the day's quarters ran early has carried below 0."""
    if day_start is None or rules.max_shift_share >= 1.0:
        return None
    first = int((index < pd.Timestamp(day_start, unit="s", tz="UTC")).sum())
    share = int(math.floor(rules.max_shift_share * day_quarters + 1e-9))
    return first, max(0, carried + share)


def _real_cost(on: tuple, costs: list) -> float:
    return float(sum(c for c, x in zip(costs, on) if x))


def runs(selected: pd.DataFrame) -> pd.DataFrame:
    """Consecutive ON quarters merged: one row per run, indexed by its start,
    with duration_minutes, cost_eur and the run's mean price and rate."""
    rows = []
    for _, run in selected.groupby(_run_ids(selected.index)):
        rows.append(
            {
                "start": run.index[0],
                "duration_minutes": 15 * len(run),
                "heating_prio": float(run["heating_prio"].mean()),
                "price_total": float(run["price_total"].mean()),
                "solar_yield_avg_prediction": float(run["solar_yield_avg_prediction"].mean()),
                "cost_eur": float(run["heating_prio"].sum() * QUARTER_H),
            }
        )
    columns = ["duration_minutes", "heating_prio", "price_total"]
    columns += ["solar_yield_avg_prediction", "cost_eur"]
    if not rows:
        return pd.DataFrame(columns=columns)
    return pd.DataFrame(rows).set_index("start")[columns]


def _run_ids(index: pd.Index) -> list:
    ids, run, previous = [], 0, None
    for t in index:
        if previous is not None and (t - previous) != pd.Timedelta(seconds=QUARTER_S):
            run += 1
        ids.append(run)
        previous = t
    return ids


def _stamp(entry: dict, t: int) -> dict:
    out = dict(entry)
    when = datetime.datetime.fromtimestamp(t, HELSINKI)
    out["timestamp"] = t
    out["utc_time"] = when.astimezone(datetime.timezone.utc).isoformat()
    out["local_time"] = when.isoformat()
    return out


def split_at(entries: list, boundary: int) -> tuple:
    """(entries before, entries from) the boundary; an ON or EVU entry that
    runs over it is cut in two."""
    before, after = [], []
    for e in entries:
        t = int(e["timestamp"])
        if t >= boundary:
            after.append(e)
            continue
        if e["command"] in ("ON", "EVU") and t + _minutes(e) * 60 > boundary:
            head = dict(e, duration_minutes=(boundary - t) // 60)
            tail = _stamp(dict(e, duration_minutes=_minutes(e) - (boundary - t) // 60), boundary)
            if "estimated_cost_eur" in e and e["estimated_cost_eur"]:
                share = head["duration_minutes"] / _minutes(e)
                head["estimated_cost_eur"] = round(e["estimated_cost_eur"] * share, 3)
                tail["estimated_cost_eur"] = round(e["estimated_cost_eur"] * (1 - share), 3)
            before.append(head)
            after.append(tail)
        else:
            before.append(e)
    return before, after


def revise_today(
    program: dict, load_id: str, new_entries: list, start: int, moved: int = 0
) -> dict:
    """Today's program with its schedule from start replaced by new_entries.
    Entries before start stay, executed or not; a block over start is cut.
    moved: ON quarters this re-plan shifted into the next day."""
    if load_id not in program["loads"]:
        raise ValueError(f"Today's program has no {load_id} load to re-plan")
    revised = copy.deepcopy(program)
    load = revised["loads"][load_id]
    kept, _ = split_at(load["schedule"], start)
    cut = [e for e in kept if e["command"] in ("ON", "EVU")]
    running = cut and int(cut[-1]["timestamp"]) + _minutes(cut[-1]) * 60 == start
    if running and not any(int(e["timestamp"]) == start for e in new_entries):
        ale = {"command": "ALE", "duration_minutes": None, "reason": "replanned"}
        new_entries = [_stamp(ale, start)] + new_entries
    revised["loads"][load_id] = with_schedule(load, kept + new_entries)
    revised["revised_at"] = datetime.datetime.now(HELSINKI).isoformat()
    revised[MOVED_KEY] = moved
    return revised


def with_schedule(load: dict, entries: list) -> dict:
    """The load with the schedule and its ON totals set from the entries."""
    on = [e for e in entries if e["command"] == "ON"]
    costs = [e["estimated_cost_eur"] for e in on if "estimated_cost_eur" in e]
    return dict(
        load,
        schedule=entries,
        total_hours_on=sum(_minutes(e) for e in on) / 60,
        total_intervals_on=len(on),
        estimated_cost_eur=round(sum(c for c in costs if c), 2),
    )
