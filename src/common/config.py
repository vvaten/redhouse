"""Configuration management for home automation system"""

import os
from pathlib import Path
from typing import Any, Optional

import yaml
from dotenv import load_dotenv


class Config:
    """Configuration manager that loads from .env, config.yaml, and sensors.yaml"""

    def __init__(self, config_path: Optional[str] = None, env_path: Optional[str] = None):
        """
        Initialize configuration

        Args:
            config_path: Path to config.yaml (default: config/config.yaml)
            env_path: Path to .env file (default: .env in project root)
        """
        # Load environment variables
        if env_path:
            load_dotenv(env_path)
        else:
            load_dotenv()

        # Load YAML config (required)
        if config_path is None:
            project_root = Path(__file__).parent.parent.parent
            config_path = str(project_root / "config" / "config.yaml")

        if not os.path.exists(config_path):
            raise FileNotFoundError(
                f"Required configuration file not found: {config_path}\n"
                f"Copy config/config.yaml.example to config/config.yaml and adjust values."
            )

        with open(config_path, encoding="utf-8") as f:
            self._yaml_config: dict[str, Any] = yaml.safe_load(f) or {}

        # Load sensor mapping (optional, separate file for PII)
        self._sensor_mapping: dict[str, str] = {}
        sensors_path = str(Path(config_path).parent / "sensors.yaml")
        if os.path.exists(sensors_path):
            with open(sensors_path, encoding="utf-8") as f:
                sensors_data = yaml.safe_load(f) or {}
                self._sensor_mapping = sensors_data.get("sensor_mapping", {})

    def _get_yaml(self, key: str) -> Any:
        """
        Get value from YAML config using dot notation.

        Args:
            key: Dot-separated key (e.g., 'heating.curve')

        Returns:
            Value from YAML config, or None if not found
        """
        keys = key.split(".")
        value = self._yaml_config
        for k in keys:
            if isinstance(value, dict) and k in value:
                value = value[k]
            else:
                return None
        return value

    def _require_yaml(self, key: str) -> Any:
        """
        Get value from YAML config, raising error if missing.

        Args:
            key: Dot-separated key (e.g., 'heating.curve')

        Returns:
            Value from YAML config

        Raises:
            ValueError: If key is not found in config.yaml
        """
        value = self._get_yaml(key)
        if value is None:
            raise ValueError(f"Required config key '{key}' not found in config.yaml")
        return value

    def _require_env(self, key: str) -> str:
        """
        Get value from environment variable, raising error if missing.

        Args:
            key: Environment variable name

        Returns:
            Value from environment

        Raises:
            ValueError: If environment variable is not set
        """
        value = os.getenv(key)
        if not value:
            raise ValueError(f"Required environment variable '{key}' is not set in .env")
        return value

    def get(self, key: str, default: Any = None) -> Any:
        """
        Get configuration value by key. Checks env vars first, then YAML config.

        Args:
            key: Configuration key (e.g., 'heating.curve' or 'INFLUXDB_URL')
            default: Default value if key not found

        Returns:
            Configuration value
        """
        # Try environment variable first (uppercase)
        env_key = key.upper().replace(".", "_")
        env_value = os.getenv(env_key)
        if env_value is not None:
            return env_value

        # Try YAML config
        yaml_value = self._get_yaml(key)
        if yaml_value is not None:
            return yaml_value

        return default

    # InfluxDB configuration (from .env)
    @property
    def influxdb_url(self) -> str:
        return self._require_env("INFLUXDB_URL")

    @property
    def influxdb_token(self) -> str:
        return self._require_env("INFLUXDB_TOKEN")

    @property
    def influxdb_org(self) -> str:
        return self._require_env("INFLUXDB_ORG")

    @property
    def influxdb_bucket_temperatures(self) -> str:
        return self._require_env("INFLUXDB_BUCKET_TEMPERATURES")

    @property
    def influxdb_bucket_weather(self) -> str:
        return self._require_env("INFLUXDB_BUCKET_WEATHER")

    @property
    def influxdb_bucket_spotprice(self) -> str:
        return self._require_env("INFLUXDB_BUCKET_SPOTPRICE")

    @property
    def influxdb_bucket_checkwatt(self) -> str:
        return self._require_env("INFLUXDB_BUCKET_CHECKWATT")

    @property
    def influxdb_bucket_shelly_em3_raw(self) -> str:
        return self._require_env("INFLUXDB_BUCKET_SHELLY_EM3_RAW")

    @property
    def influxdb_bucket_emeters_5min(self) -> str:
        return self._require_env("INFLUXDB_BUCKET_EMETERS_5MIN")

    @property
    def influxdb_bucket_analytics_15min(self) -> str:
        return self._require_env("INFLUXDB_BUCKET_ANALYTICS_15MIN")

    @property
    def influxdb_bucket_analytics_1hour(self) -> str:
        return self._require_env("INFLUXDB_BUCKET_ANALYTICS_1HOUR")

    @property
    def influxdb_bucket_windpower(self) -> str:
        return self._require_env("INFLUXDB_BUCKET_WINDPOWER")

    @property
    def influxdb_bucket_load_control(self) -> str:
        return self._require_env("INFLUXDB_BUCKET_LOAD_CONTROL")

    @property
    def influxdb_bucket_network(self) -> str:
        return self._require_env("INFLUXDB_BUCKET_NETWORK")

    @property
    def influxdb_bucket_network_1hour(self) -> str:
        return self._require_env("INFLUXDB_BUCKET_NETWORK_1HOUR")

    @property
    def influxdb_bucket_solar_prediction(self) -> str:
        return self._require_env("INFLUXDB_BUCKET_SOLAR_PREDICTION")

    @property
    def influxdb_bucket_air_quality(self) -> str:
        return self._require_env("INFLUXDB_BUCKET_AIR_QUALITY")

    # Weather configuration (from .env - PII)
    @property
    def weather_latlon(self) -> str:
        return self._require_env("WEATHER_LATLON")

    # API Keys (from .env)
    @property
    def fingrid_api_key(self) -> str:
        return self._require_env("FINGRID_API_KEY")

    # The device URL is the secret: its id is the credential
    @property
    def airvisual_outdoor_device_api(self) -> str:
        return self._require_env("AIRVISUAL_OUTDOOR_DEVICE_API")

    # The Samba login of the AirVisual Pro; the password is never logged
    @property
    def airvisual_pro_smb_user(self) -> str:
        return self._require_env("AIRVISUAL_PRO_SMB_USER")

    @property
    def airvisual_pro_smb_password(self) -> str:
        return self._require_env("AIRVISUAL_PRO_SMB_PASSWORD")

    # Hardware configuration (from config.yaml)
    @property
    def pump_i2c_bus(self) -> int:
        return int(self._require_yaml("hardware.pump_i2c_bus"))

    @property
    def pump_i2c_address(self) -> int:
        addr = self._require_yaml("hardware.pump_i2c_address")
        return int(addr, 16) if isinstance(addr, str) else addr

    @property
    def shelly_relay_url(self) -> str:
        return str(self._require_yaml("hardware.shelly_relay_url"))

    @property
    def shelly_em3_url(self) -> str:
        return str(self._require_yaml("hardware.shelly_em3_url"))

    @property
    def garage_section(self) -> dict:
        return dict(self._require_yaml("garage"))

    @property
    def power_cap_section(self) -> dict:
        return dict(self._require_yaml("power_cap"))

    @property
    def load_guard_section(self) -> dict:
        return dict(self._require_yaml("load_guard"))

    @property
    def load_budget_section(self) -> dict:
        return dict(self._require_yaml("load_budget"))

    @property
    def car_tip_section(self) -> dict:
        return dict(self._require_yaml("car_tip"))

    @property
    def hot_water_section(self) -> dict:
        return dict(self._require_yaml("hot_water"))

    @property
    def pump_health_section(self) -> dict:
        return dict(self._require_yaml("pump_health"))

    @property
    def air_quality_section(self) -> dict:
        return dict(self._require_yaml("air_quality"))

    @property
    def smoke_hold_section(self) -> dict:
        return dict(self._require_yaml("smoke_hold"))

    @property
    def airvisual_pro_section(self) -> dict:
        return dict(self._require_yaml("airvisual_pro"))

    # Heating configuration (from config.yaml)
    @property
    def heating_curve(self) -> dict[int, float]:
        curve = self._require_yaml("heating.curve")
        return {int(k): float(v) for k, v in curve.items()}

    @property
    def evuoff_threshold_price(self) -> float:
        return float(self._require_yaml("heating.evuoff_threshold_price"))

    @property
    def evuoff_max_continuous_hours(self) -> int:
        return int(self._require_yaml("heating.evuoff_max_continuous_hours"))

    @property
    def max_off_h(self) -> float:
        """The longest stretch without pump ON, in hours."""
        return float(self._require_yaml("heating.max_off_h"))

    @property
    def max_off_hard_h(self) -> float:
        """The stretch without pump ON that no plan may pass, in hours."""
        return float(self._require_yaml("heating.max_off_hard_h"))

    @property
    def gap_penalty_eur_per_h(self) -> float:
        """Comfort cost of an OFF hour past max_off_h, in EUR."""
        return float(self._require_yaml("heating.gap_penalty_eur_per_h"))

    @property
    def min_block_after_gap_quarters(self) -> int:
        """The least ON run, in quarters, after max_off_h without heating."""
        return int(self._require_yaml("heating.min_block_after_gap_quarters"))

    @property
    def max_shift_share(self) -> float:
        """The share of the next day's quarters that may be heated before it."""
        return float(self._require_yaml("heating.max_shift_share"))

    # Spot price configuration (from config.yaml)
    @property
    def spot_prices_config(self) -> dict[str, float]:
        cfg = self._require_yaml("data_collection.spot_prices")
        return {
            "value_added_tax": float(cfg["value_added_tax"]),
            "sellers_margin": float(cfg["sellers_margin"]),
            "production_buyback_margin": float(cfg["production_buyback_margin"]),
            "transfer_day_price": float(cfg["transfer_day_price"]),
            "transfer_night_price": float(cfg["transfer_night_price"]),
            "transfer_tax_price": float(cfg["transfer_tax_price"]),
        }

    # Sensor mapping (from sensors.yaml)
    @property
    def sensor_mapping(self) -> dict[str, str]:
        return self._sensor_mapping

    # Logging configuration (from config.yaml with sensible defaults)
    @property
    def log_level(self) -> str:
        return str(self._get_yaml("logging.level") or "INFO")

    @property
    def log_dir(self) -> str:
        # LOG_DIR first so tests do not write into the operational logs.
        return str(os.getenv("LOG_DIR") or self._get_yaml("logging.dir") or "/var/log/redhouse")

    @property
    def log_max_bytes(self) -> int:
        return int(self._get_yaml("logging.max_bytes") or 10485760)

    @property
    def log_backup_count(self) -> int:
        return int(self._get_yaml("logging.backup_count") or 5)


# Global config instance
_config = None


def get_config() -> Config:
    """Get global configuration instance"""
    global _config
    if _config is None:
        _config = Config()
    return _config
