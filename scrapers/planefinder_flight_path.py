"""Flight path diagnostics and explicit offline legacy path replay.
Legacy path keys are preserved, not converted into absolute timestamps.
"""
import asyncio
import json
import math
from pathlib import Path
try:
    from .live_flight_details import fetch_details
    from ._common import ScraperError, base_parser, setup_logging, write_output
except ImportError:
    from live_flight_details import fetch_details
    from _common import ScraperError, base_parser, setup_logging, write_output

async def fetch_decoded(fid, hours=12, session=None):
    return (await fetch_details(fid, hours, session))['decoded']

async def scrape(fid, hours=12, session=None):
    result = await fetch_details(fid, hours, session)
    # Do not feed guessed metadata or time keys to the existing ingestion mapper.
    raise ScraperError('Flight path schema is unverified; use live_flight_details for raw diagnostics')

def replay(data, identifier):
    if not isinstance(data, dict) or data.get('success') is False:
        raise ScraperError('Invalid historical path payload')
    info, route = data.get('info'), data.get('route')
    if not isinstance(info, dict) or str(info.get('fid', '')).upper() != str(identifier).upper():
        raise ScraperError('Historical path identifier mismatch')
    if not isinstance(route, dict) or not isinstance(route.get('pos'), dict):
        raise ScraperError('Missing historical route points')
    points = []
    for key, row in route['pos'].items():
        if not isinstance(row, list) or len(row) != 5:
            raise ScraperError('Invalid historical point format')
        lat, lon, altitude, speed, extra = row
        if any(type(v) not in (float, int) or not math.isfinite(v) for v in (lat, lon)) or not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ScraperError('Invalid historical coordinates')
        points.append({'raw_time_key': key, 'latitude': lat, 'longitude': lon,
                       'altitude_raw': altitude, 'speed_raw': speed, 'extra_raw': extra})
    return {'query_identifier': str(identifier), 'historical': True,
            'coverage': 'legacy_path_replay', 'identity_verified': False,
            'absolute_timestamps_verified': False, 'total_points': len(points),
            'points': points, 'legacy_info': info}

def main():
    ap = base_parser('PlaneFinder flight path diagnostics')
    ap.add_argument('fid')
    ap.add_argument('--hours', type=int, default=12)
    ap.add_argument('--only', choices=['info', 'route'])
    ap.add_argument('--input-file')
    args = ap.parse_args()
    setup_logging(args.verbose)
    try:
        if args.only:
            raise ScraperError('--only is unavailable until the flightpath schema is verified')
        if args.input_file:
            path = Path(args.input_file)
            result = replay(json.loads(path.read_text(encoding='utf-8')), args.fid)
            result['provenance'] = {'mode': 'historical_replay', 'file': path.name}
        else:
            result = asyncio.run(fetch_details(args.fid, args.hours))
        write_output(result, args.output)
    except (ValueError, OSError, RuntimeError, ScraperError) as exc:
        ap.exit(1, f'[ERROR] {exc}\n')

if __name__ == '__main__':
    main()
