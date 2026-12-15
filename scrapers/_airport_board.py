"""Shared airport board parsing. Historical replay is explicit, never a live fallback."""
import json
import re
from pathlib import Path

try:
    from ._common import ScraperError, browser_parser, setup_logging, write_output
except ImportError:
    from _common import ScraperError, browser_parser, setup_logging, write_output

KINDS = ('arrivals', 'departures')


def validate_airport(code):
    if not isinstance(code, str) or not re.fullmatch(r'[A-Z]{3}', code.strip().upper()):
        raise ScraperError('Expected a three-letter IATA airport code')
    return code.strip().upper()


def parse_board(data, airport_iata, kind, *, historical=False):
    airport_iata = validate_airport(airport_iata)
    if kind not in KINDS:
        raise ValueError('Invalid board kind')
    if not isinstance(data, dict) or data.get('success') is False:
        raise ScraperError('Unsuccessful or invalid airport board response')
    if historical:
        if data.get('airport_iata') != airport_iata:
            raise ScraperError('Historical snapshot airport mismatch')
        payload = data
    else:
        payload = data.get('payload')
    if not isinstance(payload, dict) or not isinstance(payload.get(kind), list):
        raise ScraperError(f'Missing or invalid {kind} collection')
    rows = payload[kind]
    if historical and data.get(f'total_{kind}') != len(rows):
        raise ScraperError('Historical snapshot count mismatch')
    for i, row in enumerate(rows):
        if not isinstance(row, dict):
            raise ScraperError(f'{kind} row {i}: expected object')
        for field in ('id', 'flightNumber', 'airport', 'airlineCode'):
            if not isinstance(row.get(field), str) or not row[field].strip():
                raise ScraperError(f'{kind} row {i}: invalid {field}')
        for field in ('scheduledTime', 'estimatedTime', 'actualTime', 'bestTime', 'offset'):
            value = row.get(field)
            if value is not None and type(value) is not int:
                raise ScraperError(f'{kind} row {i}: invalid {field}')
        if type(row.get('cancelled')) is not bool:
            raise ScraperError(f'{kind} row {i}: invalid cancelled flag')
    return {'airport_iata': airport_iata, f'total_{kind}': len(rows), kind: rows,
            'source': 'planefinder', 'coverage': 'airport_board',
            'historical': historical}


def fetch_board(airport_iata, browser=None, headless=True):
    airport_iata = validate_airport(airport_iata)
    if browser is None:
        try:
            from ._browser import PlaneFinderBrowser
        except ImportError:
            from _browser import PlaneFinderBrowser
        with PlaneFinderBrowser(headless=headless) as b:
            return fetch_board(airport_iata, browser=b, headless=headless)
    page = f'https://planefinder.net/airport/{airport_iata}'
    browser.warmup(page)
    return browser.fetch_json(f'https://planefinder.net/api/airport/times/{airport_iata}', referer=page)


def scrape_board(airport_iata, kind, browser=None, headless=True):
    return parse_board(fetch_board(airport_iata, browser, headless), airport_iata, kind)


def scrape_both(airport_iata, browser=None, headless=True):
    data = fetch_board(airport_iata, browser, headless)
    a = parse_board(data, airport_iata, 'arrivals')
    d = parse_board(data, airport_iata, 'departures')
    return {**a, **d}


def replay(path, airport_iata, kind):
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    result = parse_board(data, airport_iata, kind, historical=True)
    result['provenance'] = {'mode': 'historical_replay', 'file': Path(path).name}
    return result


def cli(kind):
    ap = browser_parser(f'PlaneFinder airport {kind}')
    ap.add_argument('airport', nargs='?', default='JFK')
    ap.add_argument('--input-file', help='Explicit historical replay; no network request')
    args = ap.parse_args()
    setup_logging(args.verbose)
    result = (replay(args.input_file, args.airport, kind) if args.input_file else
              scrape_board(args.airport, kind, headless=args.headless))
    write_output(result, args.output)
