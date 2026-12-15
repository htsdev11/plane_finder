#!/usr/bin/env python3
"""
RadarBox — Historical (playback) aircraft positions in a bounding box  (plain HTTP/2, JSON)

Source : GET https://data.rb24.com/past?zoom=..&bounds=..&t=..
Used by: /api/past/  (PastFlights view)

bounds = "lat_max,lat_min,lng_min,lng_max" in the format RadarBox's web map sends
t      = unix timestamp (seconds) of the moment to replay

CLI:
    python radarbox_past_flights.py --zoom 6 --bounds "45,35,-80,-70" --t 1763500000
"""
import logging

logger = logging.getLogger(__name__)

import asyncio
from urllib.parse import urlencode

import httpx

try:
    from ._common import RADARBOX_HEADERS, ScraperError, base_parser, setup_logging, write_output
except ImportError:
    from _common import RADARBOX_HEADERS, ScraperError, base_parser, setup_logging, write_output

URL = "https://data.rb24.com/past"

_FIXED_PARAMS = [
    ("station", ""), ("aircraft", ""), ("airport", ""), ("fn", ""), ("far", ""), ("fms", ""),
    ("timestamp", "false"), ("designator", "iata"), ("showLastTrails", "true"), ("tz", "local"),
    ("vehicles", "true"), ("ff", "false"), ("os", "web"), ("adsb", "true"), ("adsbsat", "true"),
    ("asdi", "true"), ("ocea", "true"), ("mlat", "true"), ("sate", "true"), ("uat", "true"),
    ("hfdl", "true"), ("esti", "true"), ("asdex", "true"), ("flarm", "true"), ("aust", "true"),
    ("diverted", "false"), ("ground", "true"), ("onair", "true"),
    ("class[]", "?"), ("class[]", "A"), ("class[]", "B"), ("class[]", "C"),
    ("class[]", "G"), ("class[]", "H"), ("class[]", "M"),
    ("airline", ""), ("route", ""), ("squawk", ""), ("country", ""),
    ("durationFrom", "0"), ("durationTo", "14"), ("distanceFrom", "0"), ("distanceTo", "16000"),
]


async def scrape(zoom, bounds: str, t) -> dict | list:
    params = [("zoom", zoom), ("bounds", bounds), ("t", t)] + _FIXED_PARAMS
    url = f"{URL}?{urlencode(params, safe=',?')}"
    async with httpx.AsyncClient(http2=True, timeout=60, follow_redirects=True) as client:
        resp = await client.get(url, headers=RADARBOX_HEADERS)
    if resp.status_code != 200:
        raise ScraperError(f"upstream returned HTTP {resp.status_code}: {resp.text[:200]}")
    return resp.json()


if __name__ == "__main__":
    ap = base_parser("Scrape RadarBox past (playback) flights")
    ap.add_argument("--zoom", required=True, help="Map zoom level, e.g. 6")
    ap.add_argument("--bounds", required=True, help="Bounding box as sent by RadarBox map")
    ap.add_argument("--t", required=True, help="Unix timestamp to replay")
    args = ap.parse_args()
    setup_logging(args.verbose)
    write_output(asyncio.run(scrape(args.zoom, args.bounds, args.t)), args.output)
