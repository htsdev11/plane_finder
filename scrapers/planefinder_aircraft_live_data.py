#!/usr/bin/env python3
"""
PlaneFinder — Aircraft live data by ADS-B hex + flight number  (Cloudflare-protected, needs Chrome)

Source : GET https://planefinder.net/endpoint/api/v3/aircraft/live/data/0/{adshex}/{flight}
Used by: plane_finder_scraper.py "general_flight_details" endpoint

Returns:
    {"flight": {...}, "aircraft": {...}, "telemetry": {...}, "schedule": {...}}

CLI:
    python planefinder_aircraft_live_data.py 3949F9 AFR35T
"""
from __future__ import annotations

import logging
import asyncio
import json
import re
from pathlib import Path

logger = logging.getLogger(__name__)

try:
    from ._common import ScraperError, browser_parser, setup_logging, write_output
except ImportError:
    from _common import ScraperError, browser_parser, setup_logging, write_output


def parse(data) -> dict:
    if not isinstance(data, dict) or not data.get("success"):
        raise ScraperError("API returned success=false (aircraft not live or unknown)")

    p = data.get("payload")
    if not isinstance(p, dict) or not p:
        raise ScraperError("Missing aircraft payload")
    for key in ("aircraft", "telemetry", "flight", "status"):
        if p.get(key) is not None and not isinstance(p[key], dict):
            raise ScraperError(f"Invalid {key} section")
    if not p.get("aircraft") or not p.get("telemetry"):
        raise ScraperError("Missing aircraft or telemetry section")
    ac = p.get("aircraft") or {}
    tm = p.get("telemetry") or {}
    fl = p.get("flight") or {}
    st = p.get("status") or {}

    return {
        "flight": {
            "flight_number": tm.get("flightNumber"),
            "callsign": tm.get("callsign"),
            "route": tm.get("route"),
            "departure_airport": p.get("departureAirportIATA"),
            "arrival_airport": p.get("arrivalAirportIATA"),
            "diversion_airport": p.get("diversionAirportIATA"),
            "service_type": fl.get("serviceType"),
            "days_of_operation": fl.get("daysOfOperation"),
            "codeshares": fl.get("codeshares", []),
            "passenger_classes": fl.get("passengerClasses", []),
            "seats": fl.get("seats"),
            "cancelled": st.get("cancelled"),
        },
        "aircraft": {
            "adshex": ac.get("adshex"),
            "registration": ac.get("registration"),
            "manufacturer": ac.get("manufacturer"),
            "model": ac.get("model"),
            "series": ac.get("series"),
            "type": ac.get("type"),
            "type_code": ac.get("typeCode"),
            "construction_number": ac.get("constructionNumber"),
            "line_number": ac.get("lineNumber"),
            "engine_count": ac.get("engineCount"),
            "engine_type": ac.get("engineType"),
            "engine_description": ac.get("engineDescription"),
            "operator": ac.get("operator"),
            "operator_icao": ac.get("operatorICAO"),
            "registered_date": ac.get("registeredDate"),
            "first_flight_date": ac.get("firstFlightDate"),
            "delivered_date": ac.get("deliveredDate"),
        },
        "telemetry": {
            "lat": tm.get("lat"),
            "lon": tm.get("lon"),
            "altitude": tm.get("altitude"),
            "speed": tm.get("speed"),
            "heading": tm.get("heading"),
            "squawk": tm.get("squawk"),
            "is_on_ground": tm.get("isOnGround"),
            "vert_rate": tm.get("vertRate"),
            "pos_update_time": tm.get("posUpdateTime"),
        },
        "schedule": {
            "departure_time_scheduled": st.get("departureTimeScheduled"),
            "departure_time_estimated": st.get("departureTimeEstimated"),
            "departure_time_actual": st.get("departureTimeActual"),
            "departure_time_best": st.get("departureTimeBest"),
            "departure_terminal": st.get("departureTerminal"),
            "departure_gate": st.get("departureGate"),
            "arrival_time_scheduled": st.get("arrivalTimeScheduled"),
            "arrival_time_estimated": st.get("arrivalTimeEstimated"),
            "arrival_time_actual": st.get("arrivalTimeActual"),
            "arrival_time_best": st.get("arrivalTimeBest"),
            "arrival_terminal": st.get("arrivalTerminal"),
            "arrival_gate": st.get("arrivalGate"),
            "arrival_baggage_claim": st.get("arrivalBaggageClaim"),
            "departure_delay_status": st.get("departureDelayStatusCode"),
            "arrival_delay_status": st.get("arrivalDelayStatusCode"),
            "last_update_time": st.get("lastUpdateTime"),
        },
    }


def scrape(adshex: str, flight_number: str,
           browser: PlaneFinderBrowser | None = None, headless: bool = True) -> dict:
    adshex, flight_number = validate_identity(adshex, flight_number)
    adshex = adshex.lower()
    page = f"https://planefinder.net/flight/number/{flight_number}"
    url = f"https://planefinder.net/endpoint/api/v3/aircraft/live/data/0/{adshex}/{flight_number}"

    if browser is None:
        try:
            from ._browser import PlaneFinderBrowser
        except ImportError:
            from _browser import PlaneFinderBrowser
        with PlaneFinderBrowser(headless=headless) as b:
            return scrape(adshex, flight_number, browser=b)

    browser.warmup(page)
    result = parse(browser.fetch_json(url, referer=page))
    if normalized(result["aircraft"]["adshex"]) != adshex.upper():
        raise ScraperError("Upstream aircraft identity mismatch")
    if flight_number not in (normalized(result["flight"]["flight_number"]), normalized(result["flight"]["callsign"])):
        raise ScraperError("Upstream flight identity mismatch")
    return result


def normalized(value):
    return value.strip().upper() if isinstance(value, str) else ""


def validate_identity(adshex, flight_number):
    adshex, flight_number = normalized(adshex), normalized(flight_number)
    if not re.fullmatch(r"[0-9A-F]{6}", adshex):
        raise ScraperError("ADS-B hex must contain six hexadecimal characters")
    if not re.fullmatch(r"[A-Z0-9]{1,12}", flight_number):
        raise ScraperError("Invalid flight number or callsign")
    return adshex, flight_number


def validate_bounds(bounds):
    try:
        south, west, north, east = map(float, bounds.split(","))
    except (ValueError, AttributeError) as exc:
        raise ScraperError("Expected south,west,north,east bounds") from exc
    if not (-90 <= south < north <= 90 and -180 <= west < east <= 180):
        raise ScraperError("Invalid geographic bounds")
    return bounds


def observation(data, adshex, flight_number, *, bounds=None, historical=False, file=None):
    adshex, flight_number = validate_identity(adshex, flight_number)
    if not isinstance(data, dict) or data.get("success") is False or data.get("status") in ("error", "failed"):
        raise ScraperError("Invalid or unsuccessful aircraft feed")
    rows = data.get("flights")
    if historical and rows is None:
        rows = data.get("observations")
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ScraperError("Missing or invalid aircraft collection")
    matches = [row for row in rows if normalized(row.get("adshex")) == adshex and
               flight_number in (normalized(row.get("callsign")), normalized(row.get("flight_number")))]
    # Do not arbitrarily choose between conflicting observations.
    if len(matches) > 1:
        raise ScraperError("Multiple matching observations; aircraft identity is ambiguous")
    return {
        "query_adshex": adshex,
        "query_flight": flight_number,
        "source": "planefinder",
        "coverage": "bounded_aircraft_observation",
        "historical": historical,
        "bounds": bounds,
        "found": bool(matches),
        "observation": matches[0] if matches else None,
        "provenance": {"mode": "historical_replay" if historical else "live_feed", "file": file},
    }


def cli():
    ap = browser_parser("PlaneFinder aircraft live data")
    ap.add_argument("adshex")
    ap.add_argument("flight_number")
    modes = ap.add_mutually_exclusive_group()
    modes.add_argument("--live-bounds")
    modes.add_argument("--input-file")
    args = ap.parse_args()
    setup_logging(args.verbose)
    try:
        adshex, flight = validate_identity(args.adshex, args.flight_number)
        if args.input_file:
            path = Path(args.input_file)
            data = json.loads(path.read_text(encoding="utf-8"))
            result = observation(data, adshex, flight, historical=True, file=path.name,
                                 bounds=data.get("bounds") if isinstance(data, dict) else None)
        elif args.live_bounds:
            bounds = validate_bounds(args.live_bounds)
            try:
                from .live_flights import scrape_live_flights
            except ImportError:
                from live_flights import scrape_live_flights
            data = asyncio.run(scrape_live_flights(bounds))
            result = observation(data, adshex, flight, bounds=bounds)
        else:
            result = scrape(adshex, flight, headless=args.headless)
        write_output(result, args.output)
    except (ScraperError, OSError, ValueError) as exc:
        ap.exit(1, f"[ERROR] {exc}\n")


if __name__ == "__main__":
    cli()
