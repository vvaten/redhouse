#!/bin/bash
# RedHouse Staging Deployment Script
#
# Deploys code to /opt/redhouse-staging for testing.
# Does NOT enable systemd timers (manual testing only). A staging logger that
# ran before the update is stopped for it and started again after.
# Copies latest production data to staging buckets.
#
# Usage:
#   sudo deployment/deploy_staging.sh                    # Deploy main
#   sudo deployment/deploy_staging.sh feature/my-change  # Deploy branch

set -e

DEPLOY_DIR=/opt/redhouse-staging
VENV_DIR=$DEPLOY_DIR/venv
REPO_URL=git@github.com:vvaten/redhouse.git
BRANCH="${1:-main}"

echo "=================================================="
echo "RedHouse Staging Deployment"
echo "=================================================="
echo "Branch: $BRANCH"
echo "Target: $DEPLOY_DIR"
echo ""

# Check if running as root
if [ "$EUID" -ne 0 ]; then
    echo "ERROR: This script must be run as root (use sudo)"
    exit 1
fi

# The timers on local time fire by the host zone
HOST_TIMEZONE=$(timedatectl show -p Timezone --value)
if [ "$HOST_TIMEZONE" != "Europe/Helsinki" ]; then
    echo "ERROR: Host timezone is '$HOST_TIMEZONE', expected Europe/Helsinki"
    exit 1
fi

# --- Stop any running staging timers for the duration ---
# A timer firing during git reset imports half-updated code. Restore
# on any exit, so a failed test run does not leave staging stopped.
RUNNING_TIMERS=$(systemctl list-units --state=active --plain --no-legend \
    'redhouse-staging-*.timer' 2>/dev/null | awk '{print $1}')

# Long-running staging services, by their name in staging_timers.sh
RUNNING_SERVICES=""
for service in airvisual-outdoor; do
    if systemctl is-active -q "redhouse-staging-$service.service"; then
        RUNNING_SERVICES="$RUNNING_SERVICES $service"
    fi
done

# Set at the end: a logger stopped for an update that failed stays stopped
DEPLOY_OK=false

restore_timers() {
    if [ -z "$RUNNING_TIMERS" ] && [ -z "$RUNNING_SERVICES" ]; then
        return
    fi
    echo ""
    echo "Restarting the staging timers and services that were running..."
    for timer in $RUNNING_TIMERS; do
        systemctl start "$timer" && echo "  [OK] $timer"
    done
    # Refuses while production's twin is enabled; that must not stop production's
    for service in $RUNNING_SERVICES; do
        if [ "$DEPLOY_OK" != true ]; then
            echo "  [WARN] staging $service stays stopped: the deploy did not finish"
            continue
        fi
        bash "$DEPLOY_DIR/deployment/staging_timers.sh" start "$service" \
            || echo "  [WARN] staging $service stays stopped"
    done
}
trap restore_timers EXIT

if [ -n "$RUNNING_SERVICES" ]; then
    echo "Stopping running staging services for the update..."
    for service in $RUNNING_SERVICES; do
        systemctl stop "redhouse-staging-$service.service" && echo "  [OK] stopped $service"
    done
    echo ""
fi

if [ -n "$RUNNING_TIMERS" ]; then
    echo "Stopping running staging timers for the update..."
    for timer in $RUNNING_TIMERS; do
        systemctl stop "$timer" && echo "  [OK] stopped $timer"
    done
    echo ""
fi

# The shared folder of the Outdoor logger: its lock and its rate state. Its
# path is read from config.yaml, the one place that names it. The staging
# unit keeps this path (it is outside /opt), so both loggers share the folder.
create_shared_dir() {
    local shared_dir
    shared_dir=$(sudo -u pi "$VENV_DIR/bin/python" -I -c \
        'import sys, yaml; print(yaml.safe_load(open(sys.argv[1]))["air_quality"]["shared_dir"])' \
        "$DEPLOY_DIR/config/config.yaml")
    case "$shared_dir" in
        /*) ;;
        *)
            echo "[FAIL] air_quality.shared_dir '$shared_dir' in config.yaml is not absolute"
            exit 1
            ;;
    esac
    install -d -o pi -g pi "$shared_dir"
    echo "[OK] $shared_dir"
}

# --- Initial setup or update ---

if [ -d "$DEPLOY_DIR/.git" ]; then
    echo "[UPDATE] Updating staging installation..."
    cd "$DEPLOY_DIR"

    # Stash local changes if any
    local_stash=$(sudo -u pi git stash 2>&1) || true
    if echo "$local_stash" | grep -q "Saved working directory"; then
        echo "[WARN] Local changes stashed: $local_stash"
    fi

    sudo -u pi git fetch origin
    # Reset to requested branch to avoid merge conflicts in staging
    sudo -u pi git checkout "$BRANCH" 2>/dev/null || sudo -u pi git checkout -b "$BRANCH" "origin/$BRANCH"
    sudo -u pi git reset --hard "origin/$BRANCH"
    echo "[OK] Reset to origin/$BRANCH"
else
    echo "[INSTALL] Fresh staging installation..."
    mkdir -p "$DEPLOY_DIR"
    chown pi:pi "$DEPLOY_DIR"
    sudo -u pi git clone "$REPO_URL" "$DEPLOY_DIR"
    cd "$DEPLOY_DIR"
    if [ "$BRANCH" != "main" ]; then
        sudo -u pi git checkout -b "$BRANCH" "origin/$BRANCH"
    fi
    echo "[OK] Repository cloned (branch: $BRANCH)"
fi

# --- Create/update virtual environment ---

echo ""
echo "Setting up Python virtual environment..."
if [ ! -d "$VENV_DIR" ]; then
    sudo -u pi python3 -m venv "$VENV_DIR"
    echo "[OK] Virtual environment created"
else
    echo "[OK] Virtual environment exists"
fi

echo "Installing Python dependencies..."
sudo -u pi "$VENV_DIR/bin/pip" install --quiet --upgrade pip
sudo -u pi "$VENV_DIR/bin/pip" install --quiet -r requirements.txt
echo "[OK] Dependencies installed"

# --- Validate configuration ---

echo ""
echo "Validating configuration..."

if [ ! -f "$DEPLOY_DIR/.env" ]; then
    echo "[FAIL] No .env file found at $DEPLOY_DIR/.env"
    echo ""
    echo "Create it manually with staging bucket names:"
    echo "  cp /opt/redhouse/.env $DEPLOY_DIR/.env"
    echo "  nano $DEPLOY_DIR/.env"
    echo "  # Set STAGING_MODE=true"
    echo "  # Change all bucket names to *_staging"
    exit 1
fi

# Verify STAGING_MODE is enabled. On a failure the timers stay stopped:
# restarted, they would run the new code with this .env.
if ! grep -q "STAGING_MODE=true" "$DEPLOY_DIR/.env"; then
    echo "[FAIL] STAGING_MODE is not set to true in $DEPLOY_DIR/.env"
    echo "This would write to production buckets from staging!"
    echo "Fix: Set STAGING_MODE=true in $DEPLOY_DIR/.env"
    echo "The staging timers stay stopped until a deploy passes"
    RUNNING_TIMERS=""
    RUNNING_SERVICES=""
    exit 1
fi

if ! sudo -u pi "$VENV_DIR/bin/python" -I scripts/validate_env.py "$DEPLOY_DIR/.env"; then
    echo "[FAIL] $DEPLOY_DIR/.env is not a valid staging configuration"
    echo "The staging timers stay stopped until a deploy passes"
    RUNNING_TIMERS=""
    RUNNING_SERVICES=""
    exit 1
fi

if [ ! -f "$DEPLOY_DIR/config/sensors.yaml" ]; then
    if [ -f "/opt/redhouse/config/sensors.yaml" ]; then
        echo "[INFO] Copying sensors.yaml from production..."
        cp /opt/redhouse/config/sensors.yaml "$DEPLOY_DIR/config/sensors.yaml"
        chown pi:pi "$DEPLOY_DIR/config/sensors.yaml"
        echo "[OK] config/sensors.yaml copied"
    else
        echo "[FAIL] No config/sensors.yaml found"
        echo "Copy sensors.yaml.example and configure with real sensor IDs"
        exit 1
    fi
fi

echo "[OK] .env (STAGING_MODE=true) and config/sensors.yaml exist"

# --- Run unit tests ---

echo ""
echo "Running unit tests..."
if sudo -u pi "$VENV_DIR/bin/pytest" tests/unit/ -v --tb=short; then
    echo "[OK] All tests passed"
else
    echo "[FAIL] Tests failed - deployment aborted"
    # The timers restart on the old code, as before; the logger stays stopped
    RUNNING_SERVICES=""
    exit 1
fi

# --- Create log directory ---

mkdir -p /var/log/redhouse
chown pi:pi /var/log/redhouse

create_shared_dir

# --- Generate staging systemd units (installed but NOT enabled) ---

echo ""
"$DEPLOY_DIR/deployment/generate_staging_systemd.sh"

# --- Fill gaps in the staging buckets from production ---

echo ""
echo "Filling gaps in the staging data of the last 2 days from production..."
if sudo -u pi "$VENV_DIR/bin/python" -u deployment/copy_production_to_staging.py --days 2; then
    echo "[OK] Staging data gaps filled"
else
    echo "[WARN] Data copy failed (non-fatal, staging may have stale data)"
fi

# --- Done ---

DEPLOY_OK=true

echo ""
echo "=================================================="
echo "Staging Deployment Complete!"
echo "=================================================="
echo ""
echo "To test manually:"
echo "  cd $DEPLOY_DIR"
echo "  source venv/bin/activate"
echo "  python collect_temperatures.py --dry-run --verbose"
echo "  python generate_heating_program_v2.py --dry-run"
echo ""
echo "Staging timers (not enabled by default):"
echo "  sudo deployment/staging_timers.sh start             # Start all"
echo "  sudo deployment/staging_timers.sh start temperature  # Start one"
echo "  sudo deployment/staging_timers.sh stop               # Stop all"
echo "  sudo deployment/staging_timers.sh status             # Show active"
echo ""
echo "Staging Outdoor logger (refused while production's is enabled):"
echo "  sudo deployment/staging_timers.sh start airvisual-outdoor"
echo ""
echo "Staging data gaps of the last 2 days are filled from production."
echo "To fill again: python deployment/copy_production_to_staging.py --days 1"
echo "To overwrite:  python deployment/copy_production_to_staging.py --days 2 --overwrite"
