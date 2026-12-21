"""Unit tests for 15-minute analytics aggregation."""

import datetime
from unittest.mock import MagicMock

import pytest
import pytz

from src.aggregation.analytics_15min import Analytics15MinAggregator
from src.common.config import get_config
from src.common.influx_client import InfluxClient


@pytest.fixture
def mock_influx_client():
    """Create a mock InfluxDB client."""
    client = MagicMock(spec=InfluxClient)
    client.query_api = MagicMock()
    client.write_api = MagicMock()
    client.write_point = MagicMock(return_value=True)
    return client


@pytest.fixture
def config():
    """Get configuration."""
    return get_config()


@pytest.fixture
def aggregator(mock_influx_client, config):
    """Create an Analytics15MinAggregator instance."""
    return Analytics15MinAggregator(mock_influx_client, config)


@pytest.fixture
def sample_emeters_5min_data():
    """Sample emeters_5min data for testing (3 data points = 15 minutes)."""
    base_time = datetime.datetime(2026, 1, 8, 10, 0, 0, tzinfo=pytz.UTC)
    return [
        {
            "time": base_time + datetime.timedelta(minutes=i * 5),
            "solar_yield_avg": 1000.0 + i * 100,  # W
            "solar_yield_diff": 83.33,  # Wh per 5 min
            "consumption_avg": 1500.0,  # W
            "consumption_diff": 125.0,  # Wh per 5 min
            "emeter_avg": 500.0,  # W
            "emeter_diff": 41.67,  # Wh per 5 min
            "battery_charge_avg": 0.0,
            "battery_charge_diff": 0.0,
            "battery_discharge_avg": 0.0,
            "battery_discharge_diff": 0.0,
            "Battery_SoC": 65.0 + i,
            "energy_import_avg": 500.0,  # W
            "energy_export_avg": 0.0,
        }
        for i in range(3)
    ]


@pytest.fixture
def sample_spotprice():
    """Sample spot price data."""
    return {"price_total": 0.055, "price_sell": 0.03}


@pytest.fixture
def sample_spot_quarters(sample_spotprice, time_window):
    """The bill period of the window, at its hour's price."""
    start, stop = time_window
    return [{"start": start, "stop": stop, "price_withtax": None, **sample_spotprice}]


@pytest.fixture
def sample_weather():
    """Sample weather data."""
    return {
        "air_temperature": -2.5,
        "cloud_cover": 75.0,
        "solar_radiation": 50.0,
        "wind_speed": 3.5,
    }


@pytest.fixture
def sample_temperatures():
    """Sample temperature data."""
    return {"PaaMH": 45.0, "Ulkolampo": -2.0, "PalMH": 35.0}


@pytest.fixture
def sample_humidities():
    """Sample humidity data (already prefixed with hum_)."""
    return {"hum_Hilla": 45.0, "hum_Niila": 42.0}


@pytest.fixture
def time_window():
    """Create a test time window."""
    window_start = datetime.datetime(2026, 1, 8, 10, 0, 0, tzinfo=pytz.UTC)
    window_end = datetime.datetime(2026, 1, 8, 10, 15, 0, tzinfo=pytz.UTC)
    return window_start, window_end


class TestAnalytics15MinAggregator:
    """Test the Analytics15MinAggregator class."""

    def test_initialization(self, aggregator, mock_influx_client, config):
        """Test that aggregator is initialized correctly."""
        assert aggregator.influx == mock_influx_client
        assert aggregator.config == config
        assert aggregator.INTERVAL_SECONDS == 900

    def test_validate_data_with_emeters(self, aggregator, sample_emeters_5min_data):
        """Test validation with emeters data."""
        raw_data = {
            "emeters": sample_emeters_5min_data,
            "spotprice": None,
            "weather": None,
            "temperatures": None,
        }
        assert aggregator.validate_data(raw_data) is True

    def test_validate_data_no_emeters(self, aggregator):
        """Test validation with no emeters data."""
        raw_data = {"emeters": [], "spotprice": None, "weather": None, "temperatures": None}
        assert aggregator.validate_data(raw_data) is False

    def test_calculate_energy_metrics(self, aggregator, sample_emeters_5min_data):
        """Test energy metrics calculation."""
        metrics = aggregator._calculate_energy_metrics(sample_emeters_5min_data)

        assert "solar_yield_avg" in metrics
        assert "consumption_avg" in metrics
        assert "solar_yield_sum" in metrics
        assert "consumption_sum" in metrics
        assert "Battery_SoC" in metrics

        # Check averaged power: (1000 + 1100 + 1200) / 3 = 1100 W
        assert metrics["solar_yield_avg"] == pytest.approx(1100.0, rel=0.01)

        # Check summed energy: 3 x 83.33 Wh = 250 Wh
        assert metrics["solar_yield_sum"] == pytest.approx(249.99, rel=0.01)

        # Check consumption: 3 x 125 = 375 Wh
        assert metrics["consumption_sum"] == pytest.approx(375.0, rel=0.01)

        # Check battery SoC is last value
        assert metrics["Battery_SoC"] == 67.0

        # Check import/export averages
        assert metrics["energy_import_avg"] == pytest.approx(500.0, rel=0.01)
        assert metrics["energy_export_avg"] == pytest.approx(0.0, abs=0.01)

    def test_calculate_energy_metrics_import_export_varying(self, aggregator):
        """Test energy_import_avg and energy_export_avg with varying values."""
        base_time = datetime.datetime(2026, 1, 8, 10, 0, 0, tzinfo=pytz.UTC)
        emeters_data = [
            {
                "time": base_time + datetime.timedelta(minutes=i * 5),
                "solar_yield_avg": 1000.0,
                "solar_yield_diff": 83.33,
                "consumption_avg": 1500.0,
                "consumption_diff": 125.0,
                "emeter_avg": 500.0,
                "emeter_diff": 41.67,
                "battery_charge_avg": 0.0,
                "battery_charge_diff": 0.0,
                "battery_discharge_avg": 0.0,
                "battery_discharge_diff": 0.0,
                "Battery_SoC": 50.0,
                "energy_import_avg": import_val,
                "energy_export_avg": export_val,
            }
            for i, (import_val, export_val) in enumerate(
                [(300.0, 0.0), (600.0, 100.0), (900.0, 200.0)]
            )
        ]

        metrics = aggregator._calculate_energy_metrics(emeters_data)

        # (300 + 600 + 900) / 3 = 600
        assert metrics["energy_import_avg"] == pytest.approx(600.0, rel=0.01)
        # (0 + 100 + 200) / 3 = 100
        assert metrics["energy_export_avg"] == pytest.approx(100.0, rel=0.01)

    def test_calculate_energy_metrics_import_export_with_none(self, aggregator):
        """Test energy_import_avg/energy_export_avg when some values are None."""
        base_time = datetime.datetime(2026, 1, 8, 10, 0, 0, tzinfo=pytz.UTC)
        emeters_data = [
            {
                "time": base_time + datetime.timedelta(minutes=i * 5),
                "solar_yield_avg": 1000.0,
                "solar_yield_diff": 83.33,
                "consumption_avg": 1500.0,
                "consumption_diff": 125.0,
                "emeter_avg": 500.0,
                "emeter_diff": 41.67,
                "battery_charge_avg": 0.0,
                "battery_charge_diff": 0.0,
                "battery_discharge_avg": 0.0,
                "battery_discharge_diff": 0.0,
                "Battery_SoC": 50.0,
                "energy_import_avg": import_val,
                "energy_export_avg": export_val,
            }
            for i, (import_val, export_val) in enumerate(
                [(400.0, None), (None, 200.0), (800.0, 100.0)]
            )
        ]

        metrics = aggregator._calculate_energy_metrics(emeters_data)

        # safe_mean skips None: (400 + 800) / 2 = 600
        assert metrics["energy_import_avg"] == pytest.approx(600.0, rel=0.01)
        # safe_mean skips None: (200 + 100) / 2 = 150
        assert metrics["energy_export_avg"] == pytest.approx(150.0, rel=0.01)

    def test_calculate_energy_metrics_export_sum_with_varying_export(self, aggregator):
        """Test export_sum calculation converts W to Wh correctly."""
        base_time = datetime.datetime(2026, 1, 8, 10, 0, 0, tzinfo=pytz.UTC)
        emeters_data = [
            {
                "time": base_time + datetime.timedelta(minutes=i * 5),
                "solar_yield_avg": 2000.0,
                "solar_yield_diff": 166.67,
                "consumption_avg": 500.0,
                "consumption_diff": 41.67,
                "emeter_avg": -1500.0,
                "emeter_diff": -125.0,
                "battery_charge_avg": 0.0,
                "battery_charge_diff": 0.0,
                "battery_discharge_avg": 0.0,
                "battery_discharge_diff": 0.0,
                "Battery_SoC": 80.0,
                "energy_import_avg": 0.0,
                "energy_export_avg": export_val,
            }
            for i, export_val in enumerate([600.0, 1200.0, 900.0])
        ]

        metrics = aggregator._calculate_energy_metrics(emeters_data)

        # export_sum: each value * (5/60) then summed
        # 600*(5/60) + 1200*(5/60) + 900*(5/60) = 50 + 100 + 75 = 225 Wh
        assert metrics["export_sum"] == pytest.approx(225.0, rel=0.01)
        # energy_export_avg: (600+1200+900)/3 = 900
        assert metrics["energy_export_avg"] == pytest.approx(900.0, rel=0.01)

    def test_calculate_cost_allocation(self, aggregator, sample_spotprice):
        """Test cost allocation calculation."""
        metrics = {
            "solar_yield_sum": 250.0,  # Wh
            "consumption_sum": 375.0,
            "battery_charge_sum": 0.0,
            "battery_discharge_sum": 0.0,
            "export_sum": 0.0,
        }

        cost_metrics = aggregator._calculate_cost_allocation(metrics, sample_spotprice)

        assert "solar_to_consumption" in cost_metrics
        assert "solar_direct_value" in cost_metrics
        assert "grid_import_cost" in cost_metrics

        # Solar to consumption: min(250, 375) = 250 Wh
        assert cost_metrics["solar_to_consumption"] == pytest.approx(250.0, rel=0.01)

        # Solar direct value: (250 / 1000) * (5.5 / 100) = 0.01375 EUR
        assert cost_metrics["solar_direct_value"] == pytest.approx(0.01375, rel=0.01)

    def test_calculate_cost_allocation_with_export(self, aggregator, sample_spotprice):
        """Test cost allocation with solar export."""
        metrics = {
            "solar_yield_sum": 600.0,  # Wh
            "consumption_sum": 150.0,
            "battery_charge_sum": 0.0,
            "battery_discharge_sum": 0.0,
            "export_sum": 450.0,
        }

        cost_metrics = aggregator._calculate_cost_allocation(metrics, sample_spotprice)

        # Solar to consumption: min(600, 150) = 150 Wh
        assert cost_metrics["solar_to_consumption"] == pytest.approx(150.0, rel=0.01)

        # Solar to export: 600 - 150 - 0 = 450 Wh
        assert cost_metrics["solar_to_export"] == pytest.approx(450.0, rel=0.01)

        # Solar export revenue: (450 / 1000) * (3.0 / 100) = 0.0135 EUR
        assert cost_metrics["solar_export_revenue"] == pytest.approx(0.0135, rel=0.01)

    def test_calculate_self_consumption(self, aggregator):
        """Test self-consumption ratio calculation."""
        metrics = {
            "solar_yield_sum": 250.0,
            "battery_charge_sum": 0.0,
            "export_sum": 50.0,
            "solar_to_consumption": 200.0,
        }

        self_consumption_metrics = aggregator._calculate_self_consumption(metrics)

        assert "solar_direct_sum" in self_consumption_metrics
        assert "self_consumption_ratio" in self_consumption_metrics

        # Solar direct = solar_to_consumption = 200 Wh
        assert self_consumption_metrics["solar_direct_sum"] == pytest.approx(200.0, rel=0.01)

        # Self-consumption ratio = 200 / 250 * 100 = 80%
        assert self_consumption_metrics["self_consumption_ratio"] == pytest.approx(80.0, rel=0.01)

    def test_calculate_self_consumption_no_solar(self, aggregator):
        """Test self-consumption ratio when there's no solar production."""
        metrics = {"solar_yield_sum": 0.0, "battery_charge_sum": 0.0, "export_sum": 0.0}

        self_consumption_metrics = aggregator._calculate_self_consumption(metrics)

        assert self_consumption_metrics["solar_direct_sum"] == 0.0
        assert self_consumption_metrics["self_consumption_ratio"] == 0.0

    def test_add_weather_and_temperature_fields(
        self, aggregator, sample_weather, sample_temperatures
    ):
        """Test adding weather and temperature fields to metrics."""
        metrics = {}

        aggregator._add_weather_and_temperature_fields(metrics, sample_weather, sample_temperatures)

        # Check weather fields
        assert metrics["air_temperature"] == -2.5
        assert metrics["cloud_cover"] == 75.0
        assert metrics["solar_radiation"] == 50.0
        assert metrics["wind_speed"] == 3.5

        # Check temperature fields
        assert metrics["PaaMH"] == 45.0
        assert metrics["Ulkolampo"] == -2.0
        assert metrics["PalMH"] == 35.0

    def test_add_weather_and_temperature_fields_no_data(self, aggregator):
        """Test adding weather and temperature fields when data is None."""
        metrics = {}

        aggregator._add_weather_and_temperature_fields(metrics, None, None)

        # Should not add any fields
        assert "air_temperature" not in metrics
        assert "PaaMH" not in metrics

    def test_calculate_metrics(
        self,
        aggregator,
        sample_emeters_5min_data,
        sample_spot_quarters,
        sample_weather,
        sample_temperatures,
        sample_humidities,
        time_window,
    ):
        """Test full metrics calculation."""
        window_start, window_end = time_window
        raw_data = {
            "emeters": sample_emeters_5min_data,
            "spotprice": sample_spot_quarters,
            "weather": sample_weather,
            "temperatures": sample_temperatures,
            "humidities": sample_humidities,
            "air_quality": {"aq_outdoor_pm25_max": 40.0, "aq_office_co2": 550.0},
        }

        metrics = aggregator.calculate_metrics(raw_data, window_start, window_end)

        assert metrics is not None

        # Energy metrics
        assert "solar_yield_avg" in metrics
        assert "consumption_avg" in metrics

        # Cost metrics
        assert "price_total" in metrics
        assert "solar_direct_value" in metrics

        # Self-consumption
        assert "self_consumption_ratio" in metrics

        # Weather and temperature
        assert "air_temperature" in metrics
        assert "PaaMH" in metrics

        # Humidity
        assert metrics["hum_Hilla"] == 45.0
        assert metrics["hum_Niila"] == 42.0

        # Air quality
        assert metrics["aq_outdoor_pm25_max"] == 40.0
        assert metrics["aq_office_co2"] == 550.0

    def test_calculate_metrics_emeters_only(
        self, aggregator, sample_emeters_5min_data, time_window
    ):
        """Test metrics calculation with only emeters data."""
        window_start, window_end = time_window
        raw_data = {
            "emeters": sample_emeters_5min_data,
            "spotprice": None,
            "weather": None,
            "temperatures": None,
            "humidities": None,
        }

        metrics = aggregator.calculate_metrics(raw_data, window_start, window_end)

        assert metrics is not None

        # Energy metrics
        assert "solar_yield_avg" in metrics
        assert "consumption_avg" in metrics

        # No cost metrics without spotprice
        assert "price_total" not in metrics
        assert "solar_direct_value" not in metrics

        # No weather/temperature/humidity/air quality data
        assert "air_temperature" not in metrics
        assert not [name for name in metrics if name.startswith("aq_")]
        assert "PaaMH" not in metrics

    def test_full_aggregation_pipeline(
        self,
        aggregator,
        sample_emeters_5min_data,
        sample_spot_quarters,
        sample_weather,
        sample_temperatures,
        sample_humidities,
        time_window,
    ):
        """Test the full aggregation pipeline."""
        window_start, window_end = time_window

        # Mock the fetch methods to return our sample data
        aggregator._fetch_emeters_5min_data = MagicMock(return_value=sample_emeters_5min_data)
        aggregator._fetch_spotprice_data = MagicMock(return_value=sample_spot_quarters)
        aggregator._fetch_weather_data = MagicMock(return_value=sample_weather)
        aggregator._fetch_temperatures_data = MagicMock(return_value=sample_temperatures)
        aggregator._fetch_humidities_data = MagicMock(return_value=sample_humidities)

        # Mock the write to avoid config errors
        aggregator.write_results = MagicMock(return_value=True)

        # Run aggregation
        metrics = aggregator.aggregate_window(window_start, window_end, write_to_influx=True)

        assert metrics is not None
        assert "solar_yield_avg" in metrics
        assert "consumption_avg" in metrics
        assert "self_consumption_ratio" in metrics

        # Verify write was called
        aggregator.write_results.assert_called_once()
