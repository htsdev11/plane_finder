#!/bin/bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PYTHON="$ROOT/venv/bin/python"
LOG_DIR="$ROOT/logs"
mkdir -p "$LOG_DIR" "$ROOT/downloaded_files"
export PYTHONUNBUFFERED=1
# Optional existing JSON path, otherwise fetch fresh data.
if (( $# > 1 )); then echo "Usage: $0 [existing-json-file]" >&2; exit 2; fi
export AIRPORT_INPUT="${1:-}"
export AIRPORT_OUTPUT="$ROOT/downloaded_files/planefinder_airports_list_$(date +%Y%m%d_%H%M%S)_$$.json"
exec 9>"$LOG_DIR/planefinder_airports_list.lock"
if ! flock -n 9; then echo '[SKIPPED] Airport import already running'; exit 0; fi
START=$SECONDS
{
    echo '=================================================='
    echo "[STARTED] Airport ingestion $(date -Is)"
    if timeout --kill-after=10s "${AIRPORT_TIMEOUT:-300}s" "$PYTHON" manage.py shell -c '
import asyncio
import json
import os
from pathlib import Path
from scrapers.planefinder_airports_list import scrape
from api.services.airports_ingest import save_airports

source = os.environ["AIRPORT_INPUT"]
if source:
    print("[INFO] Reading existing JSON:", source)
    data = json.loads(Path(source).read_text(encoding="utf-8"))
else:
    print("[INFO] Downloading airport list...")
    data = asyncio.run(scrape())
    path = Path(os.environ["AIRPORT_OUTPUT"])
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    print("[INFO] JSON saved:", path)
print("[INFO] Saving airports to PostgreSQL...")
stats = save_airports(data)
print("--------------- SCRAPER SUMMARY ----------------")
for key, label in [("total_received", "Total airports received"), ("processed", "Processed"), ("created", "New airports"), ("updated", "Updated airports"), ("unchanged", "Unchanged airports"), ("skipped", "Skipped"), ("failed", "Failed")]:
    print(f"{label:25}: {stats[key]}")
print("------------------------------------------------")
if stats["failed"] or not stats["processed"]:
    raise SystemExit(1)
'; then
        echo '[SUCCESS] Airport ingestion completed successfully.'
    else
        rc=$?
        echo "[FAILED] Airport ingestion exit=$rc duration=$((SECONDS-START))s"
        exit "$rc"
    fi
    echo "Duration: $((SECONDS-START)) seconds"
    echo "Completed: $(date -Is)"
    echo '=================================================='
} 2>&1 | tee -a "$LOG_DIR/planefinder_airports_list.log"
