#!/usr/bin/env python3
"""Basic airport reference details from the PlaneFinder CDN, not search API."""
import asyncio
import json
import math
import re
from datetime import datetime, timezone
from pathlib import Path

try:
    from ._common import ScraperError, browser_parser, setup_logging, write_output
    from .planefinder_airports_list import scrape as scrape_airports
except ImportError:
    from _common import ScraperError, browser_parser, setup_logging, write_output
    from planefinder_airports_list import scrape as scrape_airports

ROOT = Path(__file__).resolve().parent.parent


def parse(data, airport_iata):
    if not isinstance(airport_iata, str) or not re.fullmatch(r'[A-Z]{3}', airport_iata.strip().upper()):
        raise ScraperError('Expected a three-letter IATA code')
    code = airport_iata.strip().upper()
    if not isinstance(data, dict) or data.get('success') is not True:
        raise ScraperError('Airport list response unsuccessful')
    rows = data.get('payload')
    if not isinstance(rows, list) or not rows:
        raise ScraperError('Missing or empty airport list')
    matches = [r for r in rows if isinstance(r, list) and len(r) == 13
               and isinstance(r[3], str) and r[3].strip().upper() == code]
    if len(matches) != 1:
        raise ScraperError(f'Expected one airport for {code}; found {len(matches)}')
    row = matches[0]
    for value, limit in ((row[5], 90), (row[6], 180)):
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or abs(value) > limit:
            raise ScraperError('Invalid airport coordinates')
    airport = dict(zip(('name', 'city', 'country', 'iata', 'icao', 'latitude', 'longitude'), row[:7]))
    airport.update(timezone_name=row[11], country_code=row[12])
    return {'airport_iata': code, 'airport': airport,
            'details': [{'type': 'airport', 'data': airport}],
            'source': 'planefinder_cdn', 'details_level': 'reference_only'}


def scrape(airport_iata, browser=None, headless=True, *, input_file=None, refresh=False):
    # browser/headless retained for callers of the old synchronous interface.
    if input_file is not None and refresh:
        raise ScraperError('Choose input_file or refresh, not both')
    if refresh:
        data = asyncio.run(scrape_airports())
        provenance = {'mode': 'fresh_download', 'retrieved_at': datetime.now(timezone.utc).isoformat()}
    else:
        if input_file is None:
            files = sorted((ROOT / 'downloaded_files').glob('planefinder_airports_list_*.json'), key=lambda p: (p.stat().st_mtime, p.name), reverse=True)
            if not files:
                raise ScraperError('No airport list snapshot; run airports.sh or use --refresh')
            input_file = files[0]
        path = Path(input_file)
        with path.open(encoding='utf-8') as f:
            data = json.load(f)
        provenance = {'mode': 'local_snapshot', 'file': path.name,
                      'file_modified_at': datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()}
    result = parse(data, airport_iata)
    result['provenance'] = provenance
    return result


if __name__ == '__main__':
    ap = browser_parser('Look up basic airport details from CDN reference data (no browser)')
    ap.add_argument('airport', nargs='?', default='JFK')
    group = ap.add_mutually_exclusive_group()
    group.add_argument('--input-file', help='Existing airport list JSON')
    group.add_argument('--refresh', action='store_true', help='Download a fresh full airport list')
    args = ap.parse_args()
    setup_logging(args.verbose)
    write_output(scrape(args.airport, headless=args.headless, input_file=args.input_file,
                        refresh=args.refresh), args.output)
