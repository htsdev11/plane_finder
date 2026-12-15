#!/bin/bash
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
FID="${1:?Usage: live_flight_details.sh VERIFIED_FID [hours]}"
HOURS="${2:-12}"
mkdir -p logs downloaded_files
exec 9>logs/live_flight_details.lock
if ! flock -n 9; then echo '[SKIPPED] already running'; exit 0; fi
export PYTHONUNBUFFERED=1
START=$SECONDS
{
 echo "[STARTED] Flight details $FID"
 if timeout --kill-after=10s 60s "$ROOT/venv/bin/python" - "$FID" "$HOURS" <<'PY'
import asyncio, json, sys
from pathlib import Path
from uuid import uuid4
from scrapers.live_flight_details import scrape_flight_details
result = asyncio.run(scrape_flight_details(int(sys.argv[1]), int(sys.argv[2])))
if not result or result.get('found') is False or result.get('decoded') == {'1': 1, '2': {'1': 0}}:
    raise SystemExit('[FAILED] No flight details returned')
path = Path('downloaded_files') / f'flight_details_{uuid4().hex}.json'
path.write_text(json.dumps(result, indent=2, default=str))
print(f'Response objects: 1; output: {path} (JSON only)')
PY
 then echo "[SUCCESS] Completed in $((SECONDS-START)) seconds"; else rc=$?; echo "[FAILED] exit=$rc"; exit "$rc"; fi
} 2>&1 | tee -a logs/live_flight_details.log
