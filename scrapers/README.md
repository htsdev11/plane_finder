# Flight Tracker scrapers

Every scraper the Flight Tracker API uses, one per file. They live inside the
project at `scrapers/` but depend on nothing in it: each one still runs from the
command line and prints JSON, and each is also importable as
`scrapers.<module>` from Django code.

## Setup

Dependencies are in the project's `requirements.txt`, so the project venv is
all you need:

```bash
pip install -r requirements.txt
```

The browser scrapers also need **Google Chrome** installed (`google-chrome` on PATH).

## Two ways to run every scraper

Standalone, from the project root — no Django, no `DJANGO_SETTINGS_MODULE`:

```bash
python scrapers/planefinder_arrivals.py JFK
```

Or imported, which is what the API does:

```python
from scrapers import planefinder_arrivals
```

Both work because each module tries its relative import first and falls back to
a flat one. Note that running with `python -I` (isolated mode) breaks the
standalone path, since it drops the script's own directory from `sys.path`.

## The scrapers

| File | Source | Method | API endpoint it backs |
|---|---|---|---|
| `planefinder_airport_details.py` | `planefinder.net/search-api/v2/{IATA}` | Chrome + Cloudflare bypass | `/api/airport_detail` |
| `planefinder_airline_schedule.py` | `planefinder.net/search-api/v2/{CODE}` | Chrome + Cloudflare bypass | `/api/airline_schedule` (also fallback for `get_route_flight_with_duration`, `advance_search`) |
| `planefinder_arrivals.py` | `planefinder.net/api/airport/times/{IATA}` | Chrome + Cloudflare bypass | `/api/arrival_schedule` |
| `planefinder_departures.py` | `planefinder.net/api/airport/times/{IATA}` | Chrome + Cloudflare bypass | `/api/departure_schedule` |
| `planefinder_aircraft_live_data.py` | `planefinder.net/endpoint/api/v3/aircraft/live/data/0/{hex}/{flight}` | Chrome + Cloudflare bypass | `general_flight_details` in `plane_finder_scraper.py` |
| `planefinder_live_flights.py` | `data-live-cloud.planefinder.net/api/v4/aircraft/live/bounds/...` | HTTP, protobuf | `/api/live_flights` |
| `planefinder_flight_search.py` | `planefinder.net/search-api/v2/{fid}` | HTTP, JSON | `/api/simple_flight_detail` |
| `planefinder_flight_path.py` | `data-live-cloud.planefinder.net/api/v4/aircraft/live/flightpath/...` | HTTP, protobuf | `/api/live_flight_info` and `/api/live_flight_route` |
| `planefinder_airports_list.py` | `cdn.planefinder.net/api/airports/all?v=4` | HTTP, JSON | `airports.json` / `scraper_for_airport_data.py` |
| `radarbox_past_flights.py` | `data.rb24.com/past` | HTTP/2, JSON | `/api/past/` |
| `radarbox_live_flights.py` | `data.rb24.com/live` | HTTP, JSON | WebSocket `LiveFlightsConsumer` |

Shared code:

- `_common.py`: headers, protobuf value helpers, CLI/JSON output helpers
- `_browser.py`: `PlaneFinderBrowser`, the Cloudflare-aware Chrome session (undetected Chrome,
  saved cookies, Turnstile click, page warmup, in-browser `fetch()`, re-bypass on 403)

## Running

Every script supports `-o FILE` (save JSON instead of printing it) and `-v` (debug logs).
Browser scripts also accept `--headless`, but Cloudflare passes less often when headless.

```bash
# Browser (Cloudflare) scrapers
python planefinder_airport_details.py JFK
python planefinder_arrivals.py JFK -o jfk_arrivals.json
python planefinder_departures.py LHR
python planefinder_airline_schedule.py UAE --airport-code DXB
python planefinder_aircraft_live_data.py 3949F9 AFR35T

# HTTP scrapers
python planefinder_live_flights.py "40.0,-75.0,41.5,-72.5"
python planefinder_flight_search.py <fid>
python planefinder_flight_path.py <fid> --only route
python planefinder_airports_list.py -o airports.json
python radarbox_past_flights.py --zoom 6 --bounds "45,35,-80,-70" --t 1763500000
python radarbox_live_flights.py --bounds "45,35,-80,-70" --zoom 6 --poll 10
```

## Using from Python

```python
import asyncio
from scrapers._browser import PlaneFinderBrowser
from scrapers import planefinder_arrivals, planefinder_departures, planefinder_live_flights

# Several browser scrapes can share one Chrome session, so Cloudflare is bypassed only once
with PlaneFinderBrowser() as browser:
    arr = planefinder_arrivals.scrape("JFK", browser=browser)
    dep = planefinder_departures.scrape("JFK", browser=browser)

live = asyncio.run(planefinder_live_flights.scrape("40.0,-75.0,41.5,-72.5"))
```

Errors (non-200 responses, bad payloads) raise `ScraperError` from `_common.py`.

## Status when tested (2026-11-19)

- Working: `planefinder_live_flights.py` (about 2,600 aircraft for `30,-100,50,-60`) and `planefinder_airports_list.py`.
- `planefinder_flight_search.py` returns 403. `planefinder.net/search-api` sits behind Cloudflare,
  so plain HTTP is blocked. The API's `/api/simple_flight_detail` gets the same 403 and falls back
  to its `"bl": true` placeholder.
- `radarbox_live_flights.py` returns 401 and `radarbox_past_flights.py` times out, even with the
  exact URLs the API uses. RadarBox appears to need auth now.
- `planefinder_flight_path.py` hasn't been checked yet because no valid PlaneFinder flight id was available.
- Browser scrapers: Cloudflare didn't clear on its own on the test machine. The Turnstile click
  needs `python3-tk`, and seleniumbase's `uc_open_with_reconnect` lost its chromedriver session
  with Chrome 157. The API's `plane_finder_scraper.py` makes the same calls, so it hits the same problem there.

## Notes

- Chrome profile: `~/.planefinder_chrome_profile_standalone`. Cloudflare cookies: `scrapers/.browser_state/`.
  Delete both to force a fresh bypass.
- These files don't replace anything in the API. `plane_finder_scraper.py` and the views still use their
  own copies of this code.
