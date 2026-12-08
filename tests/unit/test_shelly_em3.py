"""Unit tests for Shelly EM3 data collection."""

import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.data_collection import shelly_em3
from src.data_collection.shelly_em3 import (
    collect_shelly_em3_data,
    fetch_shelly_em3_status,
    process_relay_state,
    process_shelly_em3_data,
    write_relay_state_to_influx,
    write_shelly_em3_to_influx,
)


class TestShellyEM3DataCollection(unittest.TestCase):
    """Test cases for Shelly EM3 data collection functions."""

    def setUp(self):
        """Set up test fixtures."""
        # Sample Shelly EM3 status response
        self.sample_status = {
            "wifi_sta": {
                "connected": True,
                "ssid": "TestNetwork",
                "ip": "192.168.1.5",
                "rssi": -45,
            },
            "cloud": {"enabled": True, "connected": True},
            "mqtt": {"connected": False},
            "time": "16:20",
            "unixtime": 1731503820,
            "serial": 1234,
            "has_update": False,
            "mac": "AABBCCDDEEFF",
            "relays": [{"ison": False}],
            "emeters": [
                {
                    "power": 125.5,
                    "current": 0.55,
                    "voltage": 228.3,
                    "pf": 0.95,
                    "total": 15234.5,
                    "total_returned": 1234.2,
                },
                {
                    "power": 230.8,
                    "current": 1.01,
                    "voltage": 229.1,
                    "pf": 0.98,
                    "total": 18456.3,
                    "total_returned": 2345.6,
                },
                {
                    "power": 189.3,
                    "current": 0.83,
                    "voltage": 227.9,
                    "pf": 0.96,
                    "total": 16789.1,
                    "total_returned": 1789.4,
                },
            ],
            "fs_mounted": True,
            "update": {"status": "idle", "has_update": False},
        }

    def test_process_shelly_em3_data_structure(self):
        """Test that process_shelly_em3_data returns correct field structure."""
        fields = process_shelly_em3_data(self.sample_status)

        # Check all expected per-phase fields
        for phase in [1, 2, 3]:
            self.assertIn(f"phase{phase}_power", fields)
            self.assertIn(f"phase{phase}_current", fields)
            self.assertIn(f"phase{phase}_voltage", fields)
            self.assertIn(f"phase{phase}_pf", fields)
            self.assertIn(f"phase{phase}_total", fields)
            self.assertIn(f"phase{phase}_total_returned", fields)
            self.assertIn(f"phase{phase}_net_total", fields)

        # Check aggregate fields
        self.assertIn("total_power", fields)
        self.assertIn("total_energy", fields)
        self.assertIn("total_energy_returned", fields)
        self.assertIn("net_total_energy", fields)

        # Total of 25 fields (7 per phase * 3 phases + 4 aggregate)
        self.assertEqual(len(fields), 25)

    def test_process_shelly_em3_data_values(self):
        """Test that process_shelly_em3_data calculates values correctly."""
        fields = process_shelly_em3_data(self.sample_status)

        # Check phase 1 values
        self.assertEqual(fields["phase1_power"], 125.5)
        self.assertEqual(fields["phase1_current"], 0.55)
        self.assertEqual(fields["phase1_voltage"], 228.3)
        self.assertEqual(fields["phase1_pf"], 0.95)
        self.assertEqual(fields["phase1_total"], 15234.5)
        self.assertEqual(fields["phase1_total_returned"], 1234.2)
        self.assertAlmostEqual(fields["phase1_net_total"], 14000.3, places=1)

        # Check phase 2 values
        self.assertEqual(fields["phase2_power"], 230.8)
        self.assertEqual(fields["phase2_current"], 1.01)
        self.assertEqual(fields["phase2_voltage"], 229.1)

        # Check phase 3 values
        self.assertEqual(fields["phase3_power"], 189.3)
        self.assertEqual(fields["phase3_current"], 0.83)

        # Check aggregate values
        self.assertAlmostEqual(fields["total_power"], 545.6, places=1)
        self.assertAlmostEqual(fields["total_energy"], 50479.9, places=1)
        self.assertAlmostEqual(fields["total_energy_returned"], 5369.2, places=1)
        self.assertAlmostEqual(fields["net_total_energy"], 45110.7, places=1)

    def test_process_shelly_em3_data_missing_emeters(self):
        """Test that process_shelly_em3_data raises error with invalid data."""
        # Test with missing emeters
        invalid_status = {"wifi_sta": {"connected": True}}
        with self.assertRaises(ValueError) as context:
            process_shelly_em3_data(invalid_status)
        self.assertIn("expected 3 emeters", str(context.exception))

        # Test with wrong number of emeters
        invalid_status = {"emeters": [{"power": 100}, {"power": 200}]}
        with self.assertRaises(ValueError) as context:
            process_shelly_em3_data(invalid_status)
        self.assertIn("expected 3 emeters, got 2", str(context.exception))

    def test_process_shelly_em3_data_missing_fields(self):
        """Test that process_shelly_em3_data handles missing fields gracefully."""
        # Create status with missing power field
        status_missing_fields = {
            "emeters": [
                {
                    "current": 0.5,
                    "voltage": 230.0,
                    "pf": 0.95,
                    "total": 1000.0,
                    "total_returned": 100.0,
                },
                {
                    "current": 0.6,
                    "voltage": 231.0,
                    "pf": 0.96,
                    "total": 2000.0,
                    "total_returned": 200.0,
                },
                {
                    "current": 0.7,
                    "voltage": 229.0,
                    "pf": 0.94,
                    "total": 3000.0,
                    "total_returned": 300.0,
                },
            ]
        }

        fields = process_shelly_em3_data(status_missing_fields)

        # Should default to 0.0 for missing power
        self.assertEqual(fields["phase1_power"], 0.0)
        self.assertEqual(fields["phase2_power"], 0.0)
        self.assertEqual(fields["phase3_power"], 0.0)
        self.assertEqual(fields["total_power"], 0.0)

        # Other fields should still be present
        self.assertEqual(fields["phase1_current"], 0.5)
        self.assertEqual(fields["phase1_voltage"], 230.0)

    def test_process_shelly_em3_data_zero_values(self):
        """Test that process_shelly_em3_data handles zero values correctly."""
        status_zeros = {
            "emeters": [
                {
                    "power": 0.0,
                    "current": 0.0,
                    "voltage": 230.0,
                    "pf": 0.0,
                    "total": 0.0,
                    "total_returned": 0.0,
                },
                {
                    "power": 0.0,
                    "current": 0.0,
                    "voltage": 230.0,
                    "pf": 0.0,
                    "total": 0.0,
                    "total_returned": 0.0,
                },
                {
                    "power": 0.0,
                    "current": 0.0,
                    "voltage": 230.0,
                    "pf": 0.0,
                    "total": 0.0,
                    "total_returned": 0.0,
                },
            ]
        }

        fields = process_shelly_em3_data(status_zeros)

        # All power and energy values should be 0.0
        self.assertEqual(fields["total_power"], 0.0)
        self.assertEqual(fields["total_energy"], 0.0)
        self.assertEqual(fields["total_energy_returned"], 0.0)
        self.assertEqual(fields["net_total_energy"], 0.0)

    def test_process_shelly_em3_data_net_calculation(self):
        """Test that net energy is calculated correctly (consumed - returned)."""
        status = {
            "emeters": [
                {
                    "power": 100.0,
                    "current": 0.5,
                    "voltage": 230.0,
                    "pf": 0.95,
                    "total": 1000.0,
                    "total_returned": 200.0,
                },
                {
                    "power": 100.0,
                    "current": 0.5,
                    "voltage": 230.0,
                    "pf": 0.95,
                    "total": 2000.0,
                    "total_returned": 500.0,
                },
                {
                    "power": 100.0,
                    "current": 0.5,
                    "voltage": 230.0,
                    "pf": 0.95,
                    "total": 3000.0,
                    "total_returned": 1000.0,
                },
            ]
        }

        fields = process_shelly_em3_data(status)

        # Net = consumed - returned
        self.assertEqual(fields["phase1_net_total"], 800.0)  # 1000 - 200
        self.assertEqual(fields["phase2_net_total"], 1500.0)  # 2000 - 500
        self.assertEqual(fields["phase3_net_total"], 2000.0)  # 3000 - 1000
        self.assertEqual(fields["net_total_energy"], 4300.0)  # 6000 - 1700

    def test_process_shelly_em3_data_negative_net(self):
        """Test that negative net energy is handled (export scenario)."""
        status = {
            "emeters": [
                {
                    "power": -100.0,
                    "current": 0.5,
                    "voltage": 230.0,
                    "pf": 0.95,
                    "total": 1000.0,
                    "total_returned": 2000.0,
                },
                {
                    "power": -50.0,
                    "current": 0.3,
                    "voltage": 230.0,
                    "pf": 0.95,
                    "total": 500.0,
                    "total_returned": 700.0,
                },
                {
                    "power": -75.0,
                    "current": 0.4,
                    "voltage": 230.0,
                    "pf": 0.95,
                    "total": 800.0,
                    "total_returned": 1200.0,
                },
            ]
        }

        fields = process_shelly_em3_data(status)

        # Net can be negative (exporting more than consuming)
        self.assertEqual(fields["phase1_net_total"], -1000.0)  # 1000 - 2000
        self.assertEqual(fields["phase2_net_total"], -200.0)  # 500 - 700
        self.assertEqual(fields["phase3_net_total"], -400.0)  # 800 - 1200
        self.assertEqual(fields["net_total_energy"], -1600.0)  # 2300 - 3900

    def test_energy_needs_no_relay_state(self):
        """The energy fields do not depend on the relay state."""
        status = dict(self.sample_status)
        del status["relays"]

        fields = process_shelly_em3_data(status)

        self.assertEqual(len(fields), 25)
        self.assertNotIn("relay0_on", fields)

    def test_relay_state_follows_the_device_state(self):
        """relay0_on is 1.0 when relays[0].ison is true and 0.0 when false."""
        on = dict(self.sample_status, relays=[{"ison": True}])
        off = dict(self.sample_status, relays=[{"ison": False}])

        self.assertEqual(process_relay_state(on), {"relay0_on": 1.0})
        self.assertEqual(process_relay_state(off), {"relay0_on": 0.0})

    def test_relay_state_reads_only_relay_0(self):
        status = dict(self.sample_status, relays=[{"ison": False}, {"ison": True}])

        self.assertEqual(process_relay_state(status), {"relay0_on": 0.0})

    def test_relay_state_missing_or_malformed_raises(self):
        """A missing or odd relay state fails loud, with no default."""
        missing = dict(self.sample_status)
        del missing["relays"]
        with self.assertRaises(ValueError):
            process_relay_state(missing)
        for bad in ([], "x", [5], [{}], [{"ison": "yes"}], [{"ison": None}], [{"ison": 1}]):
            with self.assertRaises(ValueError, msg=repr(bad)):
                process_relay_state(dict(self.sample_status, relays=bad))


# Async tests using pytest
@pytest.mark.asyncio
async def test_fetch_shelly_em3_status_success():
    """Test successful fetch of Shelly EM3 status."""
    sample_status = {"emeters": [{"power": 100}] * 3}

    with patch("aiohttp.ClientSession") as mock_session_class:
        # Mock the response
        mock_response = AsyncMock()
        mock_response.status = 200
        mock_response.json = AsyncMock(return_value=sample_status)

        # Mock the session context managers
        mock_session = MagicMock()
        mock_session.get.return_value.__aenter__.return_value = mock_response
        mock_session_class.return_value.__aenter__.return_value = mock_session

        # Call the function
        result = await fetch_shelly_em3_status("http://192.168.1.5")

        # Verify the result
        assert result == sample_status
        mock_session.get.assert_called_once()
        assert mock_session.get.call_args[0][0] == "http://192.168.1.5/status"
        # Read only: the collector never sends a command to the device
        assert not mock_session.post.called
        assert not mock_session.put.called


@pytest.mark.asyncio
async def test_fetch_shelly_em3_status_http_error():
    """Test fetch with HTTP error response."""
    with patch("aiohttp.ClientSession") as mock_session_class:
        # Mock error response
        mock_response = AsyncMock()
        mock_response.status = 500
        mock_response.text = AsyncMock(return_value="Internal Server Error")

        mock_session = MagicMock()
        mock_session.get.return_value.__aenter__.return_value = mock_response
        mock_session_class.return_value.__aenter__.return_value = mock_session

        # Call the function
        result = await fetch_shelly_em3_status("http://192.168.1.5")

        # Should return None on error
        assert result is None


@pytest.mark.asyncio
async def test_fetch_shelly_em3_status_timeout():
    """Test fetch with timeout."""
    with patch("aiohttp.ClientSession") as mock_session_class:
        # Mock timeout exception
        mock_session = MagicMock()
        mock_session.get.side_effect = asyncio.TimeoutError("Timeout")
        mock_session_class.return_value.__aenter__.return_value = mock_session

        # Call the function
        result = await fetch_shelly_em3_status("http://192.168.1.5")

        # Should return None on timeout
        assert result is None


@pytest.mark.asyncio
async def test_fetch_shelly_em3_status_exception():
    """Test fetch with general exception."""
    with patch("aiohttp.ClientSession") as mock_session_class:
        # Mock general exception
        mock_session = MagicMock()
        mock_session.get.side_effect = Exception("Connection error")
        mock_session_class.return_value.__aenter__.return_value = mock_session

        # Call the function
        result = await fetch_shelly_em3_status("http://192.168.1.5")

        # Should return None on exception
        assert result is None


@pytest.mark.asyncio
async def test_write_shelly_em3_to_influx_success():
    """Test successful write to InfluxDB."""
    with patch("src.data_collection.shelly_em3.get_config") as mock_get_config:
        with patch("src.data_collection.shelly_em3.InfluxClient") as mock_influx_class:
            # Mock config
            mock_config = MagicMock()
            mock_config.influxdb_bucket_shelly_em3_raw = "shelly_em3_raw"
            mock_get_config.return_value = mock_config

            # Mock InfluxClient
            mock_influx = MagicMock()
            mock_influx.write_point = MagicMock(return_value=True)
            mock_influx_class.return_value = mock_influx

            fields = {"total_power": 545.6, "total_energy": 50479.9}

            result = await write_shelly_em3_to_influx(fields, dry_run=False)

            assert result is True
            mock_influx.write_point.assert_called_once()
            # Every reader of the bucket filters on this name
            assert mock_influx.write_point.call_args.kwargs["measurement"] == "shelly_em3"


@pytest.mark.asyncio
async def test_write_shelly_em3_to_influx_dry_run():
    """Test write in dry-run mode."""
    fields = {"total_power": 545.6}

    result = await write_shelly_em3_to_influx(fields, dry_run=True)

    assert result is True
    # Should not call InfluxDB in dry-run mode


@pytest.mark.asyncio
async def test_write_shelly_em3_to_influx_exception():
    """Test write handles exceptions."""
    with patch("src.data_collection.shelly_em3.get_config") as mock_get_config:
        with patch("src.data_collection.shelly_em3.InfluxClient") as mock_influx_class:
            # Mock config
            mock_config = MagicMock()
            mock_config.influxdb_bucket_shelly_em3_raw = "shelly_em3_raw"
            mock_get_config.return_value = mock_config

            # Mock InfluxClient to raise exception
            mock_influx_class.side_effect = Exception("Connection error")

            fields = {"total_power": 545.6}

            result = await write_shelly_em3_to_influx(fields, dry_run=False)

            assert result is False


@pytest.mark.asyncio
async def test_collect_shelly_em3_data_success():
    """Test successful data collection."""
    sample_status = {
        "emeters": [
            {
                "power": 100.0,
                "current": 0.5,
                "voltage": 230.0,
                "pf": 0.95,
                "total": 1000.0,
                "total_returned": 100.0,
            }
        ]
        * 3,
        "relays": [{"ison": True}],
    }

    with patch.dict("os.environ", {"SHELLY_EM3_URL": "http://192.168.1.5"}):
        with patch("src.data_collection.shelly_em3.fetch_shelly_em3_status") as mock_fetch:
            with patch("src.data_collection.shelly_em3.write_shelly_em3_to_influx") as mock_write:
                with (
                    patch(
                        "src.data_collection.shelly_em3.write_relay_state_to_influx",
                        new=AsyncMock(return_value=True),
                    ),
                    patch(
                        "src.data_collection.shelly_em3.JSONDataLogger"
                    ) as mock_json_logger_class,
                ):
                    # Mock fetch to return valid data
                    mock_fetch.return_value = sample_status

                    # Mock write to succeed
                    mock_write.return_value = True

                    # Mock JSON logger
                    mock_json_logger = MagicMock()
                    mock_json_logger_class.return_value = mock_json_logger

                    result = await collect_shelly_em3_data(dry_run=False)

                    assert result == 0  # Success
                    mock_fetch.assert_called_once_with("http://192.168.1.5")
                    mock_write.assert_called_once()
                    mock_json_logger.log_data.assert_called_once()
                    mock_json_logger.cleanup_old_logs.assert_called_once()


@pytest.mark.asyncio
async def test_collect_shelly_em3_data_uses_the_configured_url():
    """The URL comes from config.yaml, and no real device is contacted."""
    config = MagicMock(shelly_em3_url="http://192.0.2.10")
    with patch("src.data_collection.shelly_em3.get_config", return_value=config):
        with patch(
            "src.data_collection.shelly_em3.fetch_shelly_em3_status",
            new=AsyncMock(return_value=None),
        ) as mock_fetch:
            assert await collect_shelly_em3_data(dry_run=False) == 1
    mock_fetch.assert_called_once_with("http://192.0.2.10")


@pytest.mark.asyncio
async def test_collect_shelly_em3_data_fetch_fails():
    """Test collection fails when fetch returns None."""
    with patch.dict("os.environ", {"SHELLY_EM3_URL": "http://192.168.1.5"}):
        with patch("src.data_collection.shelly_em3.fetch_shelly_em3_status") as mock_fetch:
            # Mock fetch to fail
            mock_fetch.return_value = None

            result = await collect_shelly_em3_data(dry_run=False)

            assert result == 1  # Failure


@pytest.mark.asyncio
async def test_collect_shelly_em3_data_process_fails():
    """Test collection fails when processing raises exception."""
    with patch.dict("os.environ", {"SHELLY_EM3_URL": "http://192.168.1.5"}):
        with patch("src.data_collection.shelly_em3.fetch_shelly_em3_status") as mock_fetch:
            with patch("src.data_collection.shelly_em3.JSONDataLogger") as mock_json_logger_class:
                # Mock fetch to return invalid data (will cause processing error)
                mock_fetch.return_value = {"emeters": []}  # Wrong number of emeters

                # Mock JSON logger
                mock_json_logger = MagicMock()
                mock_json_logger_class.return_value = mock_json_logger

                result = await collect_shelly_em3_data(dry_run=False)

                assert result == 1  # Failure


@pytest.mark.asyncio
async def test_collect_shelly_em3_data_write_fails():
    """Test collection fails when write fails."""
    sample_status = {
        "emeters": [
            {
                "power": 100.0,
                "current": 0.5,
                "voltage": 230.0,
                "pf": 0.95,
                "total": 1000.0,
                "total_returned": 100.0,
            }
        ]
        * 3,
        "relays": [{"ison": True}],
    }

    with patch.dict("os.environ", {"SHELLY_EM3_URL": "http://192.168.1.5"}):
        with patch("src.data_collection.shelly_em3.fetch_shelly_em3_status") as mock_fetch:
            with patch("src.data_collection.shelly_em3.write_shelly_em3_to_influx") as mock_write:
                with (
                    patch(
                        "src.data_collection.shelly_em3.write_relay_state_to_influx",
                        new=AsyncMock(return_value=True),
                    ),
                    patch(
                        "src.data_collection.shelly_em3.JSONDataLogger"
                    ) as mock_json_logger_class,
                ):
                    # Mock fetch to succeed
                    mock_fetch.return_value = sample_status

                    # Mock write to fail
                    mock_write.return_value = False

                    # Mock JSON logger
                    mock_json_logger = MagicMock()
                    mock_json_logger_class.return_value = mock_json_logger

                    result = await collect_shelly_em3_data(dry_run=False)

                    assert result == 1  # Failure


@pytest.mark.asyncio
async def test_collect_shelly_em3_data_dry_run():
    """Test collection in dry-run mode."""
    sample_status = {
        "emeters": [
            {
                "power": 100.0,
                "current": 0.5,
                "voltage": 230.0,
                "pf": 0.95,
                "total": 1000.0,
                "total_returned": 100.0,
            }
        ]
        * 3,
        "relays": [{"ison": True}],
    }

    with patch.dict("os.environ", {"SHELLY_EM3_URL": "http://192.168.1.5"}):
        with patch("src.data_collection.shelly_em3.fetch_shelly_em3_status") as mock_fetch:
            with patch("src.data_collection.shelly_em3.write_shelly_em3_to_influx") as mock_write:
                with (
                    patch(
                        "src.data_collection.shelly_em3.write_relay_state_to_influx",
                        new=AsyncMock(return_value=True),
                    ),
                    patch(
                        "src.data_collection.shelly_em3.JSONDataLogger"
                    ) as mock_json_logger_class,
                ):
                    # Mock fetch to return valid data
                    mock_fetch.return_value = sample_status

                    # Mock write to succeed
                    mock_write.return_value = True

                    # Mock JSON logger
                    mock_json_logger = MagicMock()
                    mock_json_logger_class.return_value = mock_json_logger

                    result = await collect_shelly_em3_data(dry_run=True)

                    assert result == 0  # Success
                    # Should pass dry_run=True to write function
                    mock_write.assert_called_once()
                    call_args = mock_write.call_args
                    assert call_args[1]["dry_run"] is True


@pytest.mark.asyncio
async def test_write_relay_state_to_influx_uses_its_own_measurement():
    with patch("src.data_collection.shelly_em3.get_config") as mock_get_config:
        with patch("src.data_collection.shelly_em3.InfluxClient") as mock_influx_class:
            mock_get_config.return_value = MagicMock(influxdb_bucket_shelly_em3_raw="raw")
            mock_influx = mock_influx_class.return_value

            assert await write_relay_state_to_influx({"relay0_on": 1.0}, dry_run=False)

            kwargs = mock_influx.write_point.call_args.kwargs
            assert (kwargs["bucket"], kwargs["measurement"]) == ("raw", "shelly_em3_relay")
            assert kwargs["fields"] == {"relay0_on": 1.0}


@pytest.mark.asyncio
async def test_a_dry_run_writes_no_relay_point():
    with patch("src.data_collection.shelly_em3.InfluxClient") as mock_influx_class:
        assert await write_relay_state_to_influx({"relay0_on": 1.0}, dry_run=True)

    mock_influx_class.assert_not_called()


def _collect_with(status, relay_written=True, dry_run=False, energy_written=True):
    """Run the collector on one status answer; returns the exit code and the writers."""
    energy = AsyncMock(return_value=energy_written)
    relay = AsyncMock(return_value=relay_written)
    config = MagicMock(shelly_em3_url="http://192.0.2.10")
    with (
        patch("src.data_collection.shelly_em3.get_config", return_value=config),
        patch(
            "src.data_collection.shelly_em3.fetch_shelly_em3_status",
            new=AsyncMock(return_value=status),
        ),
        patch("src.data_collection.shelly_em3.JSONDataLogger"),
        patch("src.data_collection.shelly_em3.write_shelly_em3_to_influx", new=energy),
        patch("src.data_collection.shelly_em3.write_relay_state_to_influx", new=relay),
    ):
        code = asyncio.run(collect_shelly_em3_data(dry_run=dry_run))
    return code, energy, relay


_EMETERS = [{"power": 100.0, "total": 1000.0, "total_returned": 100.0}] * 3


def test_collect_writes_the_relay_state_as_its_own_point():
    code, energy, relay = _collect_with({"emeters": _EMETERS, "relays": [{"ison": True}]})

    assert code == 0
    assert "relay0_on" not in energy.call_args[0][0]
    relay.assert_called_once_with({"relay0_on": 1.0}, dry_run=False)


def test_a_dry_run_reaches_the_relay_write():
    status = {"emeters": _EMETERS, "relays": [{"ison": True}]}
    code, energy, relay = _collect_with(status, dry_run=True)

    assert code == 0
    relay.assert_called_once_with({"relay0_on": 1.0}, dry_run=True)


def test_a_bad_relay_state_keeps_the_energy_point_and_fails_the_run():
    for relays in ({}, {"relays": [{"ison": "on"}]}):
        with patch.object(shelly_em3.logger, "error") as log_error:
            code, energy, relay = _collect_with(dict({"emeters": _EMETERS}, **relays))

        assert code == 1, relays
        energy.assert_called_once()
        relay.assert_not_called()
        assert "relay state" in log_error.call_args_list[0][0][0], relays


def test_bad_energy_data_keeps_the_relay_point_and_fails_the_run():
    for emeters in ([], _EMETERS[:2]):
        status = {"emeters": emeters, "relays": [{"ison": True}]}
        code, energy, relay = _collect_with(status)

        assert code == 1, emeters
        energy.assert_not_called()
        relay.assert_called_once_with({"relay0_on": 1.0}, dry_run=False)


def test_an_answer_that_is_no_object_fails_the_run():
    for status in ([], 5):
        code, energy, relay = _collect_with(status)

        assert code == 1, status
        energy.assert_not_called()
        relay.assert_not_called()


def test_a_failed_energy_write_still_writes_the_relay_point():
    status = {"emeters": _EMETERS, "relays": [{"ison": False}]}
    code, energy, relay = _collect_with(status, energy_written=False)

    assert code == 1
    relay.assert_called_once_with({"relay0_on": 0.0}, dry_run=False)


def test_a_failed_relay_write_fails_the_run():
    status = {"emeters": _EMETERS, "relays": [{"ison": False}]}
    code, energy, relay = _collect_with(status, relay_written=False)

    assert code == 1
    energy.assert_called_once()


def test_main():
    """Test main entry point."""
    with patch("asyncio.run") as mock_asyncio_run:
        with patch("argparse.ArgumentParser.parse_args") as mock_parse_args:
            from src.data_collection.shelly_em3 import main

            # Mock arguments
            mock_args = MagicMock()
            mock_args.dry_run = True
            mock_parse_args.return_value = mock_args

            # Mock asyncio.run to return success
            mock_asyncio_run.return_value = 0

            result = main()

            assert result == 0
            mock_asyncio_run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
