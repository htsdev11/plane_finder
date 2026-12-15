
import re
import math
import logging

from datetime import datetime, timedelta, timezone as dt_timezone

from django.db import transaction, DataError, IntegrityError

from ..models import (
    Aircraft,
    Airline,
    Airport,
    Flight,
    FlightPosition,
    DataSource,
    FlightState,
)


logger = logging.getLogger(__name__)

SOURCE = DataSource.PLANEFINDER

FLIGHT_MATCH_WINDOW = timedelta(hours=6)


# ---------------------------------------------------------
# Validation Helpers
# ---------------------------------------------------------

def clean_string(value, max_length):

    if value is None:
        return ""

    if not isinstance(value, str):
        return ""

    return value.replace("\x00", "").strip()[:max_length]


def clean_adshex(value):

    if not isinstance(value, str):
        return None

    value = value.strip().lower()

    if not re.fullmatch(r"[0-9a-f]{6}", value):
        return None

    return value


def clean_airline_icao(value):

    if not isinstance(value, str):
        return ""

    value = value.strip().upper()

    if not re.fullmatch(r"[A-Z]{3}", value):
        return ""

    return value


def clean_airport_iata(value):

    if not isinstance(value, str):
        return ""

    value = value.strip().upper()

    if not re.fullmatch(r"[A-Z]{3}", value):
        return ""

    return value


def clean_float(value):

    if value is None or isinstance(value, bool):
        return None

    try:
        value = float(value)

        if not math.isfinite(value):
            return None

        return value

    except (ValueError, TypeError, OverflowError):
        return None


def clean_int(value):

    if value is None or isinstance(value, bool):
        return None

    try:
        value = int(value)

        # PostgreSQL IntegerField range.
        if not -2147483648 <= value <= 2147483647:
            return None

        return value

    except (ValueError, TypeError, OverflowError):
        return None


def clean_timestamp(value):

    if value is None or isinstance(value, bool):
        return None

    try:
        value = float(value)

        if not math.isfinite(value) or value <= 0:
            return None

        # Convert milliseconds to seconds if necessary.
        if value >= 1_000_000_000_000:
            value /= 1000

        return datetime.fromtimestamp(
            value,
            tz=dt_timezone.utc
        )

    except (ValueError, TypeError, OverflowError, OSError):
        return None


def clean_squawk(value):

    if value is None:
        return ""

    value = str(value).strip()

    if re.fullmatch(r"[0-7]{4}", value):
        return value

    return ""


def clean_fid(value):

    if value is None or isinstance(value, bool):
        return None

    value = str(value).strip()

    if not re.fullmatch(r"[0-9]{1,32}", value):
        return None

    if int(value) <= 0:
        return None

    return value


# ---------------------------------------------------------
# Airline
# ---------------------------------------------------------

def save_airline(airline_icao):

    if not airline_icao:
        return None

    airline, _ = Airline.objects.get_or_create(
        icao=airline_icao,
        defaults={
            "source": SOURCE
        }
    )

    return airline


# ---------------------------------------------------------
# Airport
# ---------------------------------------------------------

def save_airport(iata):

    if not iata:
        return None

    airport, _ = Airport.objects.get_or_create(
        iata=iata,
        defaults={
            "source": SOURCE
        }
    )

    return airport


# ---------------------------------------------------------
# Aircraft
# ---------------------------------------------------------

def save_aircraft(
    adshex,
    registration,
    aircraft_type,
    airline
):

    defaults = {
        "source": SOURCE
    }

    if registration:
        defaults["registration"] = registration

    if aircraft_type:
        defaults["type_code"] = aircraft_type

    if airline is not None:
        defaults["operator"] = airline

    aircraft, created = Aircraft.objects.update_or_create(
        adshex=adshex,
        defaults=defaults
    )

    return aircraft, created


# ---------------------------------------------------------
# Flight
# ---------------------------------------------------------

def save_flight(
    item,
    aircraft,
    airline,
    departure,
    arrival,
    recorded_at,
    callsign,
    flight_number,
    route
):

    fid = clean_fid(item.get("fid"))

    # Do not create unidentified empty flight records.
    if not fid and not callsign and not flight_number:
        return None, False

    defaults = {
        "aircraft": aircraft,
        "source": SOURCE,
    }

    if callsign:
        defaults["callsign"] = callsign

    if flight_number:
        defaults["flight_number"] = flight_number

    if route:
        defaults["route"] = route

    if airline is not None:
        defaults["airline"] = airline

    if departure is not None:
        defaults["departure_airport"] = departure

    if arrival is not None:
        defaults["arrival_airport"] = arrival

    altitude = clean_int(item.get("altitude_ft"))
    speed = clean_float(item.get("speed_kts"))

    # Conservative inference for airborne aircraft.
    # Unknown flags are not treated as ground indicators.
    if (
        altitude is not None
        and speed is not None
        and altitude > 5000
        and speed > 100
    ):
        defaults["state"] = FlightState.EN_ROUTE

    flight = None

    # Use a verified upstream ID when available.
    if fid:

        flight = Flight.objects.select_for_update().filter(
            planefinder_fid=fid
        ).first()

    else:

        # Temporary local flight matching while fid is missing.
        queryset = Flight.objects.select_for_update().filter(
            aircraft=aircraft,
            source=SOURCE,
            first_seen_at__lte=recorded_at,
            last_seen_at__gte=(
                recorded_at - FLIGHT_MATCH_WINDOW
            ),
            planefinder_fid__isnull=True
        )

        if callsign:
            queryset = queryset.filter(callsign=callsign)
        else:
            queryset = queryset.filter(
                flight_number=flight_number
            )

        # Avoid merging known different routes or flight numbers.
        from django.db.models import Q

        if route:
            queryset = queryset.filter(
                Q(route=route) | Q(route="")
            )

        if flight_number:
            queryset = queryset.filter(
                Q(flight_number=flight_number)
                | Q(flight_number="")
            )

        flight = queryset.order_by(
            "-last_seen_at"
        ).first()

    # Create a new flight.
    if flight is None:

        flight = Flight.objects.create(
            planefinder_fid=fid,
            first_seen_at=recorded_at,
            last_seen_at=recorded_at,
            **defaults
        )

        return flight, True

    # Older telemetry must not overwrite newer flight data.
    if (
        flight.last_seen_at is None
        or recorded_at >= flight.last_seen_at
    ):

        for key, value in defaults.items():
            setattr(flight, key, value)

        flight.last_seen_at = recorded_at

        flight.save(
            update_fields=[
                *defaults.keys(),
                "last_seen_at",
                "updated_at"
            ]
        )

    return flight, False


# ---------------------------------------------------------
# Flight Position
# ---------------------------------------------------------

def save_position(
    item,
    aircraft,
    flight,
    adshex,
    callsign,
    flight_number,
    registration,
    aircraft_type,
    airline_icao,
    route,
    latitude,
    longitude,
    recorded_at
):

    heading = clean_float(item.get("heading"))
    speed = clean_float(item.get("speed_kts"))

    if heading is not None and not 0 <= heading <= 360:
        heading = None

    if speed is not None and speed < 0:
        speed = None

    defaults = {
        "aircraft": aircraft,
        "flight": flight,

        "callsign": callsign,
        "flight_number": flight_number,
        "registration": registration,
        "aircraft_type": aircraft_type,
        "airline_icao": airline_icao,
        "route": route,

        "latitude": latitude,
        "longitude": longitude,

        "altitude_ft": clean_int(
            item.get("altitude_ft")
        ),

        "heading": heading,
        "speed_kts": speed,

        "vertical_rate_fpm": clean_int(
            item.get("vertical_rate_fpm")
        ),

        "squawk": clean_squawk(
            item.get("squawk")
        ),

        "is_on_ground": (
            item.get("is_on_ground")
            if isinstance(item.get("is_on_ground"), bool)
            else None
        ),

        "is_playback": False,

        "fields_raw": item,
    }

    position, created = FlightPosition.objects.get_or_create(
        adshex=adshex,
        recorded_at=recorded_at,
        source=SOURCE,
        defaults=defaults
    )

    return position, created


# ---------------------------------------------------------
# Process One Aircraft
# ---------------------------------------------------------

@transaction.atomic
def ingest_aircraft(
    item,
    adshex,
    latitude,
    longitude,
    recorded_at
):

    registration = clean_string(
        item.get("registration"), 16
    ).upper()

    aircraft_type = clean_string(
        item.get("aircraft_type"), 8
    ).upper()

    callsign = clean_string(
        item.get("callsign"), 16
    ).upper()

    flight_number = clean_string(
        item.get("flight_number"), 16
    ).upper()

    route = clean_string(
        item.get("route"), 32
    ).upper()

    airline_icao = clean_airline_icao(
        item.get("airline_icao")
    )

    departure_iata = clean_airport_iata(
        item.get("departure_iata")
    )

    arrival_iata = clean_airport_iata(
        item.get("arrival_iata")
    )

    # Fallback: extract airport codes from the route.
    if "-" in route:

        origin, destination = route.split("-", 1)

        departure_iata = (
            departure_iata
            or clean_airport_iata(origin)
        )

        arrival_iata = (
            arrival_iata
            or clean_airport_iata(destination)
        )

    # 1. Airline
    airline = save_airline(airline_icao)

    # 2. Airports
    departure = save_airport(departure_iata)
    arrival = save_airport(arrival_iata)

    # 3. Aircraft
    aircraft, aircraft_created = save_aircraft(
        adshex=adshex,
        registration=registration,
        aircraft_type=aircraft_type,
        airline=airline
    )

    # 4. Flight
    flight, flight_created = save_flight(
        item=item,
        aircraft=aircraft,
        airline=airline,
        departure=departure,
        arrival=arrival,
        recorded_at=recorded_at,
        callsign=callsign,
        flight_number=flight_number,
        route=route
    )

    # 5. Telemetry
    position, position_created = save_position(
        item=item,
        aircraft=aircraft,
        flight=flight,
        adshex=adshex,
        callsign=callsign,
        flight_number=flight_number,
        registration=registration,
        aircraft_type=aircraft_type,
        airline_icao=airline_icao,
        route=route,
        latitude=latitude,
        longitude=longitude,
        recorded_at=recorded_at
    )

    return {
        "aircraft_created": aircraft_created,
        "flight_created": flight_created,
        "flight_updated": (
            flight is not None and not flight_created
        ),
        "position_created": position_created,
    }


# ---------------------------------------------------------
# Main Ingestion Service
# ---------------------------------------------------------

def save_live_flights(data):

    if not isinstance(data, dict):
        raise ValueError("Invalid live flights payload")

    if data.get("success") is False or data.get("found") is False or data.get("status") in ("error", "failed", "blocked"):
        raise ValueError("Unsuccessful live flights response")
    provenance = data.get("provenance")
    if (data.get("historical") is True or data.get("coverage") is not None
            or (isinstance(provenance, dict) and provenance.get("mode") in ("historical_replay", "local_snapshot"))):
        raise ValueError("Replay or partial response is not a canonical live feed")

    flights = data.get("flights")

    if not isinstance(flights, list):
        raise ValueError("Flights must be a list")

    stats = {
        "total_received": len(flights),
        "processed": 0,
        "skipped": 0,
        "failed": 0,

        "aircraft_created": 0,
        "aircraft_existing": 0,

        "flights_created": 0,
        "flights_matched": 0,

        "positions_created": 0,
        "positions_existing": 0,
    }

    for item in flights:

        if not isinstance(item, dict):
            stats["skipped"] += 1
            continue

        raw_adshex = item.get("adshex")

        adshex = clean_adshex(raw_adshex)

        # IMPORTANT: never insert invalid aircraft identifiers.
        if adshex is None:

            logger.warning(
                "Skipping invalid ADS-B hex: %r, callsign: %r",
                raw_adshex,
                item.get("callsign")
            )

            stats["skipped"] += 1
            continue

        latitude = clean_float(
            item.get("latitude")
        )

        longitude = clean_float(
            item.get("longitude")
        )

        if (
            latitude is None
            or longitude is None
            or not -90 <= latitude <= 90
            or not -180 <= longitude <= 180
        ):

            logger.warning(
                "Skipping invalid coordinates for %s",
                adshex
            )

            stats["skipped"] += 1
            continue

        recorded_at = clean_timestamp(
            item.get("timestamp")
        )

        if recorded_at is None:

            logger.warning(
                "Skipping invalid timestamp for %s",
                adshex
            )

            stats["skipped"] += 1
            continue

        try:

            result = ingest_aircraft(
                item=item,
                adshex=adshex,
                latitude=latitude,
                longitude=longitude,
                recorded_at=recorded_at
            )

        except (
            DataError,
            IntegrityError,
            ValueError,
            TypeError,
            OverflowError
        ):

            # Only this aircraft's transaction is rolled back.
            logger.exception(
                "Database ingestion failed for aircraft %s",
                adshex
            )

            stats["failed"] += 1
            continue

        stats["processed"] += 1

        if result["aircraft_created"]:
            stats["aircraft_created"] += 1
        else:
            stats["aircraft_existing"] += 1

        if result["flight_created"]:
            stats["flights_created"] += 1
        elif result["flight_updated"]:
            stats["flights_matched"] += 1

        if result["position_created"]:
            stats["positions_created"] += 1
        else:
            stats["positions_existing"] += 1

    logger.info(
        "Live flights ingestion completed: %s",
        stats
    )

    return stats
