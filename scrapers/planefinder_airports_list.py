#!/usr/bin/env python3
"""
PlaneFinder — Full world airport list  (plain HTTP, JSON, CDN)

Source : GET https://cdn.planefinder.net/api/airports/all?v=4
Used by: scraper_for_airport_data.py / airports.json (nearest-airport lookups)

Returns the raw JSON payload from the CDN.

CLI:
    python planefinder_airports_list.py -o airports.json
"""
import logging

logger = logging.getLogger(__name__)

import asyncio

import aiohttp

try:
    from ._common import CHROME_UA, DEFAULT_TIMEOUT, base_parser, setup_logging, write_output
except ImportError:
    from _common import CHROME_UA, DEFAULT_TIMEOUT, base_parser, setup_logging, write_output

URL = "https://cdn.planefinder.net/api/airports/all?v=4"
HEADERS = {
    "Referer": "https://planefinder.net/",
    "User-Agent": CHROME_UA,
    "Accept": "application/json",
}


async def scrape(session: aiohttp.ClientSession | None = None):
    own = session is None
    session = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT * 2))
    try:
        async with session.get(URL, headers=HEADERS) as resp:
            resp.raise_for_status()
            return await resp.json(content_type=None)
    finally:
        if own:
            await session.close()


if __name__ == "__main__":
    ap = base_parser("Download PlaneFinder's full airport list")
    args = ap.parse_args()
    setup_logging(args.verbose)
    write_output(asyncio.run(scrape()), args.output)
