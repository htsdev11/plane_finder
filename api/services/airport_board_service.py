"""Read-only airport boards derived from recently observed, linked flights.

This is not a source of complete airport schedules. No scraper, Redis or
external API calls are made. Missing schedule data is never synthesized.
"""
from datetime import timedelta, timezone as utc_timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.db.models import OuterRef, Subquery
from django.utils import timezone

from api.models import Airport, Flight, FlightPosition

DEFAULT_WINDOW_MINUTES = 30
DEFAULT_MAX_VALUE = 100
MAX_WINDOW_MINUTES = 180
MAX_VALUE = 500


class AirportNotFound(ValueError):
    pass


class AmbiguousAirport(ValueError):
    pass


def find_airport(code):
    if len(code) == 3:
        airport = Airport.objects.filter(iata__iexact=code).first()
        if airport:
            return airport
    else:
        matches = list(Airport.objects.filter(icao__iexact=code).order_by("pk")[:2])
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise AmbiguousAirport(f"Airport ICAO {code} is ambiguous; use IATA")
    raise AirportNotFound(f"Airport {code} not found")


def _epoch(value):
    return int(value.timestamp()) if value is not None else None


def _utc(value):
    return value.astimezone(utc_timezone.utc).strftime("%H:%M") if value else None


def _local(value, airport, fmt):
    if not value or not airport or not airport.timezone_name:
        return None
    try:
        return value.astimezone(ZoneInfo(airport.timezone_name)).strftime(fmt)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def _airport_fields(prefix, airport):
    return {
        prefix + "ci": getattr(airport, "city", "") or "",
        prefix + "co": getattr(airport, "country", "") or "",
        prefix + "ia": getattr(airport, "iata", "") or "",
        prefix + "ic": getattr(airport, "icao", "") or "",
        prefix + "na": getattr(airport, "name", "") or "",
        prefix + "la": getattr(airport, "latitude", None),
        prefix + "lo": getattr(airport, "longitude", None),
    }


def _numeric_fid(value):
    # This is the upstream ID, never the database primary key.
    try:
        return int(value) if value is not None and str(value).isdigit() else None
    except (ValueError, TypeError):
        return None


def shape_flight(flight, position, kind):
    origin, destination = flight.departure_airport, flight.arrival_airport
    airline, aircraft = flight.airline, flight.aircraft
    schedule = getattr(flight, "schedule", None)
    dep = getattr(schedule, "departure_scheduled", None)
    arr = getattr(schedule, "arrival_scheduled", None)
    dep_actual = getattr(schedule, "departure_actual", None)
    arr_actual = getattr(schedule, "arrival_actual", None)
    time_prefix = "arrival" if kind == "arrival" else "departure"

    # Telemetry confirms observations, not a landing, departure or cancellation.
    if position.is_on_ground is True:
        state, label = "observed_on_ground", "Observed on ground"
    elif position.is_on_ground is False:
        state, label = "observed_airborne", "Observed airborne"
    else:
        state, label = "observed", "Recently observed"

    duration = flight.duration_minutes
    distance = flight.distance_km
    row = {
        "fid": _numeric_fid(flight.planefinder_fid),
        "flight_id": flight.pk,
        "acd": getattr(aircraft, "type_name", "") or getattr(aircraft, "model", "") or "",
        "act": position.aircraft_type or getattr(aircraft, "type_code", "") or "",
        "alia": getattr(airline, "iata", "") or "",
        "alic": getattr(airline, "icao", "") or position.airline_icao or "",
        "alna": getattr(airline, "name", "") or "",
        **_airport_fields("aporg", origin),
        **_airport_fields("apdst", destination),
        "fnia": position.flight_number or flight.flight_number or "",
        "fnic": position.callsign or flight.callsign or "",
        "status": state,
        "statusLabel": {
            "text": label, "trans": "", "bg": "", "label": state,
            "ts": _epoch(position.recorded_at),
        },
        # Populate genuine stored schedule values only, if available.
        "deps": _local(dep, origin, "%H:%M"),
        "arrs": _local(arr, destination, "%H:%M"),
        "depsu": _epoch(dep), "arrsu": _epoch(arr),
        "depsts": _epoch(dep), "arrsts": _epoch(arr),
        "depc": _epoch(getattr(schedule, "departure_best", None)),
        "arrc": _epoch(getattr(schedule, "arrival_best", None)),
        "deps_utc": _utc(dep), "arrs_utc": _utc(arr),
        "depdate": _local(dep, origin, "%Y-%m-%d"),
        "arrdate": _local(arr, destination, "%Y-%m-%d"),
        "arrdateShort": _local(arr, destination, "%d %b"),
        "departure": _local(dep_actual, origin, "%H:%M"),
        "arrival": _local(arr_actual, destination, "%H:%M"),
        "estimatedTime": _epoch(getattr(schedule, time_prefix + "_estimated", None)),
        "actualTime": _epoch(getattr(schedule, time_prefix + "_actual", None)),
        "bestTime": _epoch(getattr(schedule, time_prefix + "_best", None)),
        "terminal": getattr(schedule, time_prefix + "_terminal", "") or None,
        "gate": getattr(schedule, time_prefix + "_gate", "") or None,
        "duration": f"{duration // 60}h {duration % 60:02d}m" if duration is not None else None,
        "durationTs": duration * 60 if duration is not None else None,
        "distance": round(distance) if distance is not None else None,
        "distance_unit": "km",
        "departureRelative": None,
        "arrivalRelative": None,
        "progress": None,
        "replay": False,
        "isFuture": False,
        # Extra live-observation fields, without changing legacy key names.
        "registration": position.registration or getattr(aircraft, "registration", "") or "",
        "adshex": position.adshex or getattr(aircraft, "adshex", "") or "",
        "latitude": position.latitude,
        "longitude": position.longitude,
        "altitude_ft": position.altitude_ft,
        "speed_kts": position.speed_kts,
        "heading": position.heading,
        "recorded_at": position.recorded_at.isoformat(),
    }
    return row


def get_airport_board(code, kind, *, max_value=DEFAULT_MAX_VALUE,
                      window_minutes=DEFAULT_WINDOW_MINUTES):
    if kind not in ("arrival", "departure"):
        raise ValueError("Unsupported airport board kind")
    if not 1 <= max_value <= MAX_VALUE or not 1 <= window_minutes <= MAX_WINDOW_MINUTES:
        raise ValueError("Invalid board limits")

    airport = find_airport(code)
    now = timezone.now()
    cutoff = now - timedelta(minutes=window_minutes)
    fk = "arrival_airport" if kind == "arrival" else "departure_airport"

    # An actual recent non-playback position is required. Flight.last_seen_at
    # alone could reflect metadata updates rather than a live position.
    latest_position = FlightPosition.objects.filter(
        flight_id=OuterRef("pk"), is_playback=False,
        recorded_at__gte=cutoff, recorded_at__lte=now,
    ).order_by("-recorded_at", "-pk")

    queryset = Flight.objects.filter(**{fk: airport}).annotate(
        board_position_id=Subquery(latest_position.values("pk")[:1]),
        board_recorded_at=Subquery(latest_position.values("recorded_at")[:1]),
    ).filter(board_position_id__isnull=False).select_related(
        "airline", "aircraft", "departure_airport", "arrival_airport", "schedule"
    ).order_by("-board_recorded_at", "-pk")

    # One extra result indicates truncation without an expensive total count.
    flights = list(queryset[:max_value + 1])
    truncated = len(flights) > max_value
    flights = flights[:max_value]
    positions = FlightPosition.objects.in_bulk(
        [flight.board_position_id for flight in flights]
    )
    rows = [
        shape_flight(flight, positions[flight.board_position_id], kind)
        for flight in flights if flight.board_position_id in positions
    ]

    return {
        "list": rows,
        "hasEarlier": False,
        "hasLater": False,
        "airport_code": airport.iata,
        "kind": kind,
        "coverage": "observed_live_flights",
        "complete_schedule": False,
        "window_minutes": window_minutes,
        "as_of": now.isoformat(),
        "returned_count": len(rows),
        "truncated": truncated,
    }
