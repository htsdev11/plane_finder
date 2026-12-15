#!/usr/bin/env python3
"""Original authorized search plus explicit bounded observation search."""
import asyncio
import json
import re
from pathlib import Path
from urllib.parse import quote

import aiohttp

try:
    from ._common import CHROME_UA, DEFAULT_TIMEOUT, ScraperError, base_parser, setup_logging, write_output
except ImportError:
    from _common import CHROME_UA, DEFAULT_TIMEOUT, ScraperError, base_parser, setup_logging, write_output


def normalize(value):
    return value.strip().upper() if isinstance(value, str) else ""


def validate_query(value):
    value = normalize(str(value))
    if not re.fullmatch(r"[A-Z0-9-]{1,32}", value):
        raise ScraperError("Invalid search term")
    return value


def validate_bounds(bounds):
    try:
        south, west, north, east = map(float, bounds.split(","))
    except (ValueError, AttributeError) as exc:
        raise ScraperError("Expected south,west,north,east") from exc
    if not (-90 <= south < north <= 90 and -180 <= west < east <= 180):
        raise ScraperError("Invalid bounds")
    return bounds


def parse(raw_json):
    if not isinstance(raw_json, list):
        raise ScraperError("Expected a search result list")
    item = {}
    for it in raw_json:
        if isinstance(it, dict) and it.get("type") in ("flight", "aircraft"):
            item = it.get("data") or it
            if not isinstance(item, dict):
                raise ScraperError("Invalid search result")
            break
    aircraft = item.get("aircraft") or {}
    if not isinstance(aircraft, dict):
        raise ScraperError("Invalid aircraft section")
    blocked = bool(item.get("bl") or item.get("blocked"))
    return {
        "bl": blocked,
        "acr": str(aircraft.get("registration") or item.get("acr") or ""),
        "ms": str(aircraft.get("adshex") or item.get("ms") or ""),
        "act": str(aircraft.get("typeCode") or item.get("act") or ""),
        "acd": str(aircraft.get("model") or item.get("acd") or ""),
        "hideBlockedInfo": bool(item.get("hideBlockedInfo") or blocked),
        "raw": item or None,
    }


async def scrape(fid, session=None):
    fid = validate_query(fid)
    escaped = quote(fid, safe="")
    url = f"https://planefinder.net/search-api/v2/{escaped}"
    headers = {
        "accept": "application/json",
        "accept-language": "en-US,en;q=0.9",
        "origin": "https://planefinder.net",
        "referer": f"https://planefinder.net/flight/{escaped}",
        "user-agent": CHROME_UA,
    }
    own = session is None
    session = session or aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=DEFAULT_TIMEOUT))
    try:
        async with session.get(url, headers=headers) as resp:
            if resp.status != 200:
                raise ScraperError(f"upstream returned HTTP {resp.status}")
            return parse(await resp.json(content_type=None))
    finally:
        if own:
            await session.close()


FIELDS = ("flight_number", "callsign", "registration", "adshex")


def search_observations(data, query, *, bounds=None, historical=False, file=None):
    query = validate_query(query)
    if not isinstance(data, dict) or data.get("success") is False or data.get("status") in ("error", "failed"):
        raise ScraperError("Invalid or unsuccessful aircraft feed")
    rows = data.get("flights")
    if historical and rows is None:
        rows = data.get("observations")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ScraperError("Missing or invalid aircraft collection")
    matches = [row for row in rows if any(normalize(row.get(field)) == query for field in FIELDS)]
    return {
        "query": query,
        "source": "planefinder",
        "coverage": "bounded_flight_search",
        "historical": historical,
        "bounds": bounds,
        "found": bool(matches),
        "total_observations": len(matches),
        "observations": matches,
        "provenance": {"mode": "historical_replay" if historical else "live_feed", "file": file},
    }


async def search_live(query, bounds):
    query = validate_query(query)
    bounds = validate_bounds(bounds)
    try:
        from .live_flights import scrape_live_flights
    except ImportError:
        from live_flights import scrape_live_flights
    return search_observations(await scrape_live_flights(bounds), query, bounds=bounds)


def cli():
    ap = base_parser("Search PlaneFinder flights or bounded aircraft observations")
    ap.add_argument("fid", help="Flight ID (original mode) or exact observation search term")
    modes = ap.add_mutually_exclusive_group()
    modes.add_argument("--live-bounds")
    modes.add_argument("--input-file")
    args = ap.parse_args()
    setup_logging(args.verbose)
    try:
        if args.input_file:
            path = Path(args.input_file)
            data = json.loads(path.read_text(encoding="utf-8"))
            result = search_observations(data, args.fid, historical=True, file=path.name,
                                         bounds=data.get("bounds") if isinstance(data, dict) else None)
        elif args.live_bounds:
            result = asyncio.run(search_live(args.fid, args.live_bounds))
        else:
            result = asyncio.run(scrape(args.fid))
        write_output(result, args.output)
    except (ScraperError, OSError, ValueError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
        ap.exit(1, f"[ERROR] {exc}\n")


if __name__ == "__main__":
    cli()
