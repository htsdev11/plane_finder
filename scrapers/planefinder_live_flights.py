#!/usr/bin/env python3
"""
PlaneFinder — Live aircraft inside a map bounding box  (plain HTTP, protobuf response)

Source : GET https://data-live-cloud.planefinder.net/api/v4/aircraft/live/bounds/{bounds}/{unix_ts}
Used by: /api/live_flights  (LiveFlights view)

bounds = "lat_min,lng_min,lat_max,lng_max"  e.g. "40.0,-75.0,41.5,-72.5"

Returns:
    {"total": N, "aircraft": [{"latitude", "longitude", "callsign", "flight_number",
                               "altitude_ft", "route", "registration", ..., "fields": {raw}}]}

CLI:
    python planefinder_live_flights.py "40.0,-75.0,41.5,-72.5"
"""
import logging

logger = logging.getLogger(__name__)

import asyncio
import time

import aiohttp
import blackboxprotobuf

try:
    from ._common import (PLANEFINDER_HEADERS, DEFAULT_TIMEOUT, ScraperError, base_parser,
                          decode_bytes, parse_double, setup_logging, write_output)
except ImportError:
    from _common import (PLANEFINDER_HEADERS, DEFAULT_TIMEOUT, ScraperError, base_parser,
                         decode_bytes, parse_double, setup_logging, write_output)

# Protobuf field numbers seen in live responses. Field 1 is a nested
# sub-message and is often missing, so it isn't used as an id.
NAMED_FIELDS = {
    "2": "latitude",
    "3": "longitude",
    "4": "callsign",
    "5": "flight_number",
    "6": "altitude_ft",
    "7": "heading",
    "8": "speed_kts",
    "9": "timestamp",
    "11": "squawk",
    "12": "route",
    "13": "registration",
    "14": "aircraft_type",
    "15": "airline_icao",
}


def decode(raw: bytes) -> list[dict]:
    """Return one dict per aircraft: named fields + every raw field under "fields"."""
    message, _ = blackboxprotobuf.decode_message(raw)
    message = decode_bytes(message)
    entries = []
    if isinstance(message, dict):
        section = message.get("2") or {}
        if isinstance(section, dict):
            entries = section.get("1") or []
            if not isinstance(entries, list):
                entries = [entries]

    aircraft = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        fields = {k: parse_double(v) for k, v in entry.items()}
        item = {name: fields.get(num) for num, name in NAMED_FIELDS.items()}
        item["fields"] = fields
        aircraft.append(item)
    return aircraft


async def scrape(bounds: str, session: aiohttp.ClientSession | None = None) -> dict:
    url = (f"https://data-live-cloud.planefinder.net/api/v4/aircraft/live/bounds/"
           f"{bounds}/{int(time.time())}")
    own = session is None
    session = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT))
    try:
        async with session.get(url, headers=PLANEFINDER_HEADERS) as resp:
            if resp.status != 200:
                raise ScraperError(f"upstream returned HTTP {resp.status}")
            raw = await resp.read()
    finally:
        if own:
            await session.close()
    if not raw:
        raise ScraperError("empty response")
    aircraft = await asyncio.get_running_loop().run_in_executor(None, decode, raw)
    return {"total": len(aircraft), "aircraft": aircraft}


if __name__ == "__main__":
    ap = base_parser("Scrape PlaneFinder live aircraft in a bounding box")
    ap.add_argument("bounds", help='"lat_min,lng_min,lat_max,lng_max"')
    args = ap.parse_args()
    setup_logging(args.verbose)
    write_output(asyncio.run(scrape(args.bounds)), args.output)
