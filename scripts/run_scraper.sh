
#!/bin/bash

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

cd "$ROOT"

JOB="${1:?Missing scraper module}"
shift

[[ "$JOB" =~ ^[a-z_]+$ ]] || exit 2

PYTHON="$ROOT/venv/bin/python"

LOG_DIR="$ROOT/logs"
OUTPUT_DIR="$ROOT/downloaded_files"
LOG_FILE="$LOG_DIR/$JOB.log"

mkdir -p "$LOG_DIR"

# --save-json is a runner option; do not forward it to argparse.
SAVE_JSON=false
ARGS=()
while (($#)); do
    case "$1" in
        --save-json) SAVE_JSON=true ;;
        -o|--output|--output=*|-o?*)
            echo "[ERROR] Use --save-json for persistent output with this runner" >&2
            exit 2 ;;
        --)
            # The runner owns --output; allow positional arguments after --.
            # Append its output option before the separator below.
            ARGS+=("$@")
            break ;;
        *) ARGS+=("$1") ;;
    esac
    shift
done

# Default configuration.
export PYTHONUNBUFFERED=1
export SCRAPER_HEADLESS="${SCRAPER_HEADLESS:-true}"

SCRAPER_TIMEOUT="${SCRAPER_TIMEOUT:-120}"

# Prevent overlapping executions of the same scraper.
exec 9>"$LOG_DIR/$JOB.lock"

if ! flock -n 9; then
    echo "[SKIPPED] $JOB already running"
    exit 0
fi

START=$SECONDS

# Private temporary workspace, including when validation or scraping fails.
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/plan_tracker.${JOB}.XXXXXXXX")"
trap 'rm -rf -- "$WORK_DIR"' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
OUT="$WORK_DIR/result.json"

{
    echo "=================================================="
    echo "[STARTED] $JOB"
    echo "Date: $(date '+%Y-%m-%d %H:%M:%S')"
    echo "Default headless: $SCRAPER_HEADLESS"
    echo "Timeout: ${SCRAPER_TIMEOUT}s"
    echo "=================================================="

    if timeout --kill-after=10s \
        "${SCRAPER_TIMEOUT}s" \
        "$PYTHON" -m "scrapers.$JOB" \
        --output "$OUT" "${ARGS[@]}"; then

        if "$PYTHON" \
            "$ROOT/scripts/summarize_scrape.py" \
            "$OUT"; then

            if [[ "$SAVE_JSON" == true ]]; then
                mkdir -p "$OUTPUT_DIR"
                SAVED_OUT="$OUTPUT_DIR/${JOB}_$(date +%Y%m%d_%H%M%S)_$$.json"
                # Only validated results become persistent snapshots.
                mv -- "$OUT" "$SAVED_OUT"
            fi

            echo "--------------------------------------------------"
            echo "[SUCCESS] $JOB completed successfully"
            echo "Duration: $((SECONDS - START)) seconds"
            if [[ "$SAVE_JSON" == true ]]; then
                echo "Output: $SAVED_OUT"
                echo "Storage: JSON only (no database ingestion)"
            else
                echo "Storage: temporary validation only (no persistent JSON or database ingestion)"
            fi
            echo "Completed: $(date '+%Y-%m-%d %H:%M:%S')"
            echo "=================================================="

        else

            echo "[FAILED] Missing, empty or unsuccessful result"
            exit 1

        fi

    else

        rc=$?

        if [[ "$rc" -eq 124 || "$rc" -eq 137 ]]; then

            echo "[TIMEOUT] $JOB exceeded its execution limit"

        else

            echo "[FAILED] $JOB returned exit code $rc"

        fi

        echo "Duration: $((SECONDS - START)) seconds"
        echo "Failed at: $(date '+%Y-%m-%d %H:%M:%S')"
        echo "=================================================="

        exit "$rc"

    fi

} 2>&1 | tee -a "$LOG_FILE"
