"""InfluxDB client wrapper for home automation system"""

import datetime
import time
from typing import Any, Optional

import influxdb_client
from influxdb_client.client.write_api import SYNCHRONOUS

from .config import get_config
from .config_validator import ConfigValidationError, ConfigValidator, message_is_anomaly
from .logger import setup_logger

logger = setup_logger(__name__)

# Governs writes as well as queries: it is the HTTP timeout of the whole
# client.
CLIENT_TIMEOUT_MS = 60_000
QUERY_MAX_RETRIES = 3
QUERY_RETRY_DELAY_S = 3

# A stalled write returns a 500 after 26 to 33 s saying "writing points to
# database: timeout", and the next attempt succeeds in 1 to 2 s. The stall
# is the backoff, so the delay stays short.
WRITE_MAX_RETRIES = 3
WRITE_RETRY_DELAY_S = 2


def is_timeout_error(error: Exception) -> bool:
    """Whether an InfluxDB error is a timeout worth retrying.

    Both spellings occur: the client raises "timed out" on its own HTTP
    timeout, and the server returns a 500 body containing "timeout".
    """
    text = str(error).lower()
    return "timeout" in text or "timed out" in text


class InfluxClient:
    """Wrapper for InfluxDB client with common operations"""

    def __init__(self, config: Optional[Any] = None, timeout_ms: int = CLIENT_TIMEOUT_MS):
        """
        Initialize InfluxDB client

        Args:
            config: Configuration object (uses global config if None)
            timeout_ms: HTTP timeout for queries and writes in milliseconds
        """
        if config is None:
            config = get_config()

        self.config = config
        self.client = influxdb_client.InfluxDBClient(
            url=config.influxdb_url,
            token=config.influxdb_token,
            org=config.influxdb_org,
            timeout=timeout_ms,
        )
        self.write_api = self.client.write_api(write_options=SYNCHRONOUS)
        self.query_api = self.client.query_api()

        # Log environment configuration on initialization
        env_messages = ConfigValidator.check_environment(config)
        for msg in env_messages:
            if message_is_anomaly(msg):
                logger.warning(msg)
            else:
                logger.info(msg)

    def query_with_retry(self, query: str) -> list:
        """Query InfluxDB with automatic retry on timeout.

        Args:
            query: Flux query string

        Returns:
            List of FluxTable results

        Raises:
            Last exception if all retries fail
        """
        last_error: Exception = Exception("No attempts made")
        for attempt in range(1, QUERY_MAX_RETRIES + 1):
            try:
                return self.query_api.query(query, org=self.config.influxdb_org)
            except Exception as e:
                last_error = e
                if is_timeout_error(e) and attempt < QUERY_MAX_RETRIES:
                    logger.warning(
                        f"Query timeout (attempt {attempt}/{QUERY_MAX_RETRIES}),"
                        f" retrying in {QUERY_RETRY_DELAY_S}s..."
                    )
                    time.sleep(QUERY_RETRY_DELAY_S)
                else:
                    raise
        raise last_error

    def write_with_retry(self, **kwargs: Any) -> None:
        """Write to InfluxDB, retrying on timeout.

        Raises:
            Last exception if all attempts fail
        """
        last_error: Exception = Exception("No attempts made")
        for attempt in range(1, WRITE_MAX_RETRIES + 1):
            try:
                self.write_api.write(**kwargs)
                return
            except Exception as e:
                last_error = e
                if is_timeout_error(e) and attempt < WRITE_MAX_RETRIES:
                    logger.warning(
                        f"Write timeout (attempt {attempt}/{WRITE_MAX_RETRIES}),"
                        f" retrying in {WRITE_RETRY_DELAY_S}s..."
                    )
                    time.sleep(WRITE_RETRY_DELAY_S)
                else:
                    raise
        raise last_error

    def delete_points(
        self, bucket: str, start: datetime.datetime, stop: datetime.datetime, predicate: str
    ) -> None:
        """Delete the points that match the predicate in [start, stop]; the
        stop bound is inclusive. Raises on failure."""
        self.client.delete_api().delete(
            start=start, stop=stop, predicate=predicate, bucket=bucket, org=self.config.influxdb_org
        )

    def write_point(
        self,
        measurement: str,
        fields: dict[str, float],
        tags: Optional[dict[str, str]] = None,
        timestamp: Optional[datetime.datetime] = None,
        bucket: Optional[str] = None,
    ) -> bool:
        """
        Write a single data point to InfluxDB

        Args:
            measurement: Measurement name
            fields: Dictionary of field name -> value
            tags: Optional dictionary of tag name -> value
            timestamp: Timestamp for data point (default: now)
            bucket: Bucket name (default: temperatures bucket)

        Returns:
            True if successful
        """
        try:
            if timestamp is None:
                timestamp = datetime.datetime.now(datetime.timezone.utc)

            if bucket is None:
                bucket = self.config.influxdb_bucket_temperatures

            # VALIDATE WRITE BEFORE EXECUTING
            try:
                strict_mode = ConfigValidator.get_strict_mode()
                warning = ConfigValidator.validate_write(
                    bucket=bucket, fields=fields, strict_mode=strict_mode
                )

                if warning:
                    logger.warning(warning)

            except ConfigValidationError as e:
                logger.error(f"Configuration validation failed: {e}")
                logger.error("Write operation blocked for safety!")
                return False

            point = influxdb_client.Point(measurement)

            if tags:
                for tag_name, tag_value in tags.items():
                    point = point.tag(tag_name, tag_value)

            for field_name, value in fields.items():
                point = point.field(field_name, float(value))

            point = point.time(timestamp)

            self.write_with_retry(bucket=bucket, org=self.config.influxdb_org, record=point)

            logger.debug(f"Written {measurement} data at {timestamp}")
            return True

        except Exception as e:
            logger.error(f"Exception when writing {measurement} to InfluxDB: {e}")
            return False

    def write_temperatures(
        self,
        temperature_data: dict[str, dict[str, float]],
        timestamp: Optional[datetime.datetime] = None,
    ) -> bool:
        """
        Write temperature data to InfluxDB

        Args:
            temperature_data: Dict of sensor_id -> {temp: value, updated: timestamp}
            timestamp: Timestamp for data point (default: now)

        Returns:
            True if successful
        """
        try:
            if timestamp is None:
                timestamp = datetime.datetime.now(datetime.timezone.utc)

            point = influxdb_client.Point("temperatures")

            for sensor_id, data in temperature_data.items():
                if "temp" in data and data["temp"] is not None:
                    # Convert sensor ID to readable name
                    field_name = self._convert_sensor_id_to_name(sensor_id)
                    if field_name:
                        point = point.field(field_name, float(data["temp"]))

            point = point.time(timestamp)

            self.write_with_retry(
                bucket=self.config.influxdb_bucket_temperatures,
                org=self.config.influxdb_org,
                record=point,
            )

            logger.debug(f"Written temperature data at {timestamp}")
            return True

        except Exception as e:
            logger.error(f"Exception when writing temperatures to InfluxDB: {e}")
            return False

    def write_humidities(
        self,
        humidity_data: dict[str, dict[str, float]],
        timestamp: Optional[datetime.datetime] = None,
    ) -> bool:
        """
        Write humidity data to InfluxDB

        Args:
            humidity_data: Dict of sensor_id -> {hum: value}
            timestamp: Timestamp for data point (default: now)

        Returns:
            True if successful
        """
        try:
            if timestamp is None:
                timestamp = datetime.datetime.now(datetime.timezone.utc)

            point = influxdb_client.Point("humidities")

            for sensor_id, data in humidity_data.items():
                if "hum" in data and data["hum"] is not None:
                    field_name = self._convert_sensor_id_to_name(sensor_id)
                    if field_name:
                        point = point.field(field_name, float(data["hum"]))

            point = point.time(timestamp)

            self.write_with_retry(
                bucket=self.config.influxdb_bucket_temperatures,
                org=self.config.influxdb_org,
                record=point,
            )

            logger.debug(f"Written humidity data at {timestamp}")
            return True

        except Exception as e:
            logger.error(f"Exception when writing humidities to InfluxDB: {e}")
            return False

    def write_weather(self, weather_data: dict[datetime.datetime, dict[str, float]]) -> bool:
        """
        Write weather forecast data to InfluxDB

        Args:
            weather_data: Dict of timestamp -> {field: value}

        Returns:
            True if successful
        """
        try:
            points = []

            for timestamp, data in weather_data.items():
                point = influxdb_client.Point("weather")

                for field_name, value in data.items():
                    if value is not None:
                        point = point.field(field_name, float(value))

                point = point.time(timestamp)
                points.append(point)

            self.write_with_retry(
                bucket=self.config.influxdb_bucket_weather,
                org=self.config.influxdb_org,
                record=points,
            )

            logger.info(f"Written {len(points)} weather data points to DB")
            return True

        except Exception as e:
            logger.error(f"Exception when writing weather to InfluxDB: {e}")
            return False

    def write_spot_prices(self, spot_price_data: list[dict[str, Any]]) -> bool:
        """
        Write spot price data to InfluxDB

        Args:
            spot_price_data: List of dicts with price data

        Returns:
            True if successful
        """
        try:
            points = []

            for entry in spot_price_data:
                timestamp = datetime.datetime.fromtimestamp(
                    entry["epoch_timestamp"], tz=datetime.timezone.utc
                )

                # All price fields are in EUR/kWh
                point = (
                    influxdb_client.Point("spot")
                    .field("price", entry["price"])
                    .field("price_sell", entry["price_sell"])
                    .field("price_withtax", entry["price_withtax"])
                    .field("price_total", entry["price_total"])
                    .time(timestamp)
                )
                points.append(point)

            self.write_with_retry(
                bucket=self.config.influxdb_bucket_spotprice,
                org=self.config.influxdb_org,
                record=points,
            )

            logger.info(f"Written {len(points)} spot price points to DB")
            return True

        except Exception as e:
            logger.error(f"Exception when writing spot prices to InfluxDB: {e}")
            return False

    def query_heating_data(self, date_diff: int = 0) -> Any:
        """
        Query data needed for heating optimization

        Args:
            date_diff: Day offset from today (0=today, 1=tomorrow)

        Returns:
            Query results
        """
        # Implementation will be in heating optimizer module
        pass

    def _convert_sensor_id_to_name(self, sensor_id: str) -> Optional[str]:
        """
        Convert internal sensor ID to display name

        Args:
            sensor_id: Internal sensor ID (e.g., '28-xxxxx8a')

        Returns:
            Display name or None
        """
        sensor_mapping = self.config.sensor_mapping

        # Try direct lookup
        if sensor_id in sensor_mapping:
            return sensor_mapping[sensor_id]

        # Try last 2 chars for DS18B20 sensors
        if sensor_id.startswith("28-"):
            suffix = sensor_id[-2:]
            for key, value in sensor_mapping.items():
                if key.endswith(suffix):
                    return value

        # Try last 3 chars for Shelly sensors
        if sensor_id.startswith("shelly-"):
            suffix = sensor_id[-3:]
            for key, value in sensor_mapping.items():
                if key.endswith(suffix):
                    return value

        logger.warning(f"No mapping found for sensor ID: {sensor_id}")
        return None

    def close(self):
        """Close InfluxDB client connection"""
        self.client.close()
