#!/usr/bin/env python3
"""PlaneFinder search results, historical replay and bounded live observations.

Live observations are not an airline timetable. Historical replay is explicit.
"""
import asyncio
import json
import re
from pathlib import Path

try:
    from ._common import ScraperError, browser_parser, setup_logging, write_output
except ImportError:
    from _common import ScraperError, browser_parser, setup_logging, write_output


def validate_code(code, *, airport=False):
    if not isinstance(code, str):
        raise ScraperError("Code must be a string")
    code = code.strip().upper()
    pattern = r"[A-Z]{3}" if airport else r"(?:[A-Z0-9]{2}|[A-Z]{3})"
    if not re.fullmatch(pattern, code):
        raise ScraperError(f"Invalid {'airport' if airport else 'search'} code: {code}")
    return code


def parse(data, code):
    code = validate_code(code)
    if not isinstance(data, list):
        raise ScraperError("Expected a search result list")
    flights = []
    for item in data:
        if not isinstance(item, dict) or not isinstance(item.get("type"), str):
            raise ScraperError("Malformed search result item")
        if item["type"] == "flight":
            if not isinstance(item.get("data"), dict):
                raise ScraperError("Invalid flight search record")
            flights.append(item["data"])
    return {
        "airport_iata": code,  # Legacy response key; may hold an airline code.
        "total_flights": len(flights),
        "flights": flights,
        "source": "planefinder",
        "coverage": "search_results",
        "historical": False,
    }


def replay(path, code):
    code = validate_code(code)
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ScraperError(f"Cannot read historical snapshot: {exc}") from exc
    if not isinstance(data, dict) or data.get("airport_iata") != code:
        raise ScraperError("Historical snapshot search code mismatch or missing")
    if data.get("coverage", "search_results") != "search_results":
        raise ScraperError("Snapshot is not a search result")
    flights = data.get("flights")
    if not isinstance(flights, list) or any(not isinstance(x, dict) for x in flights):
        raise ScraperError("Invalid historical flights collection")
    if "total_flights" in data and data["total_flights"] != len(flights):
        raise ScraperError("Historical snapshot flight count mismatch")
    return {
        "airport_iata": code,
        "total_flights": len(flights),
        "flights": flights,
        "source": "planefinder",
        "coverage": "search_results",
        "historical": True,
        "provenance": {"mode": "historical_replay", "file": Path(path).name},
    }


def scrape(code, airport_code=None, browser=None, headless=True):
    code = validate_code(code)
    airport_code = validate_code(airport_code or code, airport=True)
    page = f"https://planefinder.net/airport/{airport_code}"
    url = f"https://planefinder.net/search-api/v2/{code}"
    if browser is None:
        try:
            from ._browser import PlaneFinderBrowser
        except ImportError:
            from _browser import PlaneFinderBrowser
        with PlaneFinderBrowser(headless=headless) as b:
            return scrape(code, airport_code, browser=b, headless=headless)
    browser.warmup(page)
    return parse(browser.fetch_json(url, referer=page), code)


def filter_observations(data, code, kind, bounds):
    code = validate_code(code, airport=(kind == "airport"))
    if kind not in ("airport", "airline"):
        raise ScraperError("Specify airport or airline")
    if kind == "airline" and not re.fullmatch(r"[A-Z]{3}", code):
        raise ScraperError("Live airline filtering requires a three-letter ICAO code")
    if not isinstance(data, dict) or not isinstance(data.get("flights"), list):
        raise ScraperError("Invalid live aircraft response")
    if data.get("success") is False or data.get("status") in ("error", "failed"):
        raise ScraperError("Live aircraft request failed")
    matches = []
    for row in data["flights"]:
        if not isinstance(row, dict):
            raise ScraperError("Invalid live aircraft record")
        if kind == "airline":
            value = row.get("airline_icao")
            match = isinstance(value, str) and value.strip().upper() == code
        else:
            route = row.get("route")
            match = isinstance(route, str) and code in [
                part.strip().upper() for part in route.split("-")
            ] and len(route.split("-")) == 2
        if match:
            matches.append(row)
    return {
        "query_code": code,
        "query_kind": kind,
        "source": "planefinder",
        "coverage": "bounded_live_observations",
        "historical": False,
        "bounds": bounds,
        "total_observations": len(matches),
        "observations": matches,
    }


def cli():
    ap = browser_parser("PlaneFinder airline/airport flight search")
    ap.add_argument("code", nargs="?", default="JFK")
    ap.add_argument("--airport-code", default=None)
    modes = ap.add_mutually_exclusive_group()
    modes.add_argument("--input-file")
    modes.add_argument("--live-bounds")
    ap.add_argument("--kind", choices=("airline", "airport"))
    args = ap.parse_args()
    setup_logging(args.verbose)
    try:
        if args.input_file:
            result = replay(args.input_file, args.code)
        elif args.live_bounds:
            if not args.kind:
                raise ScraperError("--live-bounds requires --kind airline or airport")
            code = validate_code(args.code, airport=True)
            try:
                bounds = [float(x) for x in args.live_bounds.split(",")]
            except ValueError as exc:
                raise ScraperError("Invalid bounds") from exc
            if len(bounds) != 4 or not (-90 <= bounds[0] < bounds[2] <= 90
                                       and -180 <= bounds[1] < bounds[3] <= 180):
                raise ScraperError("Bounds must be south,west,north,east")
            try:
                from .live_flights import scrape_live_flights
            except ImportError:
                from live_flights import scrape_live_flights
            data = asyncio.run(scrape_live_flights(args.live_bounds))
            result = filter_observations(data, code, args.kind, args.live_bounds)
        else:
            result = scrape(args.code, args.airport_code, headless=args.headless)
        write_output(result, args.output)
    except ScraperError as exc:
        ap.exit(1, f"[ERROR] {exc}\n")


if __name__ == "__main__":
    cli()
