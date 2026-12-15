#!/bin/bash
set -euo pipefail
exec bash "$(dirname "${BASH_SOURCE[0]}")/run_scraper.sh" radarbox_past_flights "$@"
