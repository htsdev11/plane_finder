
from django.core.management.base import BaseCommand

from api.services.database_maintenance import (
    run_database_maintenance,
)


class Command(BaseCommand):

    help = (
        "Audit and safely repair database "
        "relationships and stale scraper runs."
    )

    def add_arguments(self, parser):

        parser.add_argument(
            "--apply",
            action="store_true",
            help="Apply database changes",
        )

        parser.add_argument(
            "--close-stale-runs",
            action="store_true",
            help=(
                "Close the explicitly selected "
                "abandoned scraper runs"
            ),
        )

    def handle(self, *args, **options):

        dry_run = not options["apply"]

        self.stdout.write("=" * 60)

        self.stdout.write(
            self.style.WARNING(
                "[DRY RUN] Database maintenance"
            )
            if dry_run
            else "[STARTED] Database maintenance"
        )

        self.stdout.write("=" * 60)

        result = run_database_maintenance(
            dry_run=dry_run,
            close_stale_runs=options[
                "close_stale_runs"
            ],
        )

        aircraft = result[
            "aircraft_relationships"
        ]

        stale = result["stale_scrape_runs"]

        self.stdout.write(
            "\nAIRCRAFT RELATIONSHIPS"
        )

        self.stdout.write("-" * 60)

        for key in (
            "total_candidates",
            "recoverable",
            "updated",
            "unmatched",
            "ambiguous",
        ):

            label = (
                key.replace("_", " ").title()
            )

            self.stdout.write(
                f"{label:30}: {aircraft[key]}"
            )

        self.stdout.write(
            "\nSTALE SCRAPER RUNS"
        )

        self.stdout.write("-" * 60)

        self.stdout.write(
            f"Stale runs found : "
            f"{stale['stale_runs']}"
        )

        self.stdout.write(
            f"Runs updated     : "
            f"{stale['updated']}"
        )

        for run in stale["runs"]:

            self.stdout.write(
                f"Run #{run['id']} | "
                f"{run['scraper']} | "
                f"{run['started_at']}"
            )

        self.stdout.write("=" * 60)

        if dry_run:

            self.stdout.write(
                self.style.WARNING(
                    "[DRY RUN] No database changes made."
                )
            )

        else:

            self.stdout.write(
                self.style.SUCCESS(
                    "[SUCCESS] Maintenance completed."
                )
            )

        self.stdout.write(
            "No records were deleted."
        )

        self.stdout.write("=" * 60)
