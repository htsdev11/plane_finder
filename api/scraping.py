"""
Run a scraper and record the attempt as a ``ScrapeRun``.

The scrapers in ``scrapers/`` deliberately know nothing about Django, so the
bookkeeping lives here instead of inside them. Anything that goes through
``run_scraper()`` — the ``manage.py scrape`` command, a Celery task, a cron
job — gets a row, including the failures:

    from api.scraping import run_scraper

    outcome = run_scraper("arrivals", "JFK")
    if outcome.ok:
        print(outcome.run.record_count, "arrivals")
    else:
        print(outcome.run.status, outcome.run.http_status, outcome.run.error)

Running a scraper as a plain script (``python scrapers/planefinder_arrivals.py
JFK``) still bypasses this, by design — that path has no settings and no
database. Use ``manage.py scrape`` when the run should be recorded.

Why bother: these sources fail in specific, recurring ways (Cloudflare 403s on
the browser scrapers, HTTP 401 from RadarBox), and an empty result is otherwise
indistinguishable from being blocked. ``ScrapeRun.status`` separates the two,
and ``BLOCKED`` is reported apart from ``FAILED`` so a denied request does not read
as quiet skies.

A note on transactions: the run row is written before the scrape starts and
updated after it ends. If you call this inside an ``atomic()`` block that then
rolls back, the row goes with it — so call it outside your transactions, which
is what a scheduler does anyway.
"""

import asyncio
import importlib
import json
import logging
import re
import traceback
from dataclasses import dataclass, field
from pathlib import Path

from django.utils import timezone

from .models import DataSource, ScrapeRun, ScrapeStatus

logger = logging.getLogger(__name__)

# "upstream returned HTTP 403", "... returned HTTP 401: ..."
_HTTP_IN_MESSAGE = re.compile(r"HTTP (\d{3})")

# Statuses that mean "we were turned away", not "the source broke".
BLOCKED_HTTP_STATUSES = frozenset({401, 402, 403, 407, 429})
BLOCKED_HINTS = (
    "cloudflare", "turnstile", "just a moment", "access denied",
    "captcha", "blocked", "forbidden", "unauthorized", "unauthorised",
    "security verification required", "verification required", "security interstitial",
)

# Payloads are kept for replay and debugging, but a bounds sweep is thousands of
# aircraft; past this size only a summary is stored.
MAX_PAYLOAD_BYTES = 256 * 1024

# Keys the scrapers already use for their own totals, in preference order.
_COUNT_KEYS = ("total", "total_arrivals", "total_departures", "total_flights", "total_observations", "total_points")
_COLLECTION_KEYS = ("arrivals", "departures", "flights", "aircraft", "details",
                    "payload", "features", "entries", "observations", "points")


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ScraperSpec:
    """One scraper: where it lives, how it is called, what it talks to."""

    name: str                      # short name, e.g. "arrivals"
    module: str                    # dotted path under scrapers/
    source: str                    # DataSource value
    params: tuple = ()             # positional params of its scrape()
    is_async: bool = False
    needs_browser: bool = False    # Browser-based permitted access
    help: str = ""
    entrypoint: str = "scrape"

    def load(self):
        return importlib.import_module(self.module)


def _spec(name, module, source, params=(), is_async=False, needs_browser=False, help="", entrypoint="scrape"):
    return ScraperSpec(name=name, module=f"scrapers.{module}", source=source, params=params,
                       is_async=is_async, needs_browser=needs_browser, help=help, entrypoint=entrypoint)


SCRAPERS = {
    spec.name: spec for spec in (
        # Cloudflare-protected, need Chrome.
        _spec("airport_details", "planefinder_airport_details", DataSource.PLANEFINDER_CDN,
              ("airport_iata",), help="Airport CDN reference details by IATA"),
        _spec("arrivals", "planefinder_arrivals", DataSource.PLANEFINDER,
              ("airport_iata",), needs_browser=True, help="Airport arrivals board"),
        _spec("departures", "planefinder_departures", DataSource.PLANEFINDER,
              ("airport_iata",), needs_browser=True, help="Airport departures board"),
        _spec("airline_schedule", "planefinder_airline_schedule", DataSource.PLANEFINDER,
              ("code", "airport_code"), needs_browser=True,
              help="Airline/airport flight list"),
        _spec("aircraft_live_data", "planefinder_aircraft_live_data", DataSource.PLANEFINDER,
              ("adshex", "flight_number"), needs_browser=True,
              help="Live data for one airframe"),

        # Plain HTTP.
        _spec("live_flights", "live_flights", DataSource.PLANEFINDER,
              ("bounds",), is_async=True, help="Live aircraft in a bounding box",
              entrypoint="scrape_live_flights"),
        _spec("flight_search", "planefinder_flight_search", DataSource.PLANEFINDER,
              ("fid",), is_async=True, help="Flight/aircraft lookup by id"),
        _spec("flight_path", "planefinder_flight_path", DataSource.PLANEFINDER,
              ("fid",), is_async=True, help="Live flight info + flown route"),
        _spec("live_flight_details", "live_flight_details", DataSource.PLANEFINDER,
              ("fid",), is_async=True, entrypoint="scrape_flight_details",
              help="Unverified protobuf diagnostics"),
        _spec("airport_board", "planefinder_airport_board", DataSource.PLANEFINDER,
              ("airport_iata",), needs_browser=True, help="Combined airport board"),
        _spec("airports_list", "planefinder_airports_list", DataSource.PLANEFINDER_CDN,
              (), is_async=True, help="Full world airport list"),
        _spec("radarbox_live", "radarbox_live_flights", DataSource.RADARBOX,
              (), is_async=True, help="RadarBox live feed (filters as kwargs)"),
        _spec("radarbox_past", "radarbox_past_flights", DataSource.RADARBOX,
              ("zoom", "bounds", "t"), is_async=True, help="RadarBox playback positions"),
    )
}

# Full module names resolve too, so "planefinder_arrivals" works as well as
# "arrivals".
_BY_MODULE = {spec.module.rsplit(".", 1)[-1]: spec for spec in SCRAPERS.values()}
_BY_MODULE["planefinder_live_flights"] = SCRAPERS["live_flights"]


def resolve_spec(name):
    """Accept a short name, a module name, or a spec."""
    if isinstance(name, ScraperSpec):
        return name
    key = str(name).strip()
    if key in SCRAPERS:
        return SCRAPERS[key]
    if key in _BY_MODULE:
        return _BY_MODULE[key]
    raise KeyError(
        f"unknown scraper {key!r}. Known: {', '.join(sorted(SCRAPERS))}")


# ---------------------------------------------------------------------------
# Result shaping
# ---------------------------------------------------------------------------

def count_records(data):
    """
    How many things the scrape returned, using each scraper's own total where
    it has one. ``None`` when the shape has no sensible count.
    """
    if isinstance(data, list):
        return len(data)
    if not isinstance(data, dict):
        return None

    if data.get("coverage") == "bounded_aircraft_observation":
        return int(data.get("found") is True)
    if isinstance(data.get("arrivals"), list) and isinstance(data.get("departures"), list):
        return len(data["arrivals"]) + len(data["departures"])
    for key in _COUNT_KEYS:
        value = data.get(key)
        if type(value) is int and value >= 0:
            return value
    for key in _COLLECTION_KEYS:
        value = data.get(key)
        if isinstance(value, (list, dict)):
            return len(value)
    # flight_path: {"info": {...}, "route": {"pos": {ts: [...]}}}
    route = data.get("route")
    if isinstance(route, dict) and isinstance(route.get("pos"), dict):
        return len(route["pos"])
    return None


def storable_payload(data, max_bytes=MAX_PAYLOAD_BYTES):
    """
    JSON-safe payload for the run row, or a summary when it is too big to be
    worth keeping. ``max_bytes=0`` stores nothing.
    """
    if data is None or max_bytes == 0:
        return None
    try:
        encoded = json.dumps(data, default=str)
    except (TypeError, ValueError) as exc:
        return {"_unserialisable": f"{type(data).__name__}: {exc}"}

    size = len(encoded.encode("utf-8"))
    if size <= max_bytes:
        # Round-trip so datetimes and other default=str values land as JSON.
        return json.loads(encoded)

    summary = {"_truncated": True, "_bytes": size, "_max_bytes": max_bytes,
               "_records": count_records(data)}
    if isinstance(data, dict):
        summary["_keys"] = sorted(data)[:25]
    elif isinstance(data, list):
        summary["_first"] = json.loads(json.dumps(data[0], default=str)) if data else None
    return summary


def classify_failure(exc):
    """
    Map an exception to ``(status, http_status)``.

    403/401/429 and Cloudflare wording mean BLOCKED — we were turned away, and
    access requires provider authorization, not a retry. Everything else is FAILED.
    """
    message = str(exc)
    http_status = None
    status = getattr(exc, "status", None)
    if isinstance(status, int) and 100 <= status <= 599:
        http_status = status
    elif match := _HTTP_IN_MESSAGE.search(message):
        http_status = int(match.group(1))

    lowered = message.lower()
    blocked = (http_status in BLOCKED_HTTP_STATUSES
               or any(hint in lowered for hint in BLOCKED_HINTS))
    return (ScrapeStatus.BLOCKED if blocked else ScrapeStatus.FAILED), http_status


def _describe_target(spec, args, kwargs):
    """A human-readable target for the run row: the IATA code, bounds, fid…"""
    labelled = [str(a) for a in args if a not in (None, "")]
    labelled += [f"{k}={v}" for k, v in sorted(kwargs.items())
                 if v not in (None, "", False) and k not in ("browser",)]
    return " ".join(labelled)[:255]


# ---------------------------------------------------------------------------
# Running
# ---------------------------------------------------------------------------

# Explicit alternate modes reuse the standalone scraper parsers. No Django writes.
def _read_snapshot(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def execute_scraper(name, *args, input_file=None, live_bounds=None, kind=None, **kwargs):
    """Synchronous, database-free execution. Alternate modes are explicit."""
    spec = resolve_spec(name)
    if spec.name in {"radarbox_live", "radarbox_past"}:
        raise RuntimeError("RadarBox execution deferred by configuration")
    if input_file is not None and live_bounds is not None:
        raise ValueError("Choose input_file or live_bounds, not both")
    if kind is not None and not (spec.name == "airline_schedule" and live_bounds is not None):
        raise ValueError("kind requires airline_schedule with live_bounds")
    module = spec.load()
    if input_file is not None and spec.name != "airport_details":
        if kwargs:
            raise ValueError("Extra options are unsupported for historical replay")
        if spec.name in {"arrivals", "departures"}:
            board = importlib.import_module("scrapers._airport_board")
            data = board.replay(input_file, *args, kind=spec.name)
        elif spec.name == "airline_schedule":
            data = module.replay(input_file, *args)
        elif spec.name in {"flight_search", "aircraft_live_data", "flight_path"}:
            snapshot = _read_snapshot(input_file)
            if spec.name == "flight_path":
                data = module.replay(snapshot, *args)
                data["provenance"] = {"mode": "historical_replay", "file": Path(input_file).name}
            else:
                parser = module.search_observations if spec.name == "flight_search" else module.observation
                data = parser(snapshot, *args, historical=True, file=Path(input_file).name,
                              bounds=snapshot.get("bounds") if isinstance(snapshot, dict) else None)
        else:
            raise ValueError(f"Historical replay unsupported for {spec.name}")
    elif live_bounds is not None:
        if kwargs:
            raise ValueError("Extra options are unsupported for bounded lookup")
        if spec.name == "flight_search":
            data = asyncio.run(module.search_live(*args, live_bounds))
        elif spec.name in {"aircraft_live_data", "airline_schedule"}:
            if spec.name == "airline_schedule" and kind not in {"airline", "airport"}:
                raise ValueError("Specify kind=airline or kind=airport")
            validator = importlib.import_module("scrapers.planefinder_flight_search").validate_bounds
            bounds = validator(live_bounds)
            live = importlib.import_module("scrapers.live_flights")
            feed = asyncio.run(live.scrape_live_flights(bounds))
            if spec.name == "airline_schedule":
                data = module.filter_observations(feed, *args, kind=kind, bounds=bounds)
            else:
                data = module.observation(feed, *args, bounds=bounds)
        else:
            raise ValueError(f"Bounded lookup unsupported for {spec.name}")
    else:
        if input_file is not None:
            kwargs["input_file"] = input_file
        if spec.needs_browser:
            kwargs.setdefault("headless", True)
        scrape = getattr(module, spec.entrypoint)
        data = asyncio.run(scrape(*args, **kwargs)) if spec.is_async else scrape(*args, **kwargs)
    validate_result(data)
    return data


def validate_result(data):
    if not isinstance(data, (dict, list)) or (isinstance(data, dict) and not data):
        raise ValueError("No structured scraper result")
    if isinstance(data, list):
        return
    if data.get("success") is False or data.get("status") in ("error", "failed", "blocked"):
        raise ValueError("Upstream did not return a successful result")
    coverage = data.get("coverage")
    if coverage == "bounded_flight_search":
        rows = data.get("observations")
        if (not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows)
                or type(data.get("total_observations")) is not int
                or data["total_observations"] != len(rows) or data.get("found") is not bool(rows)):
            raise ValueError("Inconsistent bounded search result")
    elif coverage == "bounded_aircraft_observation":
        found = data.get("found")
        if (type(found) is not bool or "observation" not in data
                or (found and not isinstance(data["observation"], dict))
                or (not found and data["observation"] is not None)):
            raise ValueError("Inconsistent aircraft observation")
    elif data.get("found") is False or ("raw" in data and data["raw"] is None):
        raise ValueError("No verified upstream result")


def ingestion_allowed(spec, data):
    """Use the same allowlist as the direct ingestion dispatcher."""
    from .ingest import APPROVED_INGESTORS
    return spec.module.rsplit(".", 1)[-1] in APPROVED_INGESTORS


def result_http_status(data):
    if isinstance(data, dict):
        provenance = data.get("provenance") or {}
        if data.get("historical") is True or (isinstance(provenance, dict) and provenance.get("mode") in {"local_snapshot", "historical_replay"}):
            return None
    return 200


@dataclass
class ScrapeOutcome:
    """What ``run_scraper`` gives back: the row, the data, and the error if any."""

    run: ScrapeRun
    data: object = None
    error: BaseException = None
    stored: object = None  # api.ingest.IngestResult, when ingest ran
    _spec: ScraperSpec = field(default=None, repr=False)
    ingestion_note: str = ""

    @property
    def ok(self):
        return self.error is None

    @property
    def status(self):
        return self.run.status

    def __bool__(self):
        return self.ok


def run_scraper(name, *args, max_payload_bytes=MAX_PAYLOAD_BYTES, raise_errors=False,
                store=True, **kwargs):
    """
    Call a scraper, record the attempt, and return a :class:`ScrapeOutcome`.

    Failures are recorded and returned rather than raised, since a scheduler
    wants the next scraper to still run; pass ``raise_errors=True`` to re-raise
    after the row is written. ``kwargs`` go straight to the scraper, so
    ``browser=`` (one Chrome session shared across several scrapes) and
    ``headless=`` work as they do on the command line.

    ``store=True`` (the default) also writes the payload into the models via
    :mod:`api.ingest`, so a scrape lands as airports, flights and positions and
    not just a run row. Failed ingestion marks the overall run FAILED,
    preserving the successful HTTP status and payload for diagnostics.
    """
    spec = resolve_spec(name)
    run = ScrapeRun.objects.create(
        scraper=spec.module.rsplit(".", 1)[-1],
        source=spec.source,
        target=_describe_target(spec, args, kwargs),
        status=ScrapeStatus.RUNNING,
        started_at=timezone.now(),
    )
    logger.info("scrape %s(%s) started (run %s)", spec.name, run.target, run.pk)

    try:
        data = execute_scraper(spec, *args, **kwargs)
    except BaseException as exc:  # noqa: BLE001 — recorded, then optionally re-raised
        run.status, run.http_status = classify_failure(exc)
        run.error = "".join(traceback.format_exception_only(type(exc), exc)).strip()
        run.finished_at = timezone.now()
        run.save(update_fields=["status", "http_status", "error", "finished_at"])
        logger.warning("scrape %s(%s) %s: %s", spec.name, run.target, run.status, exc)
        if raise_errors or not isinstance(exc, Exception):
            raise
        return ScrapeOutcome(run=run, error=exc, _spec=spec)

    # Preserve fetch metadata even when the subsequent database write fails.
    run.http_status = result_http_status(data)
    run.record_count = count_records(data)
    run.payload = storable_payload(data, max_payload_bytes)
    stored = None
    error = None
    ingestion_note = ""
    if store and not ingestion_allowed(spec, data):
        ingestion_note = "Ingestion deferred: response format not approved for legacy mapper"
        logger.info("%s: %s", spec.name, ingestion_note)
    if store and ingestion_allowed(spec, data):
        try:
            from .ingest import ingest
            stored = ingest(run.scraper, data, target=run.target)
            logger.info("ingest %s: %s", spec.name, stored)
            if getattr(stored, "failed", 0):
                raise RuntimeError(f"Ingestion failed for {stored.failed} record(s); partial writes may exist")
            if getattr(stored, "stats", {}).get("total_received") and not getattr(stored, "stats", {}).get("processed"):
                raise RuntimeError("No received records passed ingestion validation")
        except Exception as exc:
            error = exc
            logger.exception("ingest %s failed", spec.name)

    run.status = ScrapeStatus.FAILED if error else ScrapeStatus.SUCCESS
    if error:
        run.error = f"Database ingestion: {error}"
    run.finished_at = timezone.now()
    run.save(update_fields=["status", "http_status", "record_count", "payload", "error", "finished_at"])
    if error is not None and raise_errors:
        raise error
    return ScrapeOutcome(run=run, data=data, stored=stored, error=error, _spec=spec, ingestion_note=ingestion_note)


def run_scrapers(jobs, **common):
    """
    Run several scrapes in order, each with its own run row.

    Each job uses its own supported scraper arguments. Access restrictions
    are recorded without automatic retries.
    """
    outcomes = []
    for job in jobs:
        name, args = (job[0], job[1:]) if isinstance(job, (tuple, list)) else (job, ())
        outcomes.append(run_scraper(name, *args, **common))
    return outcomes
