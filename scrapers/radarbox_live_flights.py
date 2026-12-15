#!/usr/bin/env python3
"""
RadarBox — Live aircraft feed with filters  (plain HTTP, JSON)

Source : GET https://data.rb24.com/live?...
Used by: WebSocket LiveFlightsConsumer (API/consumers.py)

Every filter is optional; pass only what you need.

CLI:
    python radarbox_live_flights.py --bounds "45,35,-80,-70" --zoom 6
    python radarbox_live_flights.py --airline UAE --onair true
    python radarbox_live_flights.py --bounds "45,35,-80,-70" --zoom 6 --poll 10   # repeat every 10 s
"""
import logging

logger = logging.getLogger(__name__)

import asyncio
from urllib.parse import urlencode

import aiohttp

try:
    from ._common import RADARBOX_HEADERS, ScraperError, base_parser, setup_logging, write_output
except ImportError:
    from _common import RADARBOX_HEADERS, ScraperError, base_parser, setup_logging, write_output

URL = "https://data.rb24.com/live"

FILTERS = ["aircraft", "airport", "zoom", "route", "bounds", "diverted", "ground", "onair",
           "airline", "country", "durationFrom", "durationTo", "distanceFrom", "distanceTo"]

_FIXED_PARAMS = {
    "fn": "", "far": "", "fms": "", "flightid": "", "designator": "", "showLastTrails": "true",
    "tz": "local", "vehicles": "true", "ff": "false", "os": "web", "adsb": "true",
    "adsbsat": "true", "asdi": "true", "ocea": "true", "mlat": "true", "sate": "true",
    "uat": "true", "hfdl": "true", "esti": "true", "asdex": "true", "flarm": "true",
    "aust": "true", "delayed": "false", "blocked": "false", "station": "", "squawk": "",
}


class RadarBoxAccessError(ScraperError):
    pass


async def scrape(session: aiohttp.ClientSession | None = None, **filters):
    params = {k: filters.get(k) if filters.get(k) is not None else "" for k in FILTERS}
    params.update(_FIXED_PARAMS)
    url = f"{URL}?{urlencode(params, safe=',')}"
    own = session is None
    session = session or aiohttp.ClientSession()
    try:
        async with session.get(url, headers=RADARBOX_HEADERS, ssl=True, allow_redirects=False,
                               timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status in (401, 403):
                raise RadarBoxAccessError(
                    f"RadarBox HTTP {resp.status}: authorized access required"
                )
            if resp.status == 429:
                raise RadarBoxAccessError("RadarBox HTTP 429: rate limit reached; stop polling")
            if resp.status != 200:
                raise ScraperError(f"RadarBox returned HTTP {resp.status}")
            try:
                data = await resp.json(content_type=None)
            except (ValueError, UnicodeError) as exc:
                raise ScraperError("RadarBox returned invalid JSON") from exc
            if not isinstance(data, (dict, list)):
                raise ScraperError("Unexpected RadarBox response type")
            if isinstance(data, dict) and (
                data.get("success") is False or data.get("error") or
                data.get("status") in ("error", "failed")
            ):
                raise ScraperError("RadarBox returned an unsuccessful response")
            return data
    finally:
        if own:
            await session.close()


async def poll(interval: int, output: str | None, **filters):
    if interval < 1:
        raise ScraperError("Polling interval must be positive")
    async with aiohttp.ClientSession() as session:
        while True:
            # Fail closed on request or validation errors; let the caller restart.
            write_output(await scrape(session, **filters), output)
            await asyncio.sleep(interval)


if __name__ == "__main__":
    ap = base_parser("Scrape RadarBox live flights")
    for f in FILTERS:
        ap.add_argument(f"--{f}", default="")
    ap.add_argument("--poll", type=int, default=0, help="Repeat every N seconds (like the WebSocket)")
    args = ap.parse_args()
    setup_logging(args.verbose)
    flt = {f: getattr(args, f) for f in FILTERS}
    if args.poll < 0:
        ap.error("--poll must be nonnegative")
    try:
        if args.poll:
            asyncio.run(poll(args.poll, args.output, **flt))
        else:
            write_output(asyncio.run(scrape(**flt)), args.output)
    except (ScraperError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
        # Avoid printing request URLs or headers that could contain credentials.
        message = str(exc) if isinstance(exc, ScraperError) else type(exc).__name__
        ap.exit(1, f"[ERROR] {message}\n")
