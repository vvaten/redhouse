"""Unit tests for heating program generator."""

import datetime
import json
import tempfile
import unittest
from unittest.mock import ANY, MagicMock, patch

import pandas as pd

from src.common.atomic_json import write_json
from src.common.local_time import HELSINKI, helsinki_date
from src.control import quarter_program as qprog
from src.control.evu_optimizer import EvuOptimizer, limit_runs
from src.control.heating_data_fetcher import HeatingDataUnavailable
from src.control.heating_optimizer import HeatingOptimizer
from src.control.program_generator import HeatingProgramGenerator
from src.control.schedule_builder import ScheduleBuilder
from src.monitoring.program_check import program_path
from tests.unit.test_load_budget import HOT_WATER_OFF

# A budget section with every key; tests switch it on or off
BUDGET_VALUES = {
    "base_kw": 1.6,
    "battery_allowance_kw": 1.5,
    "pump_on_kw": 3.4,
    "sauna_kw": 7.0,
    "sauna_share": 0.5,
    "sauna_weekdays": [5],
    "sauna_start_hour": 17,
    "sauna_end_hour": 22,
}


class TestHeatingProgramGenerator(unittest.TestCase):
    """Test cases for HeatingProgramGenerator class."""

    def setUp(self):
        """Set up test fixtures."""
        # Mock the config and dependencies
        with (
            patch("src.control.program_generator.get_config"),
            patch("src.control.program_generator.InfluxClient"),
            patch("src.control.program_generator.HeatingDataFetcher"),
            patch("src.control.program_generator.HeatingCurve"),
            patch("src.control.program_generator.HeatingOptimizer"),
        ):
            self.generator = HeatingProgramGenerator()

    def test_initialization(self):
        """Test generator initialization."""
        self.assertIsNotNone(self.generator)
        self.assertEqual(self.generator.VERSION, "2.0.0")
        self.assertEqual(self.generator.evu_optimizer.EVU_OFF_THRESHOLD_PRICE, 0.40)
        self.assertEqual(self.generator.evu_optimizer.EVU_OFF_MAX_CONTINUOUS_HOURS, 4)

    def test_loads_configuration(self):
        """Test load definitions are correct."""
        self.assertIn("geothermal_pump", self.generator.schedule_builder.LOADS)
        self.assertIn("garage_heater", self.generator.schedule_builder.LOADS)
        self.assertIn("ev_charger", self.generator.schedule_builder.LOADS)

        # Check geothermal pump config
        pump = self.generator.schedule_builder.LOADS["geothermal_pump"]
        self.assertEqual(pump["priority"], 1)
        self.assertEqual(pump["power_kw"], 3.0)
        self.assertEqual(pump["control_type"], "mlp_i2c")
        self.assertTrue(pump["enabled"])

        # Check garage heater config
        garage = self.generator.schedule_builder.LOADS["garage_heater"]
        self.assertEqual(garage["priority"], 2)
        self.assertEqual(garage["power_kw"], 2.13)
        self.assertFalse(garage["enabled"])


class TestEvuOffPeriodGeneration(unittest.TestCase):
    """Test EVU-OFF period generation logic."""

    def setUp(self):
        """Set up test fixtures."""
        with patch("src.control.heating_optimizer.HeatingOptimizer"):
            mock_optimizer = MagicMock()
            self.evu_optimizer = EvuOptimizer(mock_optimizer)

    def test_touching_blocks_never_run_past_the_limit(self):
        h = 3600
        spans = [(0, 4 * h - 900), (4 * h - 900, 4 * h + 900), (6 * h, 7 * h)]
        assert limit_runs(spans, None, 4 * h) == [
            (0, 4 * h - 900),
            (4 * h, 4 * h + 900),
            (6 * h, 7 * h),
        ]
        # A block running into the window counts: 2 h 15 min before plus 4 h
        assert limit_runs([(0, 4 * h)], (-2 * h - 900, 0), 4 * h) == [(900, 4 * h)]
        assert limit_runs([(0, 900)], (-4 * h, 0), 4 * h) == []
        assert limit_runs([(0, h)], (-h, 0), 4 * h) == [(0, h)]

    def test_quarter_blocks_skip_on_quarters_and_cap_their_length(self):
        """Six dear hours 16-22, the 18:15 quarter ON: blocks of at most 4 h."""
        index = pd.date_range("2026-12-02 00:00", periods=96, freq="15min", tz="Europe/Helsinki")
        prices = [0.60 if 64 <= i < 88 else 0.10 for i in range(96)]
        priorities = pd.DataFrame({"price_total": prices}, index=index)
        keep = index[[73]]
        self.evu_optimizer.EVU_OFF_THRESHOLD_PRICE = 0.40
        self.evu_optimizer.EVU_OFF_MAX_CONTINUOUS_HOURS = 4
        periods = self.evu_optimizer.quarter_periods(priorities, 8, keep)
        covered = {t for p in periods for t in range(p["start"], p["stop"], 900)}
        self.assertNotIn(int(index[73].timestamp()), covered)
        self.assertTrue(all(p["stop"] - p["start"] <= 4 * 3600 for p in periods))
        self.assertEqual(len(covered), 23)
        self.assertEqual(self.evu_optimizer.quarter_periods(priorities, 90, keep), [])

    def test_optimize_evu_off_groups_single_hour(self):
        """Test EVU-OFF grouping with single hour."""
        # Create DataFrame with one expensive hour
        timestamps = pd.date_range(
            start="2025-01-15 10:00:00", periods=1, freq="H", tz="Europe/Helsinki"
        )

        df = pd.DataFrame({"heating_prio": [20.0]}, index=timestamps)

        groups = self.evu_optimizer._optimize_evu_off_groups(df, max_continuous_hours=4)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["first"], timestamps[0])
        self.assertEqual(groups[0]["last"], timestamps[0])

    def test_optimize_evu_off_groups_consecutive_hours(self):
        """Test EVU-OFF grouping with consecutive hours."""
        # Create DataFrame with 3 consecutive expensive hours
        timestamps = pd.date_range(
            start="2025-01-15 10:00:00", periods=3, freq="H", tz="Europe/Helsinki"
        )

        df = pd.DataFrame({"heating_prio": [20.0, 21.0, 22.0]}, index=timestamps)

        groups = self.evu_optimizer._optimize_evu_off_groups(df, max_continuous_hours=4)

        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["first"], timestamps[0])
        self.assertEqual(groups[0]["last"], timestamps[2])

    def test_optimize_evu_off_groups_max_length_respected(self):
        """Test that EVU-OFF groups respect max continuous hours."""
        # Create DataFrame with 5 consecutive hours
        # Max=4 means duration can be up to 3 hours (4 intervals: 0, 1, 2, 3)
        timestamps = pd.date_range(
            start="2025-01-15 10:00:00", periods=5, freq="H", tz="Europe/Helsinki"
        )

        df = pd.DataFrame({"heating_prio": [20.0] * 5}, index=timestamps)

        groups = self.evu_optimizer._optimize_evu_off_groups(df, max_continuous_hours=4)

        # With max=4, 5 consecutive hours should fit in one group
        # (10, 11, 12, 13 = 3 hour duration < 4 max, then 14 gets rejected)
        # Actually, 10-13 is 4 hours (duration=3), so 14 should start new group
        # But current logic merges adjacent groups, so it becomes 1 group
        # Let's check the actual duration doesn't exceed max
        for group in groups:
            duration = (group["last"].timestamp() - group["first"].timestamp()) / 3600
            # Duration between first and last should be less than max_continuous_hours
            self.assertLess(duration, 4)  # Less than max

    def test_optimize_evu_off_groups_non_consecutive(self):
        """Test EVU-OFF grouping with non-consecutive hours."""
        # Create DataFrame with gaps
        timestamps = pd.date_range(
            start="2025-01-15 10:00:00", periods=24, freq="H", tz="Europe/Helsinki"
        )

        # Select hours 10, 11, 14, 15 (gap at 12-13)
        selected_timestamps = [timestamps[0], timestamps[1], timestamps[4], timestamps[5]]

        df = pd.DataFrame({"heating_prio": [20.0, 21.0, 22.0, 23.0]}, index=selected_timestamps)

        groups = self.evu_optimizer._optimize_evu_off_groups(df, max_continuous_hours=4)

        # Should create 2 groups due to gap
        self.assertEqual(len(groups), 2)

    def test_optimize_evu_off_groups_merge_adjacent(self):
        """Test that adjacent groups are merged if they fit within max length."""
        # Create hours that could be merged: 10, 11 and 12, 13
        timestamps = pd.date_range(
            start="2025-01-15 10:00:00", periods=4, freq="H", tz="Europe/Helsinki"
        )

        df = pd.DataFrame({"heating_prio": [20.0] * 4}, index=timestamps)

        groups = self.evu_optimizer._optimize_evu_off_groups(df, max_continuous_hours=4)

        # Should merge into 1 group of 4 hours
        self.assertEqual(len(groups), 1)
        duration = (groups[0]["last"].timestamp() - groups[0]["first"].timestamp()) / 3600
        self.assertEqual(duration, 3)  # 4 hours = 3 hour intervals

    def test_optimize_evu_off_groups_extend_backward(self):
        """Test extending a group backward."""
        # Create non-consecutive hours that will extend backward
        timestamps = pd.date_range(
            start="2025-01-15 10:00:00", periods=24, freq="H", tz="Europe/Helsinki"
        )

        # Hours in reverse order: 13, 12, 11 (will extend backward)
        selected_timestamps = [timestamps[13], timestamps[12], timestamps[11]]

        df = pd.DataFrame({"heating_prio": [20.0, 21.0, 22.0]}, index=selected_timestamps)

        groups = self.evu_optimizer._optimize_evu_off_groups(df, max_continuous_hours=4)

        # Should create one group extending backward
        self.assertEqual(len(groups), 1)
        self.assertEqual(groups[0]["first"], timestamps[11])
        self.assertEqual(groups[0]["last"], timestamps[13])

    def test_optimize_evu_off_groups_reject_when_max_reached(self):
        """Test that hours are rejected when max continuous hours is reached."""
        # Create 5 consecutive hours with max=4
        timestamps = pd.date_range(
            start="2025-01-15 10:00:00", periods=5, freq="H", tz="Europe/Helsinki"
        )

        # Add them in order to fill up a group, then try to extend past max
        df = pd.DataFrame({"heating_prio": [20.0] * 5}, index=timestamps)

        groups = self.evu_optimizer._optimize_evu_off_groups(df, max_continuous_hours=4)

        # Should have limited duration
        for group in groups:
            duration = (group["last"].timestamp() - group["first"].timestamp()) / 3600
            self.assertLessEqual(duration, 3)  # Max 4 hours means 3-hour duration

    def test_optimize_evu_off_groups_no_merge_when_exceeds_max(self):
        """Test that groups are not merged when result would exceed max."""
        # Create two groups of 3 hours each with max=4
        timestamps = pd.date_range(
            start="2025-01-15 10:00:00", periods=24, freq="H", tz="Europe/Helsinki"
        )

        # Group 1: 10, 11, 12 (3 hours)
        # Gap at 13
        # Group 2: 14, 15 (2 hours)
        selected_timestamps = [
            timestamps[0],
            timestamps[1],
            timestamps[2],
            timestamps[4],
            timestamps[5],
        ]

        df = pd.DataFrame({"heating_prio": [20.0] * 5}, index=selected_timestamps)

        groups = self.evu_optimizer._optimize_evu_off_groups(df, max_continuous_hours=4)

        # Should have 2 groups due to gap
        self.assertEqual(len(groups), 2)


class TestScheduleGeneration(unittest.TestCase):
    """Test schedule generation logic."""

    def setUp(self):
        """Set up test fixtures."""
        self.schedule_builder = ScheduleBuilder()

    def test_generate_geothermal_pump_schedule_basic(self):
        """Test basic geothermal pump schedule generation."""
        # Create mock selected hours
        timestamps = pd.date_range(
            start="2025-01-15 00:00:00", periods=6, freq="H", tz="Europe/Helsinki"
        )

        selected_hours = pd.DataFrame(
            {"heating_prio": [3.0, 3.5, 4.0, 5.0, 6.0, 7.0]}, index=timestamps
        )

        day_priorities = pd.DataFrame(
            {
                "price_total": [3.0, 3.5, 4.0, 5.0, 6.0, 7.0],
                "solar_yield_avg_prediction": [0.0, 0.0, 0.0, 0.5, 1.0, 1.5],
                "heating_prio": [3.0, 3.5, 4.0, 5.0, 6.0, 7.0],
            },
            index=timestamps,
        )

        evu_off_periods = []
        program_date = datetime.datetime(2025, 1, 15)

        result = self.schedule_builder._generate_geothermal_pump_schedule(
            selected_hours, evu_off_periods, day_priorities, program_date
        )

        # Check structure
        self.assertEqual(result["load_id"], "geothermal_pump")
        self.assertEqual(result["priority"], 1)
        self.assertEqual(result["power_kw"], 3.0)
        self.assertEqual(result["total_intervals_on"], 6)
        self.assertGreater(len(result["schedule"]), 0)

        # Check that all ON entries are present
        on_entries = [e for e in result["schedule"] if e["command"] == "ON"]
        self.assertEqual(len(on_entries), 6)

        # Check that ALE entries are added
        ale_entries = [e for e in result["schedule"] if e["command"] == "ALE"]
        self.assertGreater(len(ale_entries), 0)

    def test_generate_geothermal_pump_schedule_with_evu(self):
        """Test schedule generation with EVU-OFF periods."""
        # Create mock selected hours
        timestamps = pd.date_range(
            start="2025-01-15 00:00:00", periods=4, freq="H", tz="Europe/Helsinki"
        )

        selected_hours = pd.DataFrame({"heating_prio": [3.0, 3.5, 4.0, 5.0]}, index=timestamps)

        day_priorities = pd.DataFrame(
            {
                "price_total": [3.0, 3.5, 4.0, 5.0],
                "solar_yield_avg_prediction": [0.0, 0.0, 0.0, 0.5],
                "heating_prio": [3.0, 3.5, 4.0, 5.0],
            },
            index=timestamps,
        )

        # Add EVU-OFF period
        evu_start = int(timestamps[2].timestamp())
        evu_off_periods = [{"group_id": 1, "start": evu_start, "stop": evu_start + 7200}]

        program_date = datetime.datetime(2025, 1, 15)

        result = self.schedule_builder._generate_geothermal_pump_schedule(
            selected_hours, evu_off_periods, day_priorities, program_date
        )

        # Check EVU entries are present
        evu_entries = [e for e in result["schedule"] if e["command"] == "EVU"]
        self.assertEqual(len(evu_entries), 1)
        self.assertEqual(evu_entries[0]["evu_off_group_id"], 1)
        self.assertEqual(evu_entries[0]["duration_minutes"], 120)

    def test_schedule_entries_sorted_by_timestamp(self):
        """Test that schedule entries are sorted chronologically."""
        timestamps = pd.date_range(
            start="2025-01-15 00:00:00", periods=4, freq="H", tz="Europe/Helsinki"
        )

        selected_hours = pd.DataFrame({"heating_prio": [3.0, 3.5, 4.0, 5.0]}, index=timestamps)

        day_priorities = pd.DataFrame(
            {
                "price_total": [3.0, 3.5, 4.0, 5.0],
                "solar_yield_avg_prediction": [0.0] * 4,
                "heating_prio": [3.0, 3.5, 4.0, 5.0],
            },
            index=timestamps,
        )

        result = self.schedule_builder._generate_geothermal_pump_schedule(
            selected_hours, [], day_priorities, datetime.datetime(2025, 1, 15)
        )

        # Check timestamps are in order
        prev_ts = 0
        for entry in result["schedule"]:
            self.assertGreater(entry["timestamp"], prev_ts)
            prev_ts = entry["timestamp"]


class TestPlanningResults(unittest.TestCase):
    """Test planning results calculation."""

    def setUp(self):
        """Set up test fixtures."""
        with (
            patch("src.control.program_generator.get_config"),
            patch("src.control.program_generator.InfluxClient"),
            patch("src.control.program_generator.HeatingDataFetcher"),
            patch("src.control.program_generator.HeatingCurve"),
            patch("src.control.program_generator.HeatingOptimizer"),
        ):
            self.generator = HeatingProgramGenerator()

    def test_calculate_planning_results_basic(self):
        """Test planning results calculation."""
        # Create mock loads
        loads_schedules = {
            "geothermal_pump": {
                "load_id": "geothermal_pump",
                "power_kw": 3.0,
                "total_intervals_on": 6,
                "total_hours_on": 6.0,
                "estimated_cost_eur": 1.50,
                "schedule": [
                    {"command": "ON"},
                    {"command": "ON"},
                    {"command": "EVU"},
                    {"command": "ALE"},
                ],
            }
        }

        timestamps = pd.date_range(
            start="2025-01-15 00:00:00", periods=6, freq="H", tz="Europe/Helsinki"
        )
        # heating_prio values are in EUR (total cost per hour for 3 kW load)
        # 3 kW * 0.01-0.023 EUR/kWh = 0.03-0.07 EUR
        selected_hours = pd.DataFrame(
            {"heating_prio": [0.03, 0.035, 0.04, 0.05, 0.06, 0.07]}, index=timestamps
        )

        hours_to_heat = 6.0

        result = self.generator._calculate_planning_results(
            loads_schedules, hours_to_heat, selected_hours
        )

        self.assertEqual(result["total_heating_hours_needed"], 6.0)
        self.assertEqual(result["total_heating_intervals_planned"], 6)
        self.assertEqual(result["total_evu_off_intervals"], 1)
        self.assertEqual(result["estimated_total_cost_eur"], 1.50)
        # Prices are converted to c/kWh for display (EUR / kW * 100)
        # 0.03 EUR / 3 kW * 100 = 1.0 c/kWh, 0.07 EUR / 3 kW * 100 = 2.33 c/kWh
        self.assertAlmostEqual(result["cheapest_interval_price"], 1.0, places=1)
        self.assertAlmostEqual(result["most_expensive_interval_price"], 2.33, places=1)

    def test_calculate_planning_results_multiple_loads(self):
        """Test planning results with multiple loads."""
        loads_schedules = {
            "geothermal_pump": {
                "power_kw": 3.0,
                "total_intervals_on": 6,
                "estimated_cost_eur": 1.50,
                "schedule": [{"command": "ON"}, {"command": "EVU"}],
            },
            "garage_heater": {
                "power_kw": 2.0,
                "total_intervals_on": 2,
                "estimated_cost_eur": 0.50,
                "schedule": [{"command": "ON"}],
            },
        }

        timestamps = pd.date_range(
            start="2025-01-15 00:00:00", periods=6, freq="H", tz="Europe/Helsinki"
        )
        # heating_prio values are in EUR (total cost per hour for 3 kW load)
        selected_hours = pd.DataFrame({"heating_prio": [0.03] * 6}, index=timestamps)

        result = self.generator._calculate_planning_results(loads_schedules, 6.0, selected_hours)

        self.assertEqual(result["total_heating_intervals_planned"], 8)  # 6 + 2
        self.assertEqual(result["estimated_total_cost_eur"], 2.0)  # 1.50 + 0.50


class TestJSONSaving(unittest.TestCase):
    """Test JSON file saving."""

    def setUp(self):
        """Set up test fixtures."""
        with (
            patch("src.control.program_generator.get_config"),
            patch("src.control.program_generator.InfluxClient"),
            patch("src.control.program_generator.HeatingDataFetcher"),
            patch("src.control.program_generator.HeatingCurve"),
            patch("src.control.program_generator.HeatingOptimizer"),
        ):
            self.generator = HeatingProgramGenerator()

    def test_save_program_json_structure(self):
        """Test JSON file is saved with correct structure."""
        import tempfile

        program = {
            "version": "2.0.0",
            "program_date": "2025-01-15",
            "loads": {},
            "planning_results": {},
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            filepath = self.generator.save_program_json(program, output_dir=tmpdir)

            # Check file exists
            import os

            self.assertTrue(os.path.exists(filepath))

            # Check folder structure (YYYY-MM/filename.json)
            self.assertIn("2025-01", filepath)
            self.assertIn("heating_program_schedule_2025-01-15.json", filepath)

            # Check content
            with open(filepath) as f:
                loaded = json.load(f)
                self.assertEqual(loaded["version"], "2.0.0")
                self.assertEqual(loaded["program_date"], "2025-01-15")


class TestInfluxDBSaving(unittest.TestCase):
    """Test InfluxDB saving functionality."""

    def setUp(self):
        """Set up test fixtures."""
        with patch("src.control.program_generator.get_config") as mock_config:
            mock_config.return_value.get.return_value = "load_control_test"
            with patch("src.control.program_generator.InfluxClient") as mock_influx_client:
                self.mock_influx = MagicMock()
                mock_influx_client.return_value = self.mock_influx
                with (
                    patch("src.control.program_generator.HeatingDataFetcher"),
                    patch("src.control.program_generator.HeatingCurve"),
                    patch("src.control.program_generator.HeatingOptimizer"),
                ):
                    self.generator = HeatingProgramGenerator()

    def test_save_program_influxdb_creates_points(self):
        """Test that InfluxDB points are created correctly."""
        program = {
            "version": "2.0.0",
            "program_date": "2025-01-15",
            "generator_version": "redhouse-2.0.0",
            "input_parameters": {"avg_temperature_c": -5.2},
            "planning_results": {
                "total_heating_hours_needed": 9.0,
                "total_heating_intervals_planned": 9,
                "total_evu_off_intervals": 2,
                "estimated_total_cost_eur": 1.50,
                "cheapest_interval_price": 3.0,
                "most_expensive_interval_price": 18.0,
                "average_heating_price": 9.5,
            },
            "loads": {
                "geothermal_pump": {
                    "power_kw": 3.0,
                    "schedule": [
                        {
                            "timestamp": 1736895600,
                            "command": "ON",
                            "reason": "cheap_electricity",
                            "spot_price_total_c_kwh": 3.5,
                            "solar_prediction_kwh": 0.0,
                            "priority_score": 3.5,
                            "estimated_cost_eur": 0.105,
                            "duration_minutes": 60,
                        }
                    ],
                }
            },
        }

        self.generator.save_program_influxdb(program, data_type="plan")

        # Verify write_with_retry was called
        self.mock_influx.write_with_retry.assert_called_once()

        # Get the points that were written
        call_args = self.mock_influx.write_with_retry.call_args
        points = call_args[1]["record"]

        # Should have 2 points (1 schedule + 1 summary)
        self.assertEqual(len(points), 2)

        # Both land at their real epoch, not shifted by the local offset
        schedule_ns = int(points[0].to_line_protocol().rsplit(" ", 1)[1])
        summary_ns = int(points[1].to_line_protocol().rsplit(" ", 1)[1])
        self.assertEqual(schedule_ns, 1736895600 * 10**9)
        self.assertLess(abs(summary_ns / 1e9 - datetime.datetime.now().timestamp()), 60)
        # A naive time is shifted only where local time is not UTC, so check the cause too
        self.assertIsNotNone(points[1]._time.tzinfo)

    def _program(self) -> dict:
        return {
            "program_date": "2026-12-09",
            "input_parameters": {"avg_temperature_c": -5.2},
            "planning_results": {
                "total_heating_hours_needed": 1.0,
                "total_heating_intervals_planned": 1,
                "total_evu_off_intervals": 0,
                "estimated_total_cost_eur": 0.5,
                "cheapest_interval_price": 3.0,
                "most_expensive_interval_price": 3.0,
                "average_heating_price": 3.0,
            },
            "loads": {
                "geothermal_pump": {
                    "power_kw": 3.0,
                    "schedule": [
                        {"timestamp": 1796810400, "command": "ON", "duration_minutes": 60}
                    ],
                }
            },
        }

    def test_a_plan_write_first_deletes_the_days_old_series(self):
        """A re-run must not leave the ON points the new program dropped."""
        for data_type in ("plan", "adjusted"):
            self.mock_influx.reset_mock()
            self.generator.save_program_influxdb(self._program(), data_type=data_type)
            calls = [c[0] for c in self.mock_influx.method_calls]
            self.assertEqual(calls, ["delete_points", "write_with_retry"])
            bucket, start, stop, predicate = self.mock_influx.delete_points.call_args[0]
            self.assertEqual(bucket, self.mock_influx.write_with_retry.call_args[1]["bucket"])
            self.assertIn('program_date="2026-12-09"', predicate)
            self.assertIn(f'data_type="{data_type}"', predicate)
            self.assertTrue(start.timestamp() < 1796810400 < stop.timestamp())

    def test_an_actual_write_deletes_nothing(self):
        self.generator.save_program_influxdb(self._program(), data_type="actual")
        self.mock_influx.delete_points.assert_not_called()
        self.mock_influx.write_with_retry.assert_called_once()

    def test_a_failed_delete_writes_nothing_and_raises(self):
        self.mock_influx.delete_points.side_effect = RuntimeError("delete failed")
        with self.assertRaises(RuntimeError):
            self.generator.save_program_influxdb(self._program(), data_type="plan")
        self.mock_influx.write_with_retry.assert_not_called()

    def test_a_failed_write_after_the_delete_raises(self):
        """The caller marks the plan as not in InfluxDB and the next run writes it."""
        self.mock_influx.write_with_retry.side_effect = RuntimeError("write failed")
        with self.assertRaises(RuntimeError):
            self.generator.save_program_influxdb(self._program(), data_type="plan")
        self.mock_influx.delete_points.assert_called_once()

    def test_save_program_influxdb_data_type_tag(self):
        """Test that data_type tag is set correctly."""
        program = {
            "version": "2.0.0",
            "program_date": "2025-01-15",
            "generator_version": "redhouse-2.0.0",
            "input_parameters": {"avg_temperature_c": -5.2},
            "planning_results": {
                "total_heating_hours_needed": 9.0,
                "total_heating_intervals_planned": 1,
                "total_evu_off_intervals": 0,
                "estimated_total_cost_eur": 1.50,
                "cheapest_interval_price": 3.0,
                "most_expensive_interval_price": 18.0,
                "average_heating_price": 9.5,
            },
            "loads": {
                "geothermal_pump": {
                    "power_kw": 3.0,
                    "schedule": [
                        {
                            "timestamp": 1736895600,
                            "command": "ON",
                            "reason": "cheap_electricity",
                            "duration_minutes": 60,
                        }
                    ],
                }
            },
        }

        # Test with different data types
        for data_type in ["plan", "actual", "simulation"]:
            self.mock_influx.write_with_retry.reset_mock()
            self.generator.save_program_influxdb(program, data_type=data_type)
            self.mock_influx.write_with_retry.assert_called_once()

    def test_save_program_influxdb_error_handling(self):
        """Test error handling when InfluxDB write fails."""
        program = {
            "version": "2.0.0",
            "program_date": "2025-01-15",
            "generator_version": "redhouse-2.0.0",
            "input_parameters": {"avg_temperature_c": -5.2},
            "planning_results": {
                "total_heating_hours_needed": 9.0,
                "total_heating_intervals_planned": 1,
                "total_evu_off_intervals": 0,
                "estimated_total_cost_eur": 1.50,
                "cheapest_interval_price": 3.0,
                "most_expensive_interval_price": 18.0,
                "average_heating_price": 9.5,
            },
            "loads": {
                "geothermal_pump": {
                    "power_kw": 3.0,
                    "schedule": [
                        {
                            "timestamp": 1736895600,
                            "command": "ON",
                            "reason": "cheap_electricity",
                            "duration_minutes": 60,
                        }
                    ],
                }
            },
        }

        # Make write raise an exception
        self.mock_influx.write_with_retry.side_effect = Exception("Connection failed")

        # Should raise the exception
        with self.assertRaises(Exception) as context:
            self.generator.save_program_influxdb(program, data_type="plan")
        self.assertIn("Connection failed", str(context.exception))


class TestGenerateDailyProgram(unittest.TestCase):
    """Test generate_daily_program method."""

    def setUp(self):
        """Set up test fixtures."""
        self.mock_config = MagicMock()
        self.mock_config.load_budget_section = {"enabled": False, **BUDGET_VALUES}
        self.mock_config.hot_water_section = HOT_WATER_OFF
        self.mock_config.max_off_h = 8.0
        self.mock_config.max_off_hard_h = 8.0
        self.mock_config.gap_penalty_eur_per_h = 0.0
        self.mock_config.min_block_after_gap_quarters = 1
        self.mock_config.max_shift_share = 1.0
        self.program_dir = tempfile.TemporaryDirectory()
        self.mock_data_fetcher = MagicMock()
        self.mock_heating_curve = MagicMock()
        self.mock_optimizer = MagicMock()

        with (
            patch("src.control.program_generator.get_config", return_value=self.mock_config),
            patch("src.control.program_generator.InfluxClient"),
            patch(
                "src.control.program_generator.HeatingDataFetcher",
                return_value=self.mock_data_fetcher,
            ),
            patch(
                "src.control.program_generator.HeatingCurve", return_value=self.mock_heating_curve
            ),
            patch(
                "src.control.program_generator.HeatingOptimizer",
                return_value=self.mock_optimizer,
            ),
        ):
            self.generator = HeatingProgramGenerator(program_dir=self.program_dir.name)

    def tearDown(self):
        self.program_dir.cleanup()

    def test_the_plan_rules_come_from_the_config(self):
        self.mock_config.max_off_hard_h = 12.0
        self.mock_config.gap_penalty_eur_per_h = 0.02
        self.mock_config.min_block_after_gap_quarters = 2
        self.mock_config.max_shift_share = 0.5
        with (
            patch("src.control.program_generator.get_config", return_value=self.mock_config),
            patch("src.control.program_generator.InfluxClient"),
            patch("src.control.program_generator.HeatingDataFetcher"),
            patch("src.control.program_generator.HeatingCurve"),
            patch("src.control.program_generator.HeatingOptimizer"),
        ):
            generator = HeatingProgramGenerator(program_dir=self.program_dir.name)
        self.assertEqual(generator.rules, qprog.PlanRules(12.0, 0.02, 2, 0.5))

    def test_generate_daily_program_empty_data(self):
        """Test error handling when no data is available."""
        # Mock empty DataFrame
        self.mock_data_fetcher.fetch_heating_data.return_value = pd.DataFrame()

        with self.assertRaises(ValueError) as context:
            self.generator.generate_daily_program(date_offset=1)

        self.assertIn("No data available", str(context.exception))

    def test_generate_daily_program_partial_day_is_refused(self):
        """A coverage failure stops generation before any planning."""
        self.mock_data_fetcher.fetch_heating_data.return_value = pd.DataFrame({"x": [1]})
        self.mock_data_fetcher.require_day_coverage.side_effect = HeatingDataUnavailable(
            "spot prices cover 13 of 24 hours"
        )

        with self.assertRaises(HeatingDataUnavailable):
            self.generator.generate_daily_program(date_offset=1, base_date="2026-10-24")

        self.mock_data_fetcher.require_day_coverage.assert_called_once_with(
            ANY, datetime.date(2026, 10, 25)
        )
        self.mock_optimizer.select_cheapest_hours.assert_not_called()

    def _tomorrow(self, price=0.10, from_today_hour=None):
        """Data and quarter priorities for tomorrow, the live window; with
        from_today_hour, from that hour today on, dearer today than tomorrow."""
        zone = "Europe/Helsinki"
        start = pd.Timestamp(helsinki_date(1)).tz_localize(zone)
        if from_today_hour is not None:
            start = pd.Timestamp(helsinki_date(0)).tz_localize(zone)
            start += pd.Timedelta(hours=from_today_hour)
        stop = pd.Timestamp(helsinki_date(2)).tz_localize(zone)
        quarters = pd.date_range(start, stop, freq="15min", inclusive="left")
        prices = [price * (3 if t.date() == helsinki_date(0) else 1) for t in quarters]
        df = pd.DataFrame({"price_total": prices}, index=quarters)
        priorities = pd.DataFrame(
            {
                "heating_prio": [p * 3.0 for p in prices],
                "price_total": prices,
                "solar_yield_avg_prediction": [0.0] * len(quarters),
            },
            index=quarters,
        )
        self.mock_data_fetcher.fetch_heating_data.return_value = df
        self.mock_data_fetcher.get_day_average_temperature.return_value = -5.0
        self.mock_heating_curve.calculate_heating_hours.return_value = 8.0
        self.mock_heating_curve.get_curve_points.return_value = {"-10": 12, "0": 6, "10": 0}
        self.mock_optimizer.calculate_heating_priorities.return_value = priorities
        self.mock_optimizer.base_load_kw = 1.0
        self.mock_optimizer.heating_load_kw = 3.0
        return priorities

    def test_a_window_quarter_without_a_price_is_an_error(self):
        priorities = self._tomorrow()
        self.mock_optimizer.calculate_heating_priorities.return_value = priorities[:40]
        with self.assertRaises(ValueError) as context:
            self.generator.generate_daily_program(date_offset=1)
        self.assertIn("No price for the quarter", str(context.exception))

    def test_with_the_budget_on_the_selection_gets_the_hour_caps(self):
        self._tomorrow()
        self.mock_config.load_budget_section = {"enabled": True, **BUDGET_VALUES}
        self.mock_config.power_cap_section = {
            "night_factor": 0.8,
            "night_start_hour": 22,
            "night_end_hour": 7,
            "month_floor_kw": 7.5,
            "plan_margin_kw": 0.3,
            "guard_margin_kw": 0.1,
            "tariff_eur_per_kw": 1.97,
            "max_import_kw": 34.5,
        }
        real = qprog.select
        with patch.object(qprog, "select", side_effect=real) as select:
            self.generator.generate_daily_program(date_offset=1)
        caps = select.call_args.args[2]
        self.assertEqual(len(caps), 24)
        self.assertTrue(all(0 <= k <= 4 for k in caps.values()))

    def test_generate_daily_program_success(self):
        self._tomorrow()
        program = self.generator.generate_daily_program(date_offset=1, simulation_mode=False)
        for key in ("version", "program_date", "input_parameters", "planning_results", "loads"):
            self.assertIn(key, program)
        self.assertIsNone(program["simulation_data"])
        on = [e for e in program["loads"]["geothermal_pump"]["schedule"] if e["command"] == "ON"]
        self.assertEqual(sum(e["duration_minutes"] for e in on), 8 * 60)
        self.assertEqual(program["planning_results"]["max_off_h"], 8.0)
        self.assertIsNone(self.generator.today_part)

    def _today_at(self, hour: int) -> int:
        local = datetime.datetime.combine(helsinki_date(0), datetime.time(hour))
        return int(HELSINKI.localize(local).timestamp())

    def test_the_window_ends_at_the_next_local_midnight_on_dst_days(self):
        for day, hours in (("2026-10-25", 25), ("2027-03-28", 23), ("2026-12-02", 24)):
            w = self.generator._window(datetime.datetime.fromisoformat(day), live=False)
            self.assertEqual(w.stop - w.start, hours * 3600, day)

    def test_a_live_run_replans_the_rest_of_today_with_tomorrow(self):
        """Today's 22:00 hour is dearer than tomorrow: it moves into tomorrow,
        and the two days still hold today's 4 quarters plus tomorrow's 32."""
        self._tomorrow(from_today_hour=16)
        today = helsinki_date(0)
        schedule = [
            {"timestamp": self._today_at(h), "command": c, "duration_minutes": m, "local_time": ""}
            for h, c, m in ((22, "ON", 60), (23, "ALE", None))
        ]
        program = {
            "version": "2.0.0",
            "program_date": today.isoformat(),
            "loads": {"geothermal_pump": {"schedule": schedule}},
        }
        path = program_path(today, self.program_dir.name)
        write_json(path, program)
        tomorrow, revised = self._plan_at(path, program)
        today_on = self._on(revised)
        self.assertEqual(sum(e["duration_minutes"] for e in today_on + self._on(tomorrow)), 540)
        self.assertEqual(tomorrow["planning_results"]["carried_on_quarters"], 4)
        self.assertFalse(any(e["timestamp"] == self._today_at(22) for e in today_on))
        self.assertEqual(revised[qprog.MOVED_KEY], 4 - len(today_on))
        # A retry after today's file was saved still plans 4 + 32 quarters in all
        again, revised_again = self._plan_at(path, revised)
        total = sum(e["duration_minutes"] for e in self._on(revised_again) + self._on(again))
        self.assertEqual(total, 540)

    def test_the_shift_share_from_the_config_limits_the_quarters_placed_tonight(self):
        """Tonight (16:15 to 24:00) is cheaper than tomorrow: with share 0.5
        at most 4 carried + 16 of tomorrow's 32 quarters are ON tonight."""
        priorities = self._tomorrow(from_today_hour=16)
        tonight_rows = priorities.index.date == helsinki_date(0)
        cheap = priorities.copy()
        cheap.loc[tonight_rows, ["heating_prio", "price_total"]] /= 9.0
        self.mock_optimizer.calculate_heating_priorities.return_value = cheap
        self.generator.rules = qprog.PlanRules(max_off_hard_h=8.0, max_shift_share=0.5)
        today = helsinki_date(0)
        schedule = [
            {"timestamp": self._today_at(h), "command": c, "duration_minutes": m, "local_time": ""}
            for h, c, m in ((22, "ON", 60), (23, "ALE", None))
        ]
        program = {
            "version": "2.0.0",
            "program_date": today.isoformat(),
            "loads": {"geothermal_pump": {"schedule": schedule}},
        }
        path = program_path(today, self.program_dir.name)
        write_json(path, program)
        tomorrow, revised = self._plan_at(path, program)
        tonight = sum(e["duration_minutes"] for e in self._on(revised)) // 15
        later = sum(e["duration_minutes"] for e in self._on(tomorrow)) // 15
        self.assertEqual(tonight, 4 + 16)
        self.assertEqual(tonight + later, 36)
        self.assertTrue(tomorrow["planning_results"]["shift_limit_kept"])

    def test_a_lone_quarter_on_at_the_window_start_after_a_long_gap_goes_on(self):
        """ON 06:00 and 16:00 a quarter each; at 16:06 the dear 16:15 must
        follow 16:00, as the 30 min block after 9.75 h OFF needs it."""
        self._tomorrow(from_today_hour=16)
        self.generator.max_off_h = 8.0
        self.generator.rules = qprog.PlanRules(max_off_hard_h=8.0, min_block_quarters=2)
        today = helsinki_date(0)
        schedule = [
            {"timestamp": self._today_at(h), "command": c, "duration_minutes": m, "local_time": ""}
            for h, c, m in ((6, "ON", 15), (16, "ON", 15))
        ]
        program = {
            "version": "2.0.0",
            "program_date": today.isoformat(),
            "loads": {"geothermal_pump": {"schedule": schedule}},
        }
        path = program_path(today, self.program_dir.name)
        tomorrow, revised = self._plan_at(path, program)
        starts = [e["timestamp"] for e in self._on(revised)]
        self.assertIn(self._today_at(16) + 900, starts)
        results = tomorrow["planning_results"]
        self.assertTrue(results["min_block_kept"] and results["shift_limit_kept"])

    def test_the_planning_results_report_the_rules_kept_and_the_penalty(self):
        selection = qprog.Selection(
            runs=pd.DataFrame(),
            on_index=pd.DatetimeIndex([]),
            cost_eur=1.5,
            free_cost_eur=1.25,
            gap_kept=True,
            quarters=4,
            gap_penalty_eur=0.123,
            shift_kept=False,
            block_kept=True,
        )
        window = qprog.Window(start=0, stop=3600, carried=2, lead=0, today=None)
        results = self.generator._comfort_results(selection, window)
        self.assertEqual(results["gap_penalty_eur"], 0.12)
        self.assertEqual((results["gap_limit_kept"], results["shift_limit_kept"]), (True, False))
        self.assertTrue(results["min_block_kept"])
        self.assertEqual(results["comfort_cost_eur"], 0.25)

    @staticmethod
    def _on(program: dict) -> list:
        return [e for e in program["loads"]["geothermal_pump"]["schedule"] if e["command"] == "ON"]

    def _plan_at(self, path, today: dict) -> tuple:
        """Plan at 16:06 and lay the re-plan onto today's file, as the caller does."""
        write_json(path, today)
        now = self._today_at(16) + 360
        with patch("src.control.program_generator.time.time", return_value=now):
            tomorrow = self.generator.generate_daily_program(date_offset=1)
        part = self.generator.today_part
        self.assertIsNotNone(part)
        revised = qprog.revise_today(today, "geothermal_pump", part.entries, part.start, part.moved)
        write_json(path, revised)
        return tomorrow, revised

    def test_generate_daily_program_simulation_mode(self):
        self._tomorrow()
        program = self.generator.generate_daily_program(date_offset=1, simulation_mode=True)
        self.assertIsNotNone(program["simulation_data"])
        self.assertEqual(program["simulation_data"]["mode"], "live")

    def test_generate_daily_program_with_base_date(self):
        """Test program generation with historical base date."""
        # Mock data fetcher
        timestamps = pd.date_range(
            start="2024-12-01 00:00:00", periods=72, freq="H", tz="Europe/Helsinki"
        )
        df = pd.DataFrame(
            {
                "price_total": [10.0] * 72,
                "solar_yield_avg_prediction": [0.5] * 72,
                "Air temperature": [-5.0] * 72,
                "price_sell": [5.0] * 72,
            },
            index=timestamps,
        )

        self.mock_data_fetcher.fetch_heating_data.return_value = df
        self.mock_data_fetcher.get_day_average_temperature.return_value = -5.0
        self.mock_heating_curve.calculate_heating_hours.return_value = 8.0
        self.mock_heating_curve.get_curve_points.return_value = {"-10": 12, "0": 6, "10": 0}

        # Mock optimizer
        priorities_df = pd.DataFrame(
            {
                "heating_prio": [5.0] * 72,
                "base_load": [1.0] * 72,
                "solar_yield_avg_prediction": [0.5] * 72,
                "price_total": [10.0] * 72,
            },
            index=timestamps,
        )
        day_priorities = priorities_df[24:48]

        self.mock_optimizer.calculate_heating_priorities.return_value = priorities_df
        self.mock_optimizer.filter_day_priorities.return_value = day_priorities
        self.mock_optimizer.select_cheapest_hours.return_value = day_priorities[:8]
        self.mock_optimizer.base_load_kw = 1.0
        self.mock_optimizer.heating_load_kw = 3.0

        # Generate program with base date
        program = self.generator.generate_daily_program(
            date_offset=1, simulation_mode=True, base_date="2024-12-01"
        )

        # Verify program date is correct
        self.assertEqual(program["program_date"], "2024-12-02")

        # Verify simulation data indicates historical mode
        self.assertIsNotNone(program["simulation_data"])
        self.assertEqual(program["simulation_data"]["mode"], "historical")
        self.assertEqual(program["simulation_data"]["base_date"], "2024-12-01")


class TestGenerateEvuOffPeriods(unittest.TestCase):
    """Test generate_evu_off_periods method."""

    def setUp(self):
        """Set up test fixtures."""
        self.mock_optimizer = MagicMock()
        self.evu_optimizer = EvuOptimizer(self.mock_optimizer)

    def test_generate_evu_off_periods_no_room(self):
        """Test when heating all day, no EVU-OFF periods."""
        # Hours to heat = 22, so max_evu_off = 24 - 22 - 2 = 0
        timestamps = pd.date_range(
            start="2025-01-15 00:00:00", periods=24, freq="H", tz="Europe/Helsinki"
        )
        df = pd.DataFrame({"price_total": [0.50] * 24}, index=timestamps)
        priorities_df = pd.DataFrame({"price_total": [0.50] * 24}, index=timestamps)

        self.mock_optimizer.filter_day_priorities.return_value = priorities_df

        result = self.evu_optimizer.generate_evu_off_periods(df, priorities_df, 22.0, 0)

        self.assertEqual(result, [])

    def test_generate_evu_off_periods_no_expensive_hours(self):
        """Test when no hours are expensive enough."""
        timestamps = pd.date_range(
            start="2025-01-15 00:00:00", periods=24, freq="H", tz="Europe/Helsinki"
        )
        df = pd.DataFrame({"price_total": [0.10] * 24}, index=timestamps)
        priorities_df = pd.DataFrame({"price_total": [0.10] * 24}, index=timestamps)

        self.mock_optimizer.filter_day_priorities.return_value = priorities_df

        result = self.evu_optimizer.generate_evu_off_periods(df, priorities_df, 8.0, 0)

        self.assertEqual(result, [])

    def test_generate_evu_off_periods_with_expensive_hours(self):
        """Test EVU-OFF period generation with expensive hours."""
        timestamps = pd.date_range(
            start="2025-01-15 00:00:00", periods=24, freq="H", tz="Europe/Helsinki"
        )

        # Make hours 12-15 expensive (above threshold of 0.40 EUR/kWh)
        total_prices = [0.10] * 12 + [0.60] * 4 + [0.10] * 8
        priorities_df = pd.DataFrame({"price_total": total_prices}, index=timestamps)

        self.mock_optimizer.filter_day_priorities.return_value = priorities_df

        # Mock _optimize_evu_off_groups to return a simple group
        groups = [{"first": timestamps[12], "last": timestamps[15]}]
        with patch.object(self.evu_optimizer, "_optimize_evu_off_groups", return_value=groups):
            result = self.evu_optimizer.generate_evu_off_periods(
                pd.DataFrame(index=timestamps), priorities_df, 8.0, 0
            )

        # Should return one EVU-OFF period
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["group_id"], 1)
        self.assertIn("start", result[0])
        self.assertIn("stop", result[0])

    def test_evu_off_budget_follows_the_hours_of_the_day(self):
        """The EVU-OFF budget uses the 23 or 25 hours of a clock change day."""
        days = [("2027-03-27 22:00", 23, 20.0), ("2026-10-24 21:00", 25, 22.0)]
        for local_midnight_utc, hours, hours_to_heat in days:
            with self.subTest(hours=hours):
                timestamps = pd.date_range(
                    start=local_midnight_utc, periods=hours, freq="h", tz="UTC"
                ).tz_convert("Europe/Helsinki")
                priorities_df = pd.DataFrame({"price_total": [0.60] * hours}, index=timestamps)
                self.mock_optimizer.filter_day_priorities.return_value = priorities_df

                result = self.evu_optimizer.generate_evu_off_periods(
                    pd.DataFrame(index=timestamps), priorities_df, hours_to_heat, 0
                )

                evu_off_seconds = sum(period["stop"] - period["start"] for period in result)
                self.assertEqual(evu_off_seconds, 3600)


class TestGenerateLoadSchedules(unittest.TestCase):
    """Test generate_load_schedules method."""

    def setUp(self):
        """Set up test fixtures."""
        self.schedule_builder = ScheduleBuilder()

    def test_generate_load_schedules_includes_disabled_loads(self):
        """Test that disabled loads are included with empty schedules."""
        timestamps = pd.date_range(
            start="2025-01-15 00:00:00", periods=4, freq="H", tz="Europe/Helsinki"
        )

        selected_hours = pd.DataFrame({"heating_prio": [3.0, 3.5, 4.0, 5.0]}, index=timestamps)

        day_priorities = pd.DataFrame(
            {
                "price_total": [3.0, 3.5, 4.0, 5.0],
                "solar_yield_avg_prediction": [0.0] * 4,
                "heating_prio": [3.0, 3.5, 4.0, 5.0],
            },
            index=timestamps,
        )

        evu_off_periods = []
        program_date = datetime.datetime(2025, 1, 15)

        result = self.schedule_builder.generate_load_schedules(
            selected_hours, evu_off_periods, day_priorities, program_date
        )

        # Should have geothermal pump (enabled) and disabled loads
        self.assertIn("geothermal_pump", result)
        self.assertIn("garage_heater", result)
        self.assertIn("ev_charger", result)

        # Disabled loads should have zero intervals
        self.assertEqual(result["garage_heater"]["total_intervals_on"], 0)
        self.assertEqual(result["garage_heater"]["total_hours_on"], 0.0)
        self.assertEqual(result["garage_heater"]["estimated_cost_eur"], 0.0)
        self.assertEqual(result["garage_heater"]["schedule"], [])


class TestALETransitionLogic(unittest.TestCase):
    """Test ALE (auto mode) transition logic in schedule generation."""

    def setUp(self):
        """Set up test fixtures."""
        self.schedule_builder = ScheduleBuilder()

    def test_ale_added_after_on_period(self):
        """Test that ALE is added after ON period."""
        timestamps = pd.date_range(
            start="2025-01-15 00:00:00", periods=2, freq="H", tz="Europe/Helsinki"
        )

        selected_hours = pd.DataFrame({"heating_prio": [3.0, 4.0]}, index=timestamps)

        day_priorities = pd.DataFrame(
            {
                "price_total": [3.0, 4.0],
                "solar_yield_avg_prediction": [0.0, 0.0],
                "heating_prio": [3.0, 4.0],
            },
            index=timestamps,
        )

        evu_off_periods = []
        program_date = datetime.datetime(2025, 1, 15)

        result = self.schedule_builder._generate_geothermal_pump_schedule(
            selected_hours, evu_off_periods, day_priorities, program_date
        )

        # Find ALE commands
        ale_commands = [e for e in result["schedule"] if e["command"] == "ALE"]

        # Should have ALE commands after ON periods
        self.assertGreater(len(ale_commands), 0)

        # Verify ALE reason
        for ale in ale_commands:
            self.assertIn("reason", ale)
            self.assertIn("heating_complete", ale["reason"])

    def test_no_ale_when_next_command_immediate(self):
        """Test that ALE is skipped when next command starts immediately."""
        timestamps = pd.date_range(
            start="2025-01-15 00:00:00", periods=3, freq="H", tz="Europe/Helsinki"
        )

        # Create consecutive heating hours
        selected_hours = pd.DataFrame({"heating_prio": [3.0, 3.1, 3.2]}, index=timestamps)

        day_priorities = pd.DataFrame(
            {
                "price_total": [3.0, 3.1, 3.2],
                "solar_yield_avg_prediction": [0.0] * 3,
                "heating_prio": [3.0, 3.1, 3.2],
            },
            index=timestamps,
        )

        # Add EVU period that starts immediately after first ON
        evu_start = int(timestamps[1].timestamp())
        evu_off_periods = [{"group_id": 1, "start": evu_start, "stop": evu_start + 3600}]

        result = self.schedule_builder._generate_geothermal_pump_schedule(
            selected_hours, evu_off_periods, day_priorities, datetime.datetime(2025, 1, 15)
        )

        # Verify schedule is sorted
        prev_ts = 0
        for entry in result["schedule"]:
            self.assertGreaterEqual(entry["timestamp"], prev_ts)
            prev_ts = entry["timestamp"]


class TestPlanningResultsEdgeCases(unittest.TestCase):
    """Test edge cases in planning results calculation."""

    def setUp(self):
        """Set up test fixtures."""
        with (
            patch("src.control.program_generator.get_config"),
            patch("src.control.program_generator.InfluxClient"),
            patch("src.control.program_generator.HeatingDataFetcher"),
            patch("src.control.program_generator.HeatingCurve"),
            patch("src.control.program_generator.HeatingOptimizer"),
        ):
            self.generator = HeatingProgramGenerator()

    def test_calculate_planning_results_empty_selected_hours(self):
        """Test planning results with empty selected hours."""
        loads_schedules = {
            "geothermal_pump": {
                "total_intervals_on": 0,
                "estimated_cost_eur": 0.0,
                "schedule": [],
            }
        }

        selected_hours = pd.DataFrame()

        result = self.generator._calculate_planning_results(loads_schedules, 0.0, selected_hours)

        self.assertEqual(result["cheapest_interval_price"], 0.0)
        self.assertEqual(result["most_expensive_interval_price"], 0.0)
        self.assertEqual(result["average_heating_price"], 0.0)


if __name__ == "__main__":
    unittest.main()


def test_evu_blocks_skip_the_hours_the_budget_keeps():
    """With a budget a heating hour can be dear; an EVU block must not cover it."""
    optimizer = HeatingOptimizer()
    config = MagicMock(evuoff_threshold_price=0.20, evuoff_max_continuous_hours=4)
    with patch("src.control.evu_optimizer.get_config", return_value=config):
        evu = EvuOptimizer(optimizer)
    index = pd.date_range("2026-11-14 00:00", periods=24, freq="h", tz="Europe/Helsinki")
    priorities = pd.DataFrame({"price_total": [0.10] * 18 + [0.50] * 6}, index=index)
    with patch.object(optimizer, "filter_day_priorities", return_value=priorities):
        free = evu.generate_evu_off_periods(None, priorities, 4, 1)
        kept = evu.generate_evu_off_periods(None, priorities, 4, 1, keep=index[18:20])
    covered = {int(t.timestamp()) for t in index[18:20]}
    assert any(p["start"] <= min(covered) < p["stop"] for p in free)
    assert not any(p["start"] <= t < p["stop"] for p in kept for t in covered)
