
#!/bin/bash

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PYTHON="$PROJECT_DIR/venv/bin/python"
LOG_DIR="$PROJECT_DIR/logs"
LOG_FILE="$LOG_DIR/live_flights.log"

mkdir -p "$LOG_DIR"

cd "$PROJECT_DIR"

export PYTHONUNBUFFERED=1

# Prevent overlapping executions.
exec 9>"$LOG_DIR/live_flights.lock"

if ! flock -n 9; then
    echo "[SKIPPED] Live flights scraper is already running."
    exit 0
fi

START_TIME=$(date +%s)

{
    echo "=================================================="
    echo "[STARTED] Live Flights Scraper"
    echo "Date: $(date '+%Y-%m-%d %H:%M:%S')"
    echo "=================================================="

    if "$PYTHON" manage.py shell -c "
import asyncio

from scrapers.live_flights import scrape_live_flights
from api.services.live_flights_ingest import save_live_flights

bounds = '23.5,60.8,37.1,77.9'

print('[INFO] Fetching live flights...')

data = asyncio.run(scrape_live_flights(bounds))

print('[INFO] Scraping completed.')
print('[INFO] Saving data into database...')

stats = save_live_flights(data)

print()
print('--------------- SCRAPER SUMMARY ----------------')
print('Total received       :', stats.get('total_received', 0))
print('Processed            :', stats.get('processed', 0))
print('Skipped              :', stats.get('skipped', 0))
print('Failed               :', stats.get('failed', 0))
print('New aircraft         :', stats.get('aircraft_created', 0))
print('Existing aircraft    :', stats.get('aircraft_existing', 0))
print('New flights          :', stats.get('flights_created', 0))
print('Matched flights      :', stats.get('flights_matched', 0))
print('New positions        :', stats.get('positions_created', 0))
print('Existing positions   :', stats.get('positions_existing', 0))
print('------------------------------------------------')

if stats.get('failed', 0):
    print('[ERROR] Some records failed to save.')
    raise SystemExit(1)

print('[SUCCESS] Live flights processed successfully.')
"; then

        END_TIME=$(date +%s)
        DURATION=$((END_TIME - START_TIME))

        echo "Execution time: ${DURATION} seconds"
        echo "Completed: $(date '+%Y-%m-%d %H:%M:%S')"
        echo "=================================================="

    else
        echo "[FAILED] Live flights scraper failed."
        echo "Failed at: $(date '+%Y-%m-%d %H:%M:%S')"
        exit 1
    fi

} 2>&1 | tee -a "$LOG_FILE"
