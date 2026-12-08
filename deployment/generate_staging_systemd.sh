#!/bin/bash
# Generate staging systemd service and timer files from production ones.
#
# Transforms /opt/redhouse -> /opt/redhouse-staging and
# redhouse-* -> redhouse-staging-* in unit names.
#
# Output goes to /etc/systemd/system/ but units are NOT enabled.
#
# Usage:
#   sudo deployment/generate_staging_systemd.sh

set -e

# Check if running as root
if [ "$EUID" -ne 0 ]; then
    echo "ERROR: This script must be run as root (use sudo)"
    exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SOURCE_DIR="$SCRIPT_DIR/systemd"
GENERATED=0

echo "Generating staging systemd units from production templates..."

for src_file in "$SOURCE_DIR"/redhouse-*.service "$SOURCE_DIR"/redhouse-*.timer; do
    [ -f "$src_file" ] || continue

    filename=$(basename "$src_file")
    # The sensors report to one port, which production's receiver holds
    if [ "$filename" = "redhouse-shelly-ht.service" ]; then
        continue
    fi
    # The Pro logger runs in production only: its position file follows the Pro's files
    if [ "$filename" = "redhouse-airvisual-pro.service" ]; then
        continue
    fi
    # redhouse-temperature.service -> redhouse-staging-temperature.service
    staging_name="${filename/redhouse-/redhouse-staging-}"

    # Use precise path replacement to avoid double-staging if run twice.
    # Replace /opt/redhouse/ (with trailing slash) and /opt/redhouse at end of line.
    sed \
        -e 's|/opt/redhouse/|/opt/redhouse-staging/|g' \
        -e 's|/opt/redhouse$|/opt/redhouse-staging|g' \
        -e 's|SyslogIdentifier=redhouse-|SyslogIdentifier=redhouse-staging-|g' \
        -e 's|RuntimeDirectory=redhouse-|RuntimeDirectory=redhouse-staging-|g' \
        -e 's|Description=RedHouse |Description=RedHouse Staging |g' \
        "$src_file" > "/etc/systemd/system/$staging_name"

    # One Outdoor logger at a time: the staging unit stops the production one
    # when it starts. The production unit names the staging one instead.
    if [ "$staging_name" = "redhouse-staging-airvisual-outdoor.service" ]; then
        sed -i \
            -e 's|^Conflicts=.*|Conflicts=redhouse-airvisual-outdoor.service|' \
            -e 's|^After=redhouse-staging-airvisual-outdoor.service$|After=redhouse-airvisual-outdoor.service|' \
            "/etc/systemd/system/$staging_name"
    fi

    # Staging must not share production's minute. Match any minute, not
    # a literal, or changing production silently stops the offset and
    # the two converge again. :10/15 is clear of every other job.
    if [ "$staging_name" = "redhouse-staging-health-check.timer" ]; then
        sed -i -E 's|OnCalendar=\*:[0-9]{1,2}/15|OnCalendar=*:10/15|' \
            "/etc/systemd/system/$staging_name"
    fi

    GENERATED=$((GENERATED + 1))
done

systemctl daemon-reload

echo "[OK] Generated $GENERATED staging systemd units (not enabled)"
echo ""
echo "Control with: sudo deployment/staging_timers.sh start|stop|status"
