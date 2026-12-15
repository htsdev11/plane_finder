"""Import PlaneFinder CDN airport reference data without deleting existing rows."""
import logging
import math
import re

logger = logging.getLogger(__name__)


def text(value, limit):
    if not isinstance(value, str):
        return ""
    return value.replace("\x00", "").strip()[:limit]


def coordinate(value, limit):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("Invalid coordinate type")
    if not math.isfinite(value) or not -limit <= value <= limit:
        raise ValueError("Invalid coordinate range")
    return float(value)


def normalize_airport(row):
    if not isinstance(row, list) or len(row) != 13:
        raise ValueError("Expected a 13-field airport array")
    iata = text(row[3], 100).upper()
    if not re.fullmatch(r"[A-Z]{3}", iata):
        raise ValueError("Invalid IATA code")
    icao = text(row[4], 100).upper()
    country_code = text(row[12], 100).upper()
    fields = {
        "name": text(row[0], 255),
        "city": text(row[1], 128),
        "country": text(row[2], 128),
        "icao": icao if re.fullmatch(r"[A-Z]{4}", icao) else "",
        "latitude": coordinate(row[5], 90),
        "longitude": coordinate(row[6], 180),
        "timezone_name": text(row[11], 64),
        "country_code": country_code if re.fullmatch(r"[A-Z]{2}", country_code) else "",
    }
    # Missing or malformed optional values never erase existing metadata.
    return iata, {k: v for k, v in fields.items() if v != ""}


def save_airports(data):
    from django.db import transaction, DataError, IntegrityError
    from ..models import Airport, DataSource

    if not isinstance(data, dict) or data.get("success") is not True:
        raise ValueError("Upstream airport response was not successful")
    rows = data.get("payload")
    if not isinstance(rows, list) or not rows:
        raise ValueError("Missing or empty airport payload")
    stats = dict(total_received=len(rows), processed=0, created=0, updated=0,
                 unchanged=0, skipped=0, failed=0)
    seen = set()
    for index, row in enumerate(rows):
        try:
            iata, fields = normalize_airport(row)
        except (ValueError, TypeError, OverflowError) as exc:
            logger.warning("Skipping airport row %s: %s", index, exc)
            stats["skipped"] += 1
            continue
        if iata in seen:
            logger.warning("Skipping duplicate IATA %s", iata)
            stats["skipped"] += 1
            continue
        seen.add(iata)
        try:
            with transaction.atomic():
                airport, created = Airport.objects.select_for_update().get_or_create(
                    iata=iata, defaults={**fields, "source": DataSource.PLANEFINDER_CDN}
                )
                if created:
                    outcome = "created"
                else:
                    changed = []
                    for key, value in fields.items():
                        if getattr(airport, key) != value:
                            setattr(airport, key, value)
                            changed.append(key)
                    if changed:
                        airport.save(update_fields=[*changed, "updated_at"])
                        outcome = "updated"
                    else:
                        outcome = "unchanged"
            stats[outcome] += 1
            stats["processed"] += 1
        except (DataError, IntegrityError):
            logger.exception("Failed to save airport %s", iata)
            stats["failed"] += 1
    return stats
