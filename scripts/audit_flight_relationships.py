
"""
Read-only flight relationship audit.

Run:
    python manage.py shell < scripts/audit_flight_relationships.py
"""

from django.db.models import Exists, OuterRef, Q

from api.models import Flight, FlightPosition


def heading(title):
    print()
    print("=" * 65)
    print(title)
    print("=" * 65)


heading("FLIGHT RELATIONSHIP AUDIT")

unlinked = FlightPosition.objects.filter(
    flight__isnull=True
)

print("Total flights:", Flight.objects.count())

print(
    "Total positions:",
    FlightPosition.objects.count()
)

print(
    "Positions without flight:",
    unlinked.count()
)

print(
    "Unlinked positions with aircraft:",
    unlinked.filter(
        aircraft__isnull=False
    ).count()
)

print(
    "Unlinked positions without aircraft:",
    unlinked.filter(
        aircraft__isnull=True
    ).count()
)


heading("FLIGHT IDENTIFICATION DATA")

print(
    "Positions with callsign:",
    unlinked.exclude(
        callsign=""
    ).count()
)

print(
    "Positions with flight number:",
    unlinked.exclude(
        flight_number=""
    ).count()
)

print(
    "Positions with route:",
    unlinked.exclude(
        route=""
    ).count()
)

print(
    "Positions without flight identity:",
    unlinked.filter(
        callsign="",
        flight_number=""
    ).count()
)


heading("POTENTIAL FLIGHT MATCHES")

candidates = unlinked.filter(
    aircraft__isnull=False
).exclude(
    callsign="",
    flight_number=""
)

stats = {
    "candidates": 0,
    "unique_matches": 0,
    "multiple_matches": 0,
    "no_match": 0,
}

samples = {
    "unique_matches": [],
    "multiple_matches": [],
    "no_match": [],
}

for position in candidates.iterator(chunk_size=1000):

    stats["candidates"] += 1

    flights = Flight.objects.filter(
        aircraft_id=position.aircraft_id,
        source=position.source,
        first_seen_at__lte=position.recorded_at,
        last_seen_at__gte=position.recorded_at,
    )

    if position.callsign:
        flights = flights.filter(
            callsign__iexact=position.callsign
        )

    if position.flight_number:
        flights = flights.filter(
            flight_number__iexact=position.flight_number
        )

    if position.route:
        flights = flights.filter(
            route__iexact=position.route
        )

    matches = list(
        flights.values_list("pk", flat=True)[:2]
    )

    if len(matches) == 1:
        outcome = "unique_matches"

    elif len(matches) > 1:
        outcome = "multiple_matches"

    else:
        outcome = "no_match"

    stats[outcome] += 1

    if len(samples[outcome]) < 10:

        samples[outcome].append({
            "position_id": position.pk,
            "aircraft_id": position.aircraft_id,
            "adshex": position.adshex,
            "callsign": position.callsign,
            "flight_number": position.flight_number,
            "route": position.route,
            "recorded_at": position.recorded_at,
            "matching_flight_ids": matches,
        })


heading("MATCHING SUMMARY")

for key, value in stats.items():

    label = key.replace("_", " ").title()

    print(f"{label:30}: {value}")


heading("UNIQUE MATCH SAMPLES")

for sample in samples["unique_matches"]:
    print(sample)


heading("AMBIGUOUS MATCH SAMPLES")

for sample in samples["multiple_matches"]:
    print(sample)


heading("UNMATCHED POSITION SAMPLES")

for sample in samples["no_match"]:
    print(sample)


heading("AUDIT COMPLETED")

print("No database records were modified.")
print("No records were deleted.")
