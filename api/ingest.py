"""
Write scraper payloads into the models.

``api.scraping`` records *that* a scrape happened; this records *what it
returned*. ``manage.py scrape`` runs both, so a scrape now lands as rows in
Airport / Aircraft / Flight / FlightPosition / FlightPathPoint, not just a
ScrapeRun.

How much each mapper can be trusted
-----------------------------------
Mappers are only as good as the payloads they have been shown. These were
written against real responses captured from the live sources:

    airports_list        5,005 rows, positional arrays (format decoded below)
    live_flights         244 aircraft, decoded protobuf
    flight_path          1,679 route points
    flight_search        documented parse() output
    aircraft_live_data   documented parse() output

These four have never returned data here — Cloudflare blocks them and Chrome's
driver is currently broken — so their row shapes are unknown and the mappers
below probe defensively for the obvious key spellings, always keeping the raw
row in ``payload`` so nothing is lost:

    arrivals, departures, airport_details, airline_schedule

Tighten those once a real payload is in hand; the raw rows stored on the board
entries and on ``ScrapeRun.payload`` are enough to do it from.

Idempotence
-----------
Re-running a scrape must not duplicate rows. Reference data upserts on its
natural key (IATA / ICAO / adshex), positions rely on the partial unique
constraint over (adshex, recorded_at, source) with ``ignore_conflicts``, and
path points on (flight, recorded_at).
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone as dt_timezone

from django.utils import timezone

from .models import (
    Aircraft,
    Airline,
    Airport,
    AirportBoardEntry,
    BoardKind,
    DataSource,
    Flight,
    FlightPathPoint,
    FlightPosition,
    FlightSchedule,
    FlightState,
)

logger = logging.getLogger(__name__)

BATCH_SIZE = 1000


# ---------------------------------------------------------------------------
# Result
# ---------------------------------------------------------------------------

@dataclass
class IngestResult:
    """What an ingest wrote, per model."""

    counts: dict = field(default_factory=dict)
    skipped: int = 0
    note: str = ""
    failed: int = 0
    stats: dict = field(default_factory=dict)

    def add(self, key, n=1):
        if n:
            self.counts[key] = self.counts.get(key, 0) + n

    @property
    def total(self):
        return sum(self.counts.values())

    def __str__(self):
        if not self.counts:
            return f"nothing stored (skipped={self.skipped}, failed={self.failed}){f' ({self.note})' if self.note else ''}"
        body = ", ".join(f"{k}={v}" for k, v in sorted(self.counts.items()))
        if self.skipped:
            body += f", skipped={self.skipped}"
        if self.failed:
            body += f", failed={self.failed}"
        if self.note:
            body += f" ({self.note})"
        return body


# ---------------------------------------------------------------------------
# Value helpers
# ---------------------------------------------------------------------------

def to_datetime(value):
    """Unix seconds, unix milliseconds or an ISO string -> aware datetime."""
    if value in (None, "", 0):
        return None
    if isinstance(value, datetime):
        return value if timezone.is_aware(value) else timezone.make_aware(value)
    if isinstance(value, (int, float)):
        seconds = value / 1000 if value > 10_000_000_000 else value
        try:
            return datetime.fromtimestamp(seconds, tz=dt_timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return to_datetime(int(text))
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if timezone.is_aware(parsed) else timezone.make_aware(parsed)


def to_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def to_int(value):
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def first(mapping, *keys, default=None):
    """First present, non-empty value among ``keys`` — for unverified shapes."""
    if not isinstance(mapping, dict):
        return default
    for key in keys:
        value = mapping.get(key)
        if value not in (None, "", [], {}):
            return value
    return default


def is_real_icao(code):
    """
    PlaneFinder reports an unknown operator as ``_UA`` / ``_CG`` and similar, so
    codes that are not purely alphanumeric are markers, not airlines.
    """
    code = str(code or "").strip()
    return 2 <= len(code) <= 4 and code.isalnum()


def _text(value, limit=None):
    if value in (None, False):
        return ""
    text = str(value).strip()
    return text[:limit] if limit else text


# ---------------------------------------------------------------------------
# Reference-data upserts
# ---------------------------------------------------------------------------

def upsert_airport(iata, **fields):
    """Get or create by IATA, filling blanks without clobbering good data."""
    iata = _text(iata, 3).upper()
    if not iata:
        return None
    airport, created = Airport.objects.get_or_create(iata=iata)
    updates = {k: v for k, v in fields.items()
               if v not in (None, "") and not getattr(airport, k, None)}
    if updates:
        for key, value in updates.items():
            setattr(airport, key, value)
        airport.save(update_fields=list(updates))
    return airport


def upsert_airline(icao, **fields):
    icao = _text(icao, 4).upper()
    if not icao:
        return None
    airline, _ = Airline.objects.get_or_create(icao=icao)
    updates = {k: v for k, v in fields.items()
               if v not in (None, "") and not getattr(airline, k, None)}
    if updates:
        for key, value in updates.items():
            setattr(airline, key, value)
        airline.save(update_fields=list(updates))
    return airline


def upsert_aircraft(adshex, **fields):
    from .services.live_flights_ingest import clean_adshex
    adshex = clean_adshex(adshex)
    if not adshex:
        return None
    aircraft, _ = Aircraft.objects.get_or_create(adshex=adshex)
    updates = {}
    for key, value in fields.items():
        if value in (None, ""):
            continue
        # Registration and type are worth refreshing; the rest only fill blanks.
        if key in ("registration", "type_code") or not getattr(aircraft, key, None):
            if getattr(aircraft, key, None) != value:
                updates[key] = value
    if updates:
        for key, value in updates.items():
            setattr(aircraft, key, value)
        aircraft.save(update_fields=list(updates))
    return aircraft


# ---------------------------------------------------------------------------
# Verified mappers
# ---------------------------------------------------------------------------

def ingest_airports_list(data, **_):
    """Delegate to the validated airport service used by the cron job."""
    from .services.airports_ingest import save_airports
    stats = save_airports(data)
    result = IngestResult(skipped=stats["skipped"], failed=stats["failed"], stats=stats)
    for key in ("created", "updated", "unchanged"):
        result.add(f"airports_{key}", stats[key])
    return result


def ingest_live_flights(data, **_):
    """Use one validated ingestion service for canonical and legacy payloads."""
    from .services.live_flights_ingest import save_live_flights, clean_adshex
    if not isinstance(data, dict):
        raise ValueError("Invalid live flights payload")
    if "flights" in data:
        if not isinstance(data["flights"], list):
            raise ValueError("Flights must be a list")
        normalized = data
    elif isinstance(data.get("aircraft"), list):
        rows = []
        for row in data["aircraft"]:
            if not isinstance(row, dict):
                rows.append(row)
                continue
            raw = row.get("fields")
            raw_hex = raw.get("1") if isinstance(raw, dict) else None
            # Never stringify or reconstruct an inferred protobuf dictionary.
            adshex = clean_adshex(row.get("adshex", raw_hex))
            rows.append({**row, "adshex": adshex})
        normalized = {"flights": rows}
    else:
        raise ValueError("Missing flights or aircraft list")
    stats = save_live_flights(normalized)
    result = IngestResult(skipped=stats["skipped"], failed=stats["failed"], stats=stats)
    for key in ("aircraft_created", "aircraft_existing", "flights_created", "flights_matched", "positions_created", "positions_existing"):
        result.add(key, stats[key])
    if stats["total_received"] and not stats["processed"]:
        result.note = "No aircraft passed ingestion validation"
    return result


def ingest_flight_path(data, target=None, path_ends_at=None, **_):
    """
    ``{"info": {...}, "route": {"pos": {offset: [lat, lon, alt, speed, extra]}}}``
    -> Flight + FlightPathPoint.

    The ``pos`` keys are **seconds of offset, not unix timestamps** (a real
    response ran 3 … 6945 over a two-hour flight). Absolute times are therefore
    reconstructed by anchoring the newest point to the scrape time, which is
    right for a flight still in the air and approximate for one that has landed.
    Pass ``path_ends_at`` to anchor it yourself.
    """
    result = IngestResult()
    info = data.get("info") if isinstance(data, dict) else None
    positions = ((data.get("route") or {}).get("pos") or {}) if isinstance(data, dict) else {}
    if not isinstance(positions, dict) or not positions:
        result.note = "no route points"
        return result

    info = info if isinstance(info, dict) else {}
    identifier = _text(first(info, "fid") or target, 32)
    if not identifier:
        result.note = "no flight id"
        return result

    flight, created = Flight.objects.get_or_create(
        planefinder_fid=identifier,
        defaults={
            "callsign": _text(info.get("cs"), 16),
            "route": _text(info.get("route"), 32),
            "source": DataSource.PLANEFINDER,
            "info_raw": info or None,
        })
    result.add("flights_created" if created else "flights_updated")

    if registration := _text(info.get("acr"), 16):
        aircraft = upsert_aircraft(info.get("ms"),
                                   registration=registration.upper())
        if aircraft and flight.aircraft_id != aircraft.pk:
            flight.aircraft = aircraft
            flight.save(update_fields=["aircraft"])

    offsets = {}
    for key, point in positions.items():
        offset = to_int(key)
        if offset is None or not isinstance(point, (list, tuple)) or len(point) < 2:
            result.skipped += 1
            continue
        offsets[offset] = point

    if not offsets:
        result.note = "no usable points"
        return result

    # Reuse the anchor this flight's existing points were built from, so a
    # refetch lands on the same absolute times instead of shifting the whole
    # track by the second or two that elapsed since the last scrape.
    anchored = FlightPathPoint.objects.filter(
        flight=flight, offset_seconds__isnull=False).order_by("offset_seconds").first()
    if anchored is not None:
        path_started_at = anchored.recorded_at - timedelta(seconds=anchored.offset_seconds)
    else:
        # First time: the newest point is assumed to be "now", which is right
        # for a flight still in the air and approximate for one that has landed.
        end = to_datetime(path_ends_at) or timezone.now()
        path_started_at = end - timedelta(seconds=max(offsets))

    points = []
    for offset, point in sorted(offsets.items()):
        latitude, longitude = to_float(point[0]), to_float(point[1])
        if latitude is None or longitude is None:
            result.skipped += 1
            continue
        points.append(FlightPathPoint(
            flight=flight,
            offset_seconds=offset,
            recorded_at=path_started_at + timedelta(seconds=offset),
            latitude=latitude,
            longitude=longitude,
            altitude_ft=to_int(point[2]) if len(point) > 2 else None,
            speed_kts=to_float(point[3]) if len(point) > 3 else None,
            extra=_text(point[4], 32) if len(point) > 4 else "",
        ))

    before = FlightPathPoint.objects.filter(flight=flight).count()
    FlightPathPoint.objects.bulk_create(points, batch_size=BATCH_SIZE, ignore_conflicts=True)
    inserted = FlightPathPoint.objects.filter(flight=flight).count() - before
    result.add("path_points", inserted)
    result.add("path_points_duplicate", len(points) - inserted)

    if points:
        flight.last_seen_at = points[-1].recorded_at
        flight.save(update_fields=["last_seen_at"])
    return result


def ingest_flight_search(data, **_):
    """``{"bl", "acr", "ms", "act", "acd"}`` -> Aircraft."""
    result = IngestResult()
    if not isinstance(data, dict):
        result.note = "not an object"
        return result
    adshex = data.get("ms")
    if not adshex:
        result.note = "no adshex in payload"
        return result
    aircraft = upsert_aircraft(
        adshex,
        registration=_text(data.get("acr"), 16).upper(),
        type_code=_text(data.get("act"), 8).upper(),
        model=_text(data.get("acd"), 128),
        is_blocked=bool(data.get("bl")),
    )
    if aircraft:
        result.add("aircraft")
    return result


def ingest_aircraft_live_data(data, **_):
    """
    The documented ``parse()`` output — ``{"flight", "aircraft", "telemetry",
    "schedule"}`` -> Aircraft + Airline + Flight + FlightSchedule + a position.
    """
    result = IngestResult()
    if not isinstance(data, dict):
        result.note = "not an object"
        return result

    ac = data.get("aircraft") or {}
    fl = data.get("flight") or {}
    tm = data.get("telemetry") or {}
    sc = data.get("schedule") or {}

    airline = upsert_airline(ac.get("operator_icao"), name=_text(ac.get("operator"), 255))
    if airline:
        result.add("airlines")

    aircraft = upsert_aircraft(
        ac.get("adshex"),
        registration=_text(ac.get("registration"), 16).upper(),
        manufacturer=_text(ac.get("manufacturer"), 128),
        model=_text(ac.get("model"), 128),
        series=_text(ac.get("series"), 64),
        type_name=_text(ac.get("type"), 128),
        type_code=_text(ac.get("type_code"), 8).upper(),
        construction_number=_text(ac.get("construction_number"), 64),
        line_number=_text(ac.get("line_number"), 64),
        engine_count=to_int(ac.get("engine_count")),
        engine_type=_text(ac.get("engine_type"), 64),
        engine_description=_text(ac.get("engine_description"), 255),
        operator=airline,
        operator_name=_text(ac.get("operator"), 255),
    )
    if aircraft:
        result.add("aircraft")

    departure = upsert_airport(fl.get("departure_airport"))
    arrival = upsert_airport(fl.get("arrival_airport"))
    diversion = upsert_airport(fl.get("diversion_airport"))
    result.add("airports", sum(1 for a in (departure, arrival, diversion) if a))

    callsign = _text(fl.get("callsign"), 16)
    flight_number = _text(fl.get("flight_number"), 16)
    if not (callsign or flight_number):
        result.note = "payload has no flight identity"
        return result

    flight, created = Flight.objects.get_or_create(
        callsign=callsign, flight_number=flight_number,
        departure_airport=departure, arrival_airport=arrival,
        defaults={"source": DataSource.PLANEFINDER})
    result.add("flights_created" if created else "flights_updated")

    flight.airline = airline or flight.airline
    flight.aircraft = aircraft or flight.aircraft
    flight.diversion_airport = diversion or flight.diversion_airport
    flight.route = _text(fl.get("route"), 32) or flight.route
    flight.service_type = _text(fl.get("service_type"), 32) or flight.service_type
    flight.days_of_operation = _text(fl.get("days_of_operation"), 16) or flight.days_of_operation
    flight.codeshares = fl.get("codeshares") or flight.codeshares
    flight.passenger_classes = fl.get("passenger_classes") or flight.passenger_classes
    flight.seats = to_int(fl.get("seats")) or flight.seats
    flight.is_cancelled = bool(fl.get("cancelled"))
    flight.state = FlightState.CANCELLED if flight.is_cancelled else (
        FlightState.EN_ROUTE if tm.get("lat") is not None else flight.state)
    flight.last_seen_at = timezone.now()
    flight.save()

    schedule_fields = {
        "departure_scheduled": to_datetime(sc.get("departure_time_scheduled")),
        "departure_estimated": to_datetime(sc.get("departure_time_estimated")),
        "departure_actual": to_datetime(sc.get("departure_time_actual")),
        "departure_best": to_datetime(sc.get("departure_time_best")),
        "departure_terminal": _text(sc.get("departure_terminal"), 16),
        "departure_gate": _text(sc.get("departure_gate"), 16),
        "departure_delay_status": _text(sc.get("departure_delay_status"), 16),
        "arrival_scheduled": to_datetime(sc.get("arrival_time_scheduled")),
        "arrival_estimated": to_datetime(sc.get("arrival_time_estimated")),
        "arrival_actual": to_datetime(sc.get("arrival_time_actual")),
        "arrival_best": to_datetime(sc.get("arrival_time_best")),
        "arrival_terminal": _text(sc.get("arrival_terminal"), 16),
        "arrival_gate": _text(sc.get("arrival_gate"), 16),
        "arrival_baggage_claim": _text(sc.get("arrival_baggage_claim"), 16),
        "arrival_delay_status": _text(sc.get("arrival_delay_status"), 16),
        "upstream_updated_at": to_datetime(sc.get("last_update_time")),
    }
    if any(v for v in schedule_fields.values()):
        FlightSchedule.objects.update_or_create(flight=flight, defaults=schedule_fields)
        result.add("schedules")

    latitude, longitude = to_float(tm.get("lat")), to_float(tm.get("lon"))
    if aircraft is not None and latitude is not None and longitude is not None:
        _, made = FlightPosition.objects.get_or_create(
            adshex=aircraft.adshex,
            recorded_at=to_datetime(tm.get("pos_update_time")) or timezone.now(),
            source=DataSource.PLANEFINDER,
            defaults={
                "flight": flight, "aircraft": aircraft,
                "callsign": callsign, "flight_number": flight_number,
                "registration": _text(ac.get("registration"), 16).upper(),
                "aircraft_type": _text(ac.get("type_code"), 16),
                "route": _text(fl.get("route"), 32),
                "latitude": latitude, "longitude": longitude,
                "altitude_ft": to_int(tm.get("altitude")),
                "heading": to_float(tm.get("heading")),
                "speed_kts": to_float(tm.get("speed")),
                "vertical_rate_fpm": to_int(tm.get("vert_rate")),
                "squawk": _text(tm.get("squawk"), 8),
                "is_on_ground": tm.get("is_on_ground"),
            })
        result.add("positions", int(made))
    return result


# ---------------------------------------------------------------------------
# Unverified mappers — shapes never observed (Cloudflare)
# ---------------------------------------------------------------------------

def _board_entry(airport, kind, row):
    """
    One arrivals/departures row. The upstream spelling is unknown, so every
    field is probed and the untouched row is kept in ``payload``.
    """
    flight_number = _text(first(row, "flightNumber", "flight_number", "fn", "flight"), 16)
    scheduled = to_datetime(first(row, "scheduledTime", "scheduled", "sta", "std",
                                  "timeScheduled", "scheduled_time"))
    if not flight_number and not scheduled:
        return None, False

    other = first(row, "origin", "destination", "from", "to",
                  "originIATA", "destinationIATA", "airport")
    if isinstance(other, dict):
        other = first(other, "iata", "code", "iataCode")

    entry, created = AirportBoardEntry.objects.update_or_create(
        airport=airport, kind=kind, flight_number=flight_number, scheduled_time=scheduled,
        defaults={
            "callsign": _text(first(row, "callsign", "cs"), 16),
            "airline_name": _text(first(row, "airline", "airlineName", "operator"), 255)
            if not isinstance(first(row, "airline"), dict)
            else _text(first(first(row, "airline"), "name"), 255),
            "other_airport_iata": _text(other, 3).upper(),
            "estimated_time": to_datetime(first(row, "estimatedTime", "estimated", "eta", "etd")),
            "actual_time": to_datetime(first(row, "actualTime", "actual", "ata", "atd")),
            "terminal": _text(first(row, "terminal", "term"), 16),
            "gate": _text(first(row, "gate"), 16),
            "status_text": _text(first(row, "status", "statusText", "state"), 64),
            "aircraft_type": _text(first(row, "aircraftType", "type", "act"), 16),
            "registration": _text(first(row, "registration", "reg", "acr"), 16).upper(),
            "payload": row,
        })
    return entry, created


def _ingest_board(data, kind, key):
    result = IngestResult(note="row shape unverified — raw row kept in payload")
    if not isinstance(data, dict):
        result.note = "not an object"
        return result
    airport = upsert_airport(data.get("airport_iata"))
    rows = data.get(key)
    if airport is None or not isinstance(rows, list):
        result.note = "no airport or no rows"
        return result

    for row in rows:
        if not isinstance(row, dict):
            result.skipped += 1
            continue
        entry, created = _board_entry(airport, kind, row)
        if entry is None:
            result.skipped += 1
        else:
            result.add("board_created" if created else "board_updated")
    return result


def ingest_arrivals(data, **_):
    return _ingest_board(data, BoardKind.ARRIVAL, "arrivals")


def ingest_departures(data, **_):
    return _ingest_board(data, BoardKind.DEPARTURE, "departures")


def ingest_airport_details(data, **_):
    """``{"airport_iata", "airport": {...}, "details": [...]}`` -> Airport."""
    result = IngestResult(note="airport object shape unverified — kept in details_raw")
    if not isinstance(data, dict):
        result.note = "not an object"
        return result
    iata = _text(data.get("airport_iata"), 3)
    if not iata:
        result.note = "no airport_iata"
        return result

    info = data.get("airport") if isinstance(data.get("airport"), dict) else {}
    airport = upsert_airport(
        iata,
        icao=_text(first(info, "icao", "ICAO", "icaoCode"), 4).upper(),
        name=_text(first(info, "name", "airportName", "label"), 255),
        city=_text(first(info, "city", "cityName", "municipality"), 128),
        country=_text(first(info, "country", "countryName"), 128),
        country_code=_text(first(info, "countryCode", "country_code", "cc"), 2).upper(),
        latitude=to_float(first(info, "lat", "latitude")),
        longitude=to_float(first(info, "lon", "lng", "longitude")),
        timezone_name=_text(first(info, "timezone", "tz", "timezoneName"), 64),
    )
    if airport is None:
        result.note = "airport could not be stored"
        return result

    airport.details_raw = data.get("details") or data
    airport.details_fetched_at = timezone.now()
    airport.save(update_fields=["details_raw", "details_fetched_at"])
    result.add("airports")
    return result


def ingest_airline_schedule(data, **_):
    """``{"airport_iata", "flights": [{...}]}`` -> Flight rows."""
    result = IngestResult(note="flight row shape unverified — kept in info_raw")
    if not isinstance(data, dict):
        result.note = "not an object"
        return result
    rows = data.get("flights")
    if not isinstance(rows, list):
        result.note = "no flights list"
        return result

    for row in rows:
        if not isinstance(row, dict):
            result.skipped += 1
            continue
        identifier = _text(first(row, "fid", "id", "flightId"), 32)
        callsign = _text(first(row, "callsign", "cs"), 16)
        flight_number = _text(first(row, "flightNumber", "flight_number", "fn"), 16)
        if not (identifier or callsign or flight_number):
            result.skipped += 1
            continue

        lookup = ({"planefinder_fid": identifier} if identifier
                  else {"callsign": callsign, "flight_number": flight_number})
        flight, created = Flight.objects.get_or_create(
            **lookup,
            defaults={
                "callsign": callsign,
                "flight_number": flight_number,
                "route": _text(first(row, "route"), 32),
                "source": DataSource.PLANEFINDER,
                "info_raw": row,
            })
        if not created:
            flight.info_raw = row
            flight.save(update_fields=["info_raw"])
        result.add("flights_created" if created else "flights_updated")

        departure = upsert_airport(first(row, "origin", "from", "aporgia"))
        arrival = upsert_airport(first(row, "destination", "to", "apdstia"))
        updates = {}
        if departure and not flight.departure_airport_id:
            updates["departure_airport"] = departure
        if arrival and not flight.arrival_airport_id:
            updates["arrival_airport"] = arrival
        if updates:
            for key, value in updates.items():
                setattr(flight, key, value)
            flight.save(update_fields=list(updates))
    return result


# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------

INGESTORS = {
    "planefinder_airports_list": ingest_airports_list,
    "planefinder_live_flights": ingest_live_flights,
    "live_flights": ingest_live_flights,
    "planefinder_flight_path": ingest_flight_path,
    "planefinder_flight_search": ingest_flight_search,
    "planefinder_aircraft_live_data": ingest_aircraft_live_data,
    "planefinder_arrivals": ingest_arrivals,
    "planefinder_departures": ingest_departures,
    "planefinder_airport_details": ingest_airport_details,
    "planefinder_airline_schedule": ingest_airline_schedule,
    # RadarBox has never returned data here (401 / timeout), so there is no
    # payload to map. Deliberately absent rather than guessed.
}


# Only the two independently validated writers are approved for automatic ingestion.
APPROVED_INGESTORS = frozenset({
    "live_flights", "planefinder_live_flights", "planefinder_airports_list",
})


def validate_ingestion_payload(scraper, data):
    """Validate the envelope before any domain-model writes."""
    key = str(scraper).rsplit(".", 1)[-1]
    if not isinstance(data, dict):
        raise ValueError("Expected a structured ingestion payload")
    if data.get("success") is False or data.get("found") is False or data.get("status") in ("error", "failed", "blocked"):
        raise ValueError("Unsuccessful upstream response")
    provenance = data.get("provenance")
    if (data.get("historical") is True or data.get("coverage") is not None
            or data.get("details_level") is not None
            or (isinstance(provenance, dict) and provenance.get("mode") in ("historical_replay", "local_snapshot"))):
        raise ValueError("Replay or partial response is not approved for ingestion")
    if key == "planefinder_airports_list":
        if data.get("success") is not True or not isinstance(data.get("payload"), list) or not data["payload"]:
            raise ValueError("Missing or unsuccessful airport payload")
    elif key in ("live_flights", "planefinder_live_flights"):
        if not isinstance(data.get("flights"), list):
            raise ValueError("Canonical flights list required")
    else:
        raise ValueError("Ingestion mapping not approved")


def ingest(scraper, data, **context):
    """Store approved canonical data; retain other results for separate review."""
    key = str(scraper).rsplit(".", 1)[-1]
    if key not in APPROVED_INGESTORS:
        return IngestResult(note=f"Ingestion deferred for {key}")
    validate_ingestion_payload(key, data)
    return INGESTORS[key](data, **context)
