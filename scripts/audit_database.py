
"""
Read-only database integrity audit.

Run:
    python manage.py shell < scripts/audit_database.py
"""

from django.db.models import Count
from api.models import (
    Airport,
    Aircraft,
    Airline,
    Flight,
    FlightPosition,
    FlightPathPoint,
    ScrapeRun,
)

HEX_PATTERN = r"^[0-9a-fA-F]{6}$"
IATA_PATTERN = r"^[A-Z]{3}$"


def heading(title):
    print()
    print("=" * 65)
    print(title)
    print("=" * 65)


# ---------------------------------------------------------
# 1. Database totals
# ---------------------------------------------------------

heading("DATABASE TOTALS")

models = [
    Airport,
    Airline,
    Aircraft,
    Flight,
    FlightPosition,
    FlightPathPoint,
    ScrapeRun,
]

for model in models:
    print(f"{model.__name__:25}: {model.objects.count()}")


# ---------------------------------------------------------
# 2. Aircraft identifier audit
# ---------------------------------------------------------

heading("AIRCRAFT IDENTIFIER AUDIT")

invalid_aircraft = Aircraft.objects.exclude(
    adshex__regex=HEX_PATTERN
)

print("Total aircraft:", Aircraft.objects.count())
print("Invalid aircraft identifiers:", invalid_aircraft.count())

print(
    "Colon-prefixed identifiers:",
    invalid_aircraft.filter(
        adshex__startswith=":"
    ).count()
)

print(
    "Other invalid identifiers:",
    invalid_aircraft.exclude(
        adshex__startswith=":"
    ).count()
)

print()
print("Invalid aircraft samples:")

for aircraft in invalid_aircraft.values(
    "id",
    "adshex",
    "registration",
    "type_code",
    "source",
)[:30]:
    print(aircraft)


# ---------------------------------------------------------
# 3. Related flights
# ---------------------------------------------------------

heading("FLIGHTS LINKED TO INVALID AIRCRAFT")

affected_flights = Flight.objects.filter(
    aircraft__in=invalid_aircraft
)

print("Affected flights:", affected_flights.count())

for flight in affected_flights.values(
    "id",
    "flight_number",
    "callsign",
    "aircraft__adshex",
    "route",
)[:20]:
    print(flight)


# ---------------------------------------------------------
# 4. Position audit
# ---------------------------------------------------------

heading("FLIGHT POSITION AUDIT")

invalid_positions = FlightPosition.objects.exclude(
    adshex__regex=HEX_PATTERN
)

print("Total positions:", FlightPosition.objects.count())
print("Invalid position identifiers:", invalid_positions.count())

print(
    "Positions linked to invalid aircraft:",
    FlightPosition.objects.filter(
        aircraft__in=invalid_aircraft
    ).count()
)

print(
    "Positions without aircraft:",
    FlightPosition.objects.filter(
        aircraft__isnull=True
    ).count()
)

print(
    "Positions without flight:",
    FlightPosition.objects.filter(
        flight__isnull=True
    ).count()
)

print()
print("Invalid position samples:")

for position in invalid_positions.values(
    "id",
    "adshex",
    "callsign",
    "flight_number",
    "registration",
    "recorded_at",
    "source",
)[:20]:
    print(position)


# ---------------------------------------------------------
# 5. Airport code audit
# ---------------------------------------------------------

heading("AIRPORT CODE AUDIT")

invalid_airports = Airport.objects.exclude(
    iata__regex=IATA_PATTERN
)

print("Total airports:", Airport.objects.count())
print("Invalid IATA codes:", invalid_airports.count())

for airport in invalid_airports.values(
    "id",
    "iata",
    "icao",
    "name",
    "country",
)[:30]:
    print(airport)


# ---------------------------------------------------------
# 6. Duplicate position audit
# ---------------------------------------------------------

heading("DUPLICATE POSITION AUDIT")

duplicates = (
    FlightPosition.objects
    .exclude(adshex="")
    .values(
        "adshex",
        "recorded_at",
        "source",
    )
    .annotate(total=Count("id"))
    .filter(total__gt=1)
)

print("Duplicate position groups:", duplicates.count())

for duplicate in duplicates[:10]:
    print(duplicate)


# ---------------------------------------------------------
# 7. Flight ID audit
# ---------------------------------------------------------

heading("FLIGHT ID AUDIT")

print("Total flights:", Flight.objects.count())

print(
    "Flights with PlaneFinder FID:",
    Flight.objects.exclude(
        planefinder_fid__isnull=True
    ).exclude(
        planefinder_fid=""
    ).count()
)

print(
    "Flights without PlaneFinder FID:",
    Flight.objects.filter(
        planefinder_fid__isnull=True
    ).count()
)

print()
print("Existing PlaneFinder FID samples:")

for flight in Flight.objects.exclude(
    planefinder_fid__isnull=True
).exclude(
    planefinder_fid=""
).values(
    "id",
    "planefinder_fid",
    "flight_number",
    "callsign",
    "route",
)[:15]:
    print(flight)


# ---------------------------------------------------------
# 8. Scraper execution history
# ---------------------------------------------------------

heading("SCRAPER EXECUTION HISTORY")

runs = (
    ScrapeRun.objects
    .values("scraper", "status")
    .annotate(total=Count("id"))
    .order_by("scraper", "status")
)

for run in runs:
    print(
        f"{run['scraper']:35} "
        f"{run['status']:15} "
        f"{run['total']}"
    )


heading("AUDIT COMPLETED")

print("Read-only audit completed.")
print("No database records were modified or deleted.")
