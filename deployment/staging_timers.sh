#!/bin/bash
# Enable or disable staging systemd timers, and the staging long-running
# services (never started by "start" alone: the Outdoor logger polls a
# rate-limited API, and one logger runs at a time).
#
# Usage:
#   sudo deployment/staging_timers.sh start                    # Start all
#   sudo deployment/staging_timers.sh stop                     # Stop all
#   sudo deployment/staging_timers.sh start temperature        # Start one
#   sudo deployment/staging_timers.sh stop temperature         # Stop one
#   sudo deployment/staging_timers.sh start airvisual-outdoor  # Start the logger
#   sudo deployment/staging_timers.sh stop airvisual-outdoor   # Stop the logger
#   sudo deployment/staging_timers.sh status                   # Show status

set -e

# Check if running as root
if [ "$EUID" -ne 0 ]; then
    echo "ERROR: This script must be run as root (use sudo)"
    exit 1
fi

ACTION="${1:-status}"
SPECIFIC="${2:-}"

TIMERS=(
    "temperature"
    "weather"
    "spot-prices"
    "checkwatt"
    "shelly-em3"
    "windpower"
    "pinglogger"
    "aggregate-emeters-5min"
    "aggregate-analytics-15min"
    "aggregate-analytics-1hour"
    "aggregate-network-1hour"
    "solar-prediction"
    "generate-program"
    "execute-program"
    "pre-pulse"
    "garage-heater"
    "power-cap"
    "load-guard"
    "car-tip"
    "hot-water"
    "pump-health"
    "health-check"
    "program-check"
    "program-fallback"
    "backup"
)

# Long running, no timer. Started and stopped by name, and stopped by "stop"
# with no argument. Each has a production twin of the same name.
SERVICES=(
    "airvisual-outdoor"
)

# Left out of "start" with no argument, but still startable by name.
NO_AUTO_START=(
    # Collection is disabled in code, so every run does nothing.
    "temperature"
    # Every check duplicates production's, and the staging-specific one
    # reports "All 0 enabled timers". It sent 303 emails in 30 days.
    "health-check"
    # Would mail about staging programs, which nobody acts on.
    "program-check"
    "program-fallback"
    # Pings from the same Pi as production's, into no staging bucket
    "pinglogger"
)

skips_auto_start() {
    local name="$1"
    for timer in "${NO_AUTO_START[@]}"; do
        if [ "$timer" = "$name" ]; then
            return 0
        fi
    done
    return 1
}

is_service() {
    local name="$1" service
    for service in "${SERVICES[@]}"; do
        if [ "$service" = "$name" ]; then
            return 0
        fi
    done
    return 1
}

validate_timer_name() {
    local name="$1"
    for timer in "${TIMERS[@]}"; do
        if [ "$timer" = "$name" ]; then
            return 0
        fi
    done
    echo "ERROR: Unknown timer '$name'"
    echo ""
    echo "Available timers:"
    for timer in "${TIMERS[@]}"; do
        echo "  $timer"
    done
    echo ""
    echo "Available services:"
    for service in "${SERVICES[@]}"; do
        echo "  $service"
    done
    exit 1
}

# Exit 0 when production's twin is enabled or running. Starting the staging
# one then would stop it (Conflicts=) and split the rate limit of the device.
production_twin_runs() {
    systemctl is-enabled -q "redhouse-$1.service" 2>/dev/null \
        || systemctl is-active -q "redhouse-$1.service" 2>/dev/null
}

start_service() {
    if production_twin_runs "$1"; then
        echo "ERROR: redhouse-$1.service is enabled or running in production"
        echo "Stop and disable it first, or leave the staging one stopped"
        return 1
    fi
    systemctl start "redhouse-staging-$1.service"
    echo "[OK] Started redhouse-staging-$1.service"
}

case "$ACTION" in
    start)
        if [ -n "$SPECIFIC" ] && is_service "$SPECIFIC"; then
            start_service "$SPECIFIC"
        elif [ -n "$SPECIFIC" ]; then
            validate_timer_name "$SPECIFIC"
            systemctl start "redhouse-staging-${SPECIFIC}.timer"
            echo "[OK] Started redhouse-staging-${SPECIFIC}.timer"
        else
            for timer in "${TIMERS[@]}"; do
                if skips_auto_start "$timer"; then
                    echo "  [SKIP] redhouse-staging-${timer}.timer (does nothing in staging)"
                    continue
                fi
                systemctl start "redhouse-staging-${timer}.timer" 2>/dev/null \
                    && echo "  [OK] redhouse-staging-${timer}.timer" \
                    || echo "  [SKIP] redhouse-staging-${timer}.timer (not installed)"
            done
        fi
        ;;
    stop)
        if [ -n "$SPECIFIC" ] && is_service "$SPECIFIC"; then
            systemctl stop "redhouse-staging-${SPECIFIC}.service"
            echo "[OK] Stopped redhouse-staging-${SPECIFIC}.service"
        elif [ -n "$SPECIFIC" ]; then
            validate_timer_name "$SPECIFIC"
            systemctl stop "redhouse-staging-${SPECIFIC}.timer"
            echo "[OK] Stopped redhouse-staging-${SPECIFIC}.timer"
        else
            for service in "${SERVICES[@]}"; do
                systemctl stop "redhouse-staging-${service}.service" 2>/dev/null \
                    && echo "  [OK] redhouse-staging-${service}.service" \
                    || echo "  [SKIP] redhouse-staging-${service}.service (not running)"
            done
            for timer in "${TIMERS[@]}"; do
                systemctl stop "redhouse-staging-${timer}.timer" 2>/dev/null \
                    && echo "  [OK] redhouse-staging-${timer}.timer" \
                    || echo "  [SKIP] redhouse-staging-${timer}.timer (not running)"
            done
        fi
        ;;
    status)
        systemctl list-timers redhouse-staging-* --no-pager 2>/dev/null || echo "No staging timers active"
        for service in "${SERVICES[@]}"; do
            echo "redhouse-staging-${service}.service: $(systemctl is-active "redhouse-staging-${service}.service" 2>/dev/null || true)"
        done
        ;;
    *)
        echo "Usage: $0 {start|stop|status} [timer-name|service-name]"
        echo ""
        echo "Examples:"
        echo "  $0 start                    # Start all staging timers"
        echo "  $0 stop                     # Stop all staging timers"
        echo "  $0 start temperature        # Start just temperature"
        echo "  $0 stop temperature         # Stop just temperature"
        echo "  $0 start airvisual-outdoor  # Start the staging Outdoor logger"
        echo "  $0 status                   # Show active staging timers"
        exit 1
        ;;
esac
