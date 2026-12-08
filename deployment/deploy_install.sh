#!/bin/bash
# RedHouse Installation Script for Raspberry Pi
# Phase 2: Install dependencies, run tests, enable services.
# Called by deploy.sh after git pull to ensure this runs the latest code.

set -e

DEPLOY_DIR=/opt/redhouse
VENV_DIR=$DEPLOY_DIR/venv

cd $DEPLOY_DIR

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

# Create/update virtual environment
echo "Setting up Python virtual environment..."
if [ ! -d "$VENV_DIR" ]; then
    sudo -u pi python3 -m venv $VENV_DIR
    echo "[OK] Virtual environment created"
else
    echo "[OK] Virtual environment exists"
fi

# Install/update dependencies
echo ""
echo "Installing Python dependencies..."
sudo -u pi $VENV_DIR/bin/pip install --upgrade pip
sudo -u pi $VENV_DIR/bin/pip install -r requirements.txt
echo "[OK] Dependencies installed"

# Validate .env configuration
echo ""
echo "Validating .env configuration..."
if [ -f "$DEPLOY_DIR/.env" ]; then
    if sudo -u pi $VENV_DIR/bin/python -u scripts/validate_env.py $DEPLOY_DIR/.env; then
        echo "[OK] Configuration is valid"
    else
        echo "[FAIL] Configuration validation failed - deployment aborted"
        echo ""
        echo "Please fix the configuration errors in $DEPLOY_DIR/.env"
        echo "See .env.example for required configuration keys"
        exit 1
    fi
else
    echo "[WARNING] No .env file found at $DEPLOY_DIR/.env"
    echo "Creating from .env.example..."
    cp $DEPLOY_DIR/.env.example $DEPLOY_DIR/.env
    chown pi:pi $DEPLOY_DIR/.env
    echo ""
    echo "[ACTION REQUIRED] Please edit $DEPLOY_DIR/.env with your configuration"
    echo "Then run this script again"
    exit 1
fi

# Validate config/sensors.yaml (PII - not in git, must exist on Pi)
echo ""
echo "Validating sensor mapping configuration..."
if [ -f "$DEPLOY_DIR/config/sensors.yaml" ]; then
    echo "[OK] config/sensors.yaml exists"
else
    echo "[WARNING] No config/sensors.yaml found"
    echo "Creating from config/sensors.yaml.example..."
    cp $DEPLOY_DIR/config/sensors.yaml.example $DEPLOY_DIR/config/sensors.yaml
    chown pi:pi $DEPLOY_DIR/config/sensors.yaml
    echo ""
    echo "[ACTION REQUIRED] Please edit $DEPLOY_DIR/config/sensors.yaml with actual sensor IDs"
    echo "Then run this script again"
    exit 1
fi

# Run tests (unit tests only, skip integration tests)
echo ""
echo "Running unit tests..."
if sudo -u pi $VENV_DIR/bin/pytest tests/unit/ -v --tb=short; then
    echo "[OK] All tests passed"
else
    echo "[FAIL] Tests failed - deployment aborted"
    exit 1
fi

# Set up Grafana alerts
echo ""
echo "Setting up Grafana data freshness alerts..."
if sudo -u pi $VENV_DIR/bin/python -u deployment/setup_grafana_alerts.py --env staging; then
    echo "[OK] Grafana alerts deployed"
else
    echo "[WARNING] Grafana alert setup failed (non-fatal, continuing deployment)"
fi

# Create log directory
echo ""
echo "Creating log directory..."
mkdir -p /var/log/redhouse
chown pi:pi /var/log/redhouse
echo "[OK] Log directory created"

# Install systemd services
echo ""
echo "Installing systemd services..."
cp deployment/systemd/*.service /etc/systemd/system/
cp deployment/systemd/*.timer /etc/systemd/system/
systemctl daemon-reload
echo "[OK] Systemd services installed"

# Enable and start timers
echo ""
echo "Enabling systemd timers..."
TIMERS=(
    "redhouse-temperature"
    "redhouse-weather"
    "redhouse-spot-prices"
    "redhouse-checkwatt"
    "redhouse-shelly-em3"
    "redhouse-windpower"
    "redhouse-pinglogger"
    "redhouse-aggregate-emeters-5min"
    "redhouse-aggregate-analytics-15min"
    "redhouse-aggregate-analytics-1hour"
    "redhouse-aggregate-network-1hour"
    "redhouse-solar-prediction"
    "redhouse-generate-program"
    "redhouse-execute-program"
    "redhouse-pre-pulse"
    "redhouse-garage-heater"
    "redhouse-power-cap"
    "redhouse-load-guard"
    "redhouse-car-tip"
    "redhouse-hot-water"
    "redhouse-pump-health"
    "redhouse-health-check"
    "redhouse-program-check"
    "redhouse-program-fallback"
    "redhouse-backup"
)

for timer in "${TIMERS[@]}"; do
    systemctl enable $timer.timer
    systemctl restart $timer.timer
    echo "[OK] Enabled $timer.timer"
done

# Long running; it needs port 8008, so wibatemp's receiver must be stopped
systemctl enable redhouse-shelly-ht.service
systemctl restart redhouse-shelly-ht.service
echo "[OK] Started redhouse-shelly-ht.service"

# redhouse-airvisual-outdoor.service is installed above but not enabled: it
# stays off until the owner's takeover by hand (deployment/README.md). So does
# redhouse-airvisual-pro.service, until the Pro's login is in .env.

# Runs once at boot; enabled, never started here
systemctl enable redhouse-pump-restore.service
echo "[OK] Enabled redhouse-pump-restore.service for boot"

# Show status
echo ""
echo "=================================================="
echo "Deployment Complete!"
echo "=================================================="
echo ""
echo "Service Status:"
systemctl list-timers redhouse-*
echo ""
echo "To view logs:"
echo "  journalctl -u redhouse-temperature.service -f"
echo "  journalctl -u redhouse-execute-program.service -f"
echo ""
echo "To stop all services:"
echo "  sudo systemctl stop redhouse-*.timer"
echo ""
