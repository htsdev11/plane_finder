
#!/bin/bash

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

LOG_DIR="$PROJECT_DIR/logs"

mkdir -p "$LOG_DIR"

chmod +x "$PROJECT_DIR/scripts/live_flights.sh"
chmod +x "$PROJECT_DIR/scripts/airports.sh"

(
    crontab -l 2>/dev/null | \
        grep -vE '# plan_tracker_(live|airports)$' || true

    # Live flights - every minute
    echo "* * * * * /bin/bash \"$PROJECT_DIR/scripts/live_flights.sh\" >> \"$LOG_DIR/cron.log\" 2>&1 # plan_tracker_live"

    # Airports - every Sunday at 3 AM
    echo "0 3 * * 0 /bin/bash \"$PROJECT_DIR/scripts/airports.sh\" >> \"$LOG_DIR/cron.log\" 2>&1 # plan_tracker_airports"

) | crontab -

echo "=================================================="
echo "[SUCCESS] Cron jobs installed successfully."
echo "=================================================="

crontab -l
