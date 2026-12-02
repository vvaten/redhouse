"""The calls the AirVisual Outdoor logger makes to the outside: the IQAir device
API and the clock check. The device URL is the secret: it stays in the closure of
`make_http_fetch`, and an error is named by its type, never by its text."""

import asyncio
import json
import subprocess
import time
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Any, Callable, Optional

import aiohttp

from src.common.influx_client import InfluxClient
from src.common.logger import setup_logger
from src.common.trusted_http import trusted_session
from src.data_collection.airvisual_readings import MEASUREMENT

logger = setup_logger(__name__, "airvisual_outdoor.log")

NEWEST_LOOKBACK_DAYS = 2
RELEVANT_HEADERS = ("date", "x-ratelimit-limit", "x-ratelimit-remaining", "retry-after")


@dataclass(frozen=True)
class FetchResult:
    """One call. `http_status` is 0 when there was no reply; `error` names a
    failure by type or kind, never by the text of the exception."""

    http_status: int
    headers: dict
    body: Optional[Any]
    error: Optional[str]
    fetch_ms: float


def make_http_fetch(url: str, timeout_s: int) -> Callable[[], Awaitable[FetchResult]]:
    """The call to the device API. `url` stays in this closure."""

    async def fetch() -> FetchResult:
        started = time.monotonic()
        status = 0
        headers: dict = {}
        try:
            async with trusted_session() as session:
                timeout = aiohttp.ClientTimeout(total=timeout_s)
                async with session.get(url, timeout=timeout) as response:
                    status = response.status
                    headers = {
                        name: response.headers[name]
                        for name in RELEVANT_HEADERS
                        if name in response.headers
                    }
                    raw = await response.read()
        except asyncio.TimeoutError:
            return FetchResult(status, headers, None, "timeout", _ms_since(started))
        except Exception as error:
            return FetchResult(status, headers, None, type(error).__name__, _ms_since(started))
        elapsed_ms = _ms_since(started)
        if status != 200:
            return FetchResult(status, headers, None, f"http_{status}", elapsed_ms)
        try:
            body = json.loads(raw)
        except ValueError:
            return FetchResult(status, headers, None, "bad_json", elapsed_ms)
        return FetchResult(status, headers, body, None, elapsed_ms)

    return fetch


def _ms_since(started: float) -> float:
    return (time.monotonic() - started) * 1000.0


_timedatectl_warned = False


def timedatectl_synced() -> bool:
    """Whether NTP has set the clock. A box where timedatectl fails counts as
    synced, with one log line, so the logger still runs there."""
    global _timedatectl_warned
    try:
        result = subprocess.run(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as error:
        if not _timedatectl_warned:
            _timedatectl_warned = True
            logger.warning(f"Cannot run timedatectl ({type(error).__name__}): clock taken as set")
        return True
    return result.stdout.strip() == "yes"


def make_newest_reader(config: Any) -> Callable[[], Optional[float]]:
    bucket = config.influxdb_bucket_air_quality

    def newest() -> Optional[float]:
        query = (
            f'from(bucket: "{bucket}") |> range(start: -{NEWEST_LOOKBACK_DAYS}d)'
            f' |> filter(fn: (r) => r._measurement == "{MEASUREMENT}" and r._field == "pm25")'
            " |> last()"
        )
        influx = InfluxClient(config)
        try:
            times = [
                r.get_time().timestamp() for t in influx.query_with_retry(query) for r in t.records
            ]
        finally:
            influx.client.close()
        return max(times) if times else None

    return newest
