"""
Run a scraper and record it as a ScrapeRun.

    python manage.py scrape --list
    python manage.py scrape arrivals JFK
    python manage.py scrape airline_schedule UAE --kwarg airport_code=DXB
    python manage.py scrape live_flights "40.0,-75.0,41.5,-72.5"
    python manage.py scrape airports_list -o airports.json
    python manage.py scrape arrivals JFK departures JFK --share-browser

This is the entry point to use when a run should be recorded; the scripts in
``scrapers/`` still run on their own without Django and write nothing.
"""

import json

from django.core.management.base import BaseCommand, CommandError

from api.models import ScrapeStatus
from api.scraping import MAX_PAYLOAD_BYTES, SCRAPERS, resolve_spec, run_scraper


class Command(BaseCommand):
    help = "Run one or more scrapers, recording each attempt as a ScrapeRun."

    def add_arguments(self, parser):
        parser.add_argument(
            "spec", nargs="*",
            help="Scraper name followed by its positional arguments. Repeat to "
                 "run several: 'arrivals JFK departures JFK'.")
        parser.add_argument("--list", action="store_true", help="List the known scrapers and exit")
        parser.add_argument(
            "--kwarg", action="append", default=[], metavar="KEY=VALUE",
            help="Extra keyword argument for the scraper (repeatable)")
        parser.add_argument("--headless", action="store_true",
                            help="Chrome headless (Cloudflare passes less often headless)")
        parser.add_argument("--share-browser", action="store_true",
                            help="One Chrome session for all browser scrapes in this call")
        parser.add_argument("-o", "--output", help="Write the scraped JSON to this file")
        parser.add_argument("--no-payload", action="store_true",
                            help="Do not store the payload on the run row")
        parser.add_argument("--max-payload-bytes", type=int, default=MAX_PAYLOAD_BYTES,
                            help=f"Payload size cap in bytes (default {MAX_PAYLOAD_BYTES})")
        parser.add_argument("--raise-errors", action="store_true",
                            help="Re-raise after recording, instead of reporting the failure")
        parser.add_argument("--no-store", action="store_true",
                            help="Record the run but do not write the payload into the models")

    # -- argument plumbing ------------------------------------------------
    def _parse_jobs(self, tokens):
        """Split "arrivals JFK departures JFK" into [(spec, args), ...]."""
        jobs = []
        for token in tokens:
            try:
                spec = resolve_spec(token)
            except KeyError:
                if not jobs:
                    raise CommandError(
                        f"unknown scraper {token!r}. Try --list.")
                jobs[-1][1].append(token)
            else:
                jobs.append([spec, []])
        if not jobs:
            raise CommandError("name at least one scraper, or pass --list")
        return [(spec, tuple(args)) for spec, args in jobs]

    @staticmethod
    def _parse_kwargs(raw):
        kwargs = {}
        for item in raw:
            key, sep, value = item.partition("=")
            if not sep:
                raise CommandError(f"--kwarg expects KEY=VALUE, got {item!r}")
            kwargs[key.strip()] = value.strip()
        return kwargs

    # -- output -----------------------------------------------------------
    def _print_list(self):
        width = max(len(name) for name in SCRAPERS)
        self.stdout.write(self.style.MIGRATE_HEADING("Available scrapers"))
        for name, spec in sorted(SCRAPERS.items()):
            flags = []
            if spec.needs_browser:
                flags.append("chrome")
            if spec.is_async:
                flags.append("async")
            params = " ".join(f"<{p}>" for p in spec.params)
            self.stdout.write(
                f"  {name:<{width}}  {spec.help}"
                f"{'  [' + ', '.join(flags) + ']' if flags else ''}")
            if params:
                self.stdout.write(f"  {'':<{width}}  args: {params}")

    def _report(self, outcome):
        run = outcome.run
        took = f"{run.duration_seconds:.1f}s" if run.duration_seconds is not None else "?"
        label = f"{run.scraper}({run.target or '-'})"

        if outcome.ok:
            self.stdout.write(self.style.SUCCESS(
                f"{label}: {run.record_count if run.record_count is not None else '?'} "
                f"records in {took}  [run {run.pk}]"))
            if outcome.stored is not None:
                self.stdout.write(f"  stored: {outcome.stored}")
            return

        styler = self.style.WARNING if run.status == ScrapeStatus.BLOCKED else self.style.ERROR
        detail = f" HTTP {run.http_status}" if run.http_status else ""
        self.stderr.write(styler(
            f"{label}: {run.status}{detail} after {took}  [run {run.pk}]\n  {run.error}"))
        if run.status == ScrapeStatus.BLOCKED:
            self.stderr.write(
                "  Blocked rather than broken — the bypass needs refreshing, not a retry.")

    # -- main -------------------------------------------------------------
    def handle(self, *args, **options):
        if options["list"]:
            self._print_list()
            return

        jobs = self._parse_jobs(options["spec"])
        kwargs = self._parse_kwargs(options["kwarg"])
        if options["headless"]:
            kwargs["headless"] = True
        max_bytes = 0 if options["no_payload"] else options["max_payload_bytes"]

        browser = None
        if options["share_browser"] and any(spec.needs_browser for spec, _ in jobs):
            # Imported here so the HTTP-only scrapers never need seleniumbase.
            from scrapers._browser import PlaneFinderBrowser

            browser = PlaneFinderBrowser(headless=options["headless"])
            browser.start()

        results, failures = [], 0
        try:
            for spec, job_args in jobs:
                call_kwargs = dict(kwargs)
                if browser is not None and spec.needs_browser:
                    # A dead chromedriver session would otherwise turn every
                    # remaining job into an instant failure.
                    if not browser.is_alive():
                        self.stderr.write(self.style.WARNING(
                            "  Chrome session died — restarting before the next scrape"))
                        browser.restart()
                    call_kwargs["browser"] = browser
                    call_kwargs.pop("headless", None)
                outcome = run_scraper(spec, *job_args, max_payload_bytes=max_bytes,
                                      raise_errors=options["raise_errors"],
                                      store=not options["no_store"], **call_kwargs)
                self._report(outcome)
                results.append(outcome)
                failures += not outcome.ok
        finally:
            if browser is not None:
                browser.close()

        if options["output"]:
            payload = (results[0].data if len(results) == 1
                       else {o.run.scraper: o.data for o in results})
            with open(options["output"], "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2, ensure_ascii=False, default=str)
            self.stdout.write(f"Wrote {options['output']}")

        if failures:
            raise CommandError(f"{failures} of {len(results)} scrape(s) did not succeed")
