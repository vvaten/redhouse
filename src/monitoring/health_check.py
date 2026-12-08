"""Pi-side health check: disk, services, NAS reachability, backup freshness."""

import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from src.common.config import get_config
from src.common.logger import setup_logger
from src.monitoring.email_sender import format_alert_body, send_alert_email
from src.monitoring.influx_health import check_influxdb_performance
from src.monitoring.services import REDHOUSE_SERVICES

logger = setup_logger(__name__, "health_check.log")

DISK_WARNING_PERCENT = 80
DISK_CRITICAL_PERCENT = 90


# Oneshot services that run at boot, with no timer to watch
BOOT_SERVICES = ["redhouse-pump-restore"]
# Long-running services of production
LONG_RUNNING_SERVICES = [
    "redhouse-shelly-ht",
    "redhouse-airvisual-outdoor",
    "redhouse-airvisual-pro",
]
# Staging installs only this one: the Shelly sensors report to production's port
STAGING_LONG_RUNNING_SERVICES = ["redhouse-airvisual-outdoor"]

# A repeating problem must not mail on every run. 96 runs a day once
# exhausted the Resend daily quota and buried the real alerts.
ALERT_STATE_FILE = Path("data/health_check_state.json")
ALERT_REPEAT_HOURS = 6


def _is_staging() -> bool:
    """True when this install runs as staging."""
    return os.getenv("STAGING_MODE", "false").lower() in ("true", "1", "yes")


def _timer_unit(service: str) -> str:
    """Timer unit name for this install. Staging units carry a prefix."""
    if _is_staging():
        service = service.replace("redhouse-", "redhouse-staging-", 1)
    return f"{service}.timer"


def _systemctl(verb: str, unit: str) -> str:
    """Return systemctl's one-word answer, or 'unknown' if it cannot run."""
    try:
        result = subprocess.run(
            ["systemctl", verb, unit], capture_output=True, text=True, timeout=10
        )
    except (subprocess.TimeoutExpired, FileNotFoundError) as e:
        logger.warning("Cannot run systemctl %s %s: %s", verb, unit, e)
        return "unknown"
    return result.stdout.strip() or "unknown"


def _problem_shape(message: str) -> str:
    """The message with its measured values removed.

    A message carries a live reading, so hashing it whole makes every
    drift in that reading a new problem and defeats the repeat window.
    """
    return re.sub(r"\d+(?:\.\d+)?", "#", message)


def alert_fingerprint(failures: list[str], warnings: list[str]) -> str:
    """Stable id for a set of problems, so repeats can be recognised.

    Severity is part of the id, so a problem that moves between failure
    and warning still counts as a change and gets mailed.
    """
    labelled = [f"F:{_problem_shape(item)}" for item in sorted(failures)]
    labelled += [f"W:{_problem_shape(item)}" for item in sorted(warnings)]
    return hashlib.sha256("\n".join(labelled).encode("utf-8")).hexdigest()


def should_send_alert(
    fingerprint: str,
    state_file: Path = ALERT_STATE_FILE,
    repeat_after: timedelta = timedelta(hours=ALERT_REPEAT_HOURS),
    now: Optional[datetime] = None,
) -> bool:
    """True when this problem set is new, or was last mailed long ago."""
    now = now or datetime.now(timezone.utc)
    try:
        state = json.loads(state_file.read_text())
        last_sent = datetime.fromisoformat(state["sent_at"])
        if state["fingerprint"] != fingerprint:
            return True
        return now - last_sent >= repeat_after
    except (OSError, ValueError, KeyError, TypeError):
        return True


def record_alert_sent(
    fingerprint: str,
    state_file: Path = ALERT_STATE_FILE,
    now: Optional[datetime] = None,
) -> None:
    """Remember this problem set so the next run can suppress a repeat."""
    now = now or datetime.now(timezone.utc)
    payload = {"fingerprint": fingerprint, "sent_at": now.isoformat()}
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(payload))
    except OSError as e:
        logger.warning("Cannot write alert state to %s: %s", state_file, e)


def check_disk_space() -> tuple[list[str], list[str]]:
    """(failures, warnings) about the disk space of the root partition."""
    failures: list[str] = []
    warnings: list[str] = []

    try:
        usage = shutil.disk_usage("/")
        percent_used = (usage.used / usage.total) * 100
        free_mb = usage.free / (1024 * 1024)

        if percent_used >= DISK_CRITICAL_PERCENT:
            failures.append(
                f"Disk space critical: {percent_used:.1f}% used " f"({free_mb:.0f} MB free)"
            )
        elif percent_used >= DISK_WARNING_PERCENT:
            warnings.append(
                f"Disk space warning: {percent_used:.1f}% used " f"({free_mb:.0f} MB free)"
            )
        else:
            logger.info("Disk OK: %.1f%% used (%.0f MB free)", percent_used, free_mb)
    except OSError as e:
        failures.append(f"Cannot check disk space: {e}")

    return failures, warnings


def check_systemd_services() -> tuple[list[str], list[str]]:
    """(failures, warnings) unless every enabled redhouse timer and service
    runs. A disabled one is a deployment choice, not a fault: it stays off
    until the migration reaches it."""
    failures: list[str] = []
    warnings: list[str] = []

    if platform.system() != "Linux":
        logger.info("Skipping systemd check on non-Linux platform")
        return failures, warnings

    checked = 0
    for service in REDHOUSE_SERVICES:
        timer_name = _timer_unit(service)
        enabled = _systemctl("is-enabled", timer_name)
        if enabled == "unknown":
            warnings.append(f"Cannot read enabled state of {timer_name}")
            continue
        if enabled != "enabled":
            logger.debug("Timer %s is %s, not expected to run", timer_name, enabled)
            continue

        checked += 1
        active = _systemctl("is-active", timer_name)
        if active != "active":
            failures.append(f"Timer {timer_name} is enabled but {active}")

    for service in BOOT_SERVICES:
        unit = _timer_unit(service).replace(".timer", ".service")
        if _systemctl("is-failed", unit) == "failed":
            failures.append(f"Boot unit {unit} failed: check the pump state")

    checked += _check_long_running(failures)

    if not failures:
        logger.info("All %d enabled systemd timers and services are active", checked)

    return failures, warnings


def _check_long_running(failures: list) -> int:
    """Check the long-running services; returns how many were checked."""
    checked = 0
    long_running = STAGING_LONG_RUNNING_SERVICES if _is_staging() else LONG_RUNNING_SERVICES
    for unit in (_timer_unit(service).replace(".timer", ".service") for service in long_running):
        if _systemctl("is-enabled", unit) == "enabled":
            checked += 1
            active = _systemctl("is-active", unit)
            if active != "active":
                failures.append(f"Service {unit} is enabled but {active}")
        elif _is_staging() and _systemctl("is-failed", unit) == "failed":
            # Staging starts its logger by hand, never enables it
            failures.append(f"Service {unit} is not enabled and failed")
    return checked


def check_url_reachable(url: str, name: str, timeout: int = 10) -> Optional[str]:
    """Check if a URL is reachable.

    Args:
        url: URL to check
        name: Human-readable name for logging
        timeout: Request timeout in seconds

    Returns:
        Error message if unreachable, None if OK
    """
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                logger.info("%s reachable at %s", name, url)
                return None
            return f"{name} returned HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        return f"{name} returned HTTP {e.code}"
    except (urllib.error.URLError, OSError, socket.timeout) as e:
        return f"{name} unreachable at {url}: {e}"


def check_nas_reachability() -> tuple[list[str], list[str]]:
    """Check that NAS services (InfluxDB, Grafana) are reachable.

    Returns:
        Tuple of (failures, warnings)
    """
    failures: list[str] = []
    warnings: list[str] = []
    config = get_config()

    influx_url = config.influxdb_url
    influx_health = f"{influx_url}/health"
    error = check_url_reachable(influx_health, "InfluxDB")
    if error:
        failures.append(error)

    grafana_url = config.get("GRAFANA_URL")
    if grafana_url:
        grafana_health = f"{grafana_url}/api/health"
        error = check_url_reachable(grafana_health, "Grafana")
        if error:
            warnings.append(error)
    else:
        logger.info("GRAFANA_URL not configured, skipping Grafana check")

    return failures, warnings


def _check_manifest_freshness(
    nas_host: str,
    nas_user: str,
    nas_ssh_key: str,
    manifest_path: str,
    label: str,
) -> tuple[list[str], list[str]]:
    """Check a single backup manifest's freshness via SSH.

    Args:
        nas_host: NAS hostname or IP
        nas_user: NAS SSH user
        nas_ssh_key: Path to SSH private key
        manifest_path: Full path to backup_manifest.json on NAS
        label: Human-readable label (e.g. "Pi backup", "NAS backup")

    Returns:
        Tuple of (failures, warnings)
    """
    failures: list[str] = []
    warnings: list[str] = []

    try:
        result = subprocess.run(
            [
                "ssh",
                "-i",
                nas_ssh_key,
                "-o",
                "StrictHostKeyChecking=accept-new",
                "-o",
                "ConnectTimeout=10",
                f"{nas_user}@{nas_host}",
                f"cat {manifest_path}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if result.returncode != 0:
            failures.append(f"Cannot read {label} manifest from NAS: {result.stderr.strip()}")
            return failures, warnings

        manifest = json.loads(result.stdout)
        timestamp_str = manifest.get("timestamp")
        if not timestamp_str:
            failures.append(f"{label} manifest has no timestamp field")
            return failures, warnings

        backup_time = datetime.fromisoformat(timestamp_str)
        age_hours = (datetime.now(timezone.utc) - backup_time).total_seconds() / 3600

        if age_hours > 48:
            failures.append(f"{label} is {age_hours:.0f}h old (last: {timestamp_str})")
        elif age_hours > 26:
            warnings.append(f"{label} is {age_hours:.0f}h old (last: {timestamp_str})")
        else:
            logger.info("%s OK: %.0fh old", label, age_hours)

    except subprocess.TimeoutExpired:
        warnings.append(f"SSH to NAS timed out checking {label} freshness")
    except (json.JSONDecodeError, KeyError, ValueError) as e:
        failures.append(f"Cannot parse {label} manifest: {e}")
    except FileNotFoundError:
        warnings.append(f"SSH not available, cannot check {label} freshness")

    return failures, warnings


def check_backup_freshness() -> tuple[list[str], list[str]]:
    """Check that Pi and NAS backups are less than 48 hours old.

    Uses SSH to read backup manifest timestamps on the NAS.

    Returns:
        Tuple of (failures, warnings)
    """
    failures: list[str] = []
    warnings: list[str] = []
    config = get_config()

    nas_host = config.get("BACKUP_NAS_HOST")
    nas_user = config.get("BACKUP_NAS_USER")
    nas_ssh_key = config.get("BACKUP_NAS_SSH_KEY")
    nas_path = config.get("BACKUP_NAS_PATH")

    if not all([nas_host, nas_user, nas_ssh_key, nas_path]):
        logger.info("Backup config not set, skipping backup freshness check")
        return failures, warnings

    # Check Pi backup freshness
    pi_f, pi_w = _check_manifest_freshness(
        nas_host,
        nas_user,
        nas_ssh_key,
        f"{nas_path}/latest/backup_manifest.json",
        "Pi backup",
    )
    failures.extend(pi_f)
    warnings.extend(pi_w)

    # Check NAS backup freshness
    nas_backup_path = config.get("BACKUP_NAS_LOCAL_PATH")
    if nas_backup_path:
        nas_f, nas_w = _check_manifest_freshness(
            nas_host,
            nas_user,
            nas_ssh_key,
            f"{nas_backup_path}/latest/backup_manifest.json",
            "NAS backup",
        )
        failures.extend(nas_f)
        warnings.extend(nas_w)

    return failures, warnings


def dispatch_alert(
    config: object,
    hostname: str,
    failures: list[str],
    warnings: list[str],
) -> bool:
    """Mail the problems unless the same set was mailed recently.

    Returns:
        True if an email was sent
    """
    api_key = config.get("RESEND_API_KEY")  # type: ignore[attr-defined]
    to_email = config.get("ALERT_EMAIL_TO")  # type: ignore[attr-defined]
    from_email = config.get(  # type: ignore[attr-defined]
        "ALERT_EMAIL_FROM", "RedHouse <alerts@resend.dev>"
    )

    if not api_key:
        logger.error("RESEND_API_KEY not configured, cannot send alert")
        return False
    if not to_email:
        logger.error("ALERT_EMAIL_TO not configured, cannot send alert")
        return False

    fingerprint = alert_fingerprint(failures, warnings)
    if not should_send_alert(fingerprint):
        logger.info("Same problems already mailed within %dh, not repeating", ALERT_REPEAT_HOURS)
        return False

    severity = "FAILURE" if failures else "WARNING"
    sent = send_alert_email(
        api_key=api_key,
        to_email=to_email,
        subject=f"[RedHouse {severity}] {hostname}: health check alert",
        body=format_alert_body(hostname, failures, warnings),
        from_email=from_email,
    )
    if sent:
        record_alert_sent(fingerprint)
    else:
        logger.error("Failed to send alert email to %s", to_email)
    return sent


def check_influxdb() -> tuple[list[str], list[str]]:
    """Warn when InfluxDB is degrading towards write timeouts."""
    from src.common.influx_client import InfluxClient

    config = get_config()
    try:
        influx = InfluxClient(config)
    except Exception as e:
        return [f"Cannot open InfluxDB client: {e}"], []
    try:
        return check_influxdb_performance(influx, config.influxdb_url, config.influxdb_token)
    finally:
        try:
            influx.client.close()
        except Exception:
            pass


def run_health_check() -> int:
    """Run all health checks and send alert email if problems found.

    Returns:
        0 if all checks pass, 1 if there are failures, 2 if warnings only
    """
    config = get_config()
    hostname = platform.node()

    all_failures: list[str] = []
    all_warnings: list[str] = []

    checks = [
        ("disk space", check_disk_space),
        ("systemd services", check_systemd_services),
        ("NAS reachability", check_nas_reachability),
        ("backup freshness", check_backup_freshness),
        ("InfluxDB performance", check_influxdb),
    ]

    for check_name, check_fn in checks:
        logger.info("Checking %s...", check_name)
        try:
            failures, warnings = check_fn()
            all_failures.extend(failures)
            all_warnings.extend(warnings)
        except Exception as e:
            all_failures.append(f"Check '{check_name}' crashed: {e}")
            logger.exception("Check '%s' raised an exception", check_name)

    if all_failures or all_warnings:
        logger.warning(
            "Health check found %d failures, %d warnings",
            len(all_failures),
            len(all_warnings),
        )
        dispatch_alert(config, hostname, all_failures, all_warnings)
    else:
        logger.info("All health checks passed")

    if all_failures:
        return 1
    if all_warnings:
        return 2
    return 0


def main() -> int:
    """Entry point for health check."""
    logger.info("Starting health check")
    try:
        return run_health_check()
    except Exception as e:
        logger.exception("Health check failed with unexpected error: %s", e)
        return 1


if __name__ == "__main__":
    sys.exit(main())
