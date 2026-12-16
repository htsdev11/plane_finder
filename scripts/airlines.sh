#!/bin/bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PYTHON="$ROOT/venv/bin/python"
mkdir -p logs
exec 9>"logs/airlines.lock"
if ! flock -n 9; then
    echo '[SKIPPED] Airline ingestion already running'
    exit 0
fi
export PYTHONUNBUFFERED=1
START=$SECONDS
{
    echo '=================================================='
    echo "[STARTED] Airline ingestion $(date -Is)"
    if timeout --kill-after=10s "${SCRAPER_TIMEOUT:-120}s" "$PYTHON" -m api.services.airlines_ingest "$@"; then
        echo "[SUCCESS] Duration: $((SECONDS-START))s"
    else
        rc=$?
        echo "[FAILED] exit=$rc duration=$((SECONDS-START))s"
        exit "$rc"
    fi
    echo '=================================================='
} 2>&1 | tee -a logs/airlines.log
