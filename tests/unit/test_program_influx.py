"""The series a program write replaces in InfluxDB."""

import datetime

import pytest

from src.common.local_time import HELSINKI
from src.control import program_influx


def test_the_predicate_names_one_program_series():
    predicate = program_influx.series_predicate("2026-12-09", "adjusted")
    assert predicate == (
        '_measurement="load_control" AND program_date="2026-12-09" AND data_type="adjusted"'
    )


@pytest.mark.parametrize("data_type", ["actual", "simulation", 'plan" OR data_type="actual'])
def test_only_plan_and_adjusted_series_are_replaced(data_type):
    with pytest.raises(ValueError):
        program_influx.series_predicate("2026-12-09", data_type)


@pytest.mark.parametrize("program_date", ["2026-12-9x", '2026-12-09" OR x="1', ""])
def test_a_bad_program_date_is_refused(program_date):
    with pytest.raises(ValueError):
        program_influx.series_predicate(program_date, "plan")
    with pytest.raises(ValueError):
        program_influx.series_range(program_date)


@pytest.mark.parametrize("program_date", ["2026-12-09", "2026-10-25", "2027-03-28"])
def test_the_range_holds_the_whole_local_day_with_a_margin(program_date):
    """Also on the 25 h and 23 h days of the clock changes."""
    start, stop = program_influx.series_range(program_date)
    day = datetime.date.fromisoformat(program_date)
    first = HELSINKI.localize(datetime.datetime.combine(day, datetime.time()))
    last = HELSINKI.localize(datetime.datetime.combine(day, datetime.time(23, 45)))
    assert start <= first - datetime.timedelta(days=1)
    assert stop >= last + datetime.timedelta(days=1)
    assert stop - start < datetime.timedelta(days=6)
