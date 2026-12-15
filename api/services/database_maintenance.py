
"""
Safe database maintenance for the flight tracker.

Features:
- Dry-run mode by default
- Backfill aircraft relationships
- Reject ambiguous aircraft matches
- Mark explicitly selected stale scraper runs as failed
- Preserve historical data
- Transactional database updates
"""

import logging

from datetime import timedelta
from collections import defaultdict

from django.db import transaction
from django.db.models.functions import Lower
from django.utils import timezone

from ..models import (
    Aircraft,
    FlightPosition,
    ScrapeRun,
    ScrapeStatus,
)


logger = logging.getLogger(__name__)

HEX_PATTERN = r"^[0-9a-fA-F]{6}$"

BATCH_SIZE = 1000

STALE_RUN_HOURS = 24

STALE_RUN_IDS = (24, 25, 29, 42)


# =========================================================
# Aircraft Relationship Backfill
# =========================================================

@transaction.atomic
def backfill_aircraft_relationships(dry_run=True):

    stats = {
        "total_candidates": 0,
        "recoverable": 0,
        "updated": 0,
        "unmatched": 0,
        "ambiguous": 0,
        "dry_run": dry_run,
    }

    aircraft_map = defaultdict(list)

    aircraft_rows = (
        Aircraft.objects
        .filter(adshex__regex=HEX_PATTERN)
        .annotate(normalized_hex=Lower("adshex"))
        .values_list("normalized_hex", "pk")
    )

    for adshex, aircraft_id in aircraft_rows.iterator(
        chunk_size=BATCH_SIZE
    ):
        aircraft_map[adshex].append(aircraft_id)

    positions = (
        FlightPosition.objects
        .filter(
            aircraft__isnull=True,
            adshex__regex=HEX_PATTERN,
        )
        .values_list("pk", "adshex")
    )

    if not dry_run:
        positions = positions.select_for_update()

    grouped_positions = defaultdict(list)

    for position_id, adshex in positions.iterator(
        chunk_size=BATCH_SIZE
    ):

        stats["total_candidates"] += 1

        matches = aircraft_map.get(
            adshex.lower(),
            [],
        )

        if not matches:

            stats["unmatched"] += 1

            continue

        if len(matches) != 1:

            stats["ambiguous"] += 1

            continue

        aircraft_id = matches[0]

        grouped_positions[aircraft_id].append(
            position_id
        )

        stats["recoverable"] += 1

    if dry_run:
        return stats

    for aircraft_id, position_ids in grouped_positions.items():

        for start in range(
            0,
            len(position_ids),
            BATCH_SIZE
        ):

            batch = position_ids[
                start:start + BATCH_SIZE
            ]

            updated = (
                FlightPosition.objects
                .filter(
                    pk__in=batch,
                    aircraft__isnull=True,
                )
                .update(
                    aircraft_id=aircraft_id
                )
            )

            stats["updated"] += updated

    return stats


# =========================================================
# Stale ScrapeRun Cleanup
# =========================================================

@transaction.atomic
def cleanup_stale_runs(
    dry_run=True,
    hours=STALE_RUN_HOURS,
    run_ids=STALE_RUN_IDS,
):

    if not isinstance(hours, int) or hours < 1:
        raise ValueError(
            "Hours must be a positive integer"
        )

    cutoff = timezone.now() - timedelta(
        hours=hours
    )

    runs = ScrapeRun.objects.filter(
        pk__in=run_ids,
        status=ScrapeStatus.RUNNING,
        started_at__lt=cutoff,
    )

    if not dry_run:
        runs = runs.select_for_update()

    candidates = list(
        runs.values(
            "id",
            "scraper",
            "started_at",
            "target",
        )
    )

    stats = {
        "stale_runs": len(candidates),
        "updated": 0,
        "dry_run": dry_run,
        "runs": candidates,
    }

    if dry_run:
        return stats

    ids = [
        run["id"]
        for run in candidates
    ]

    stats["updated"] = (
        ScrapeRun.objects
        .filter(
            pk__in=ids,
            status=ScrapeStatus.RUNNING,
        )
        .update(
            status=ScrapeStatus.FAILED,
            error=(
                "Abandoned scraper execution "
                "closed by database maintenance. "
                "Actual termination time unknown."
            ),
            finished_at=timezone.now(),
        )
    )

    return stats


# =========================================================
# Main Maintenance Service
# =========================================================

@transaction.atomic
def run_database_maintenance(
    dry_run=True,
    close_stale_runs=False,
):

    aircraft_stats = (
        backfill_aircraft_relationships(
            dry_run=dry_run
        )
    )

    stale_stats = cleanup_stale_runs(
        dry_run=(
            dry_run or not close_stale_runs
        )
    )

    return {
        "dry_run": dry_run,
        "aircraft_relationships": aircraft_stats,
        "stale_scrape_runs": stale_stats,
    }
