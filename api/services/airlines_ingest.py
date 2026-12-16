"""Enrich existing Airline rows from Wikidata; dry run by default.

No records are created or deleted, and populated fields are never overwritten.
Existing source identifies the original row origin, not this enrichment.
"""
import argparse
import os
import re
import sys

from scrapers.airlines_list import SOURCE, normalize_codes, scrape

FIELDS = ('iata', 'name', 'country')


def plan_update(airline, reference, lengths):
    """Return (status, changes) without modifying the Django model."""
    changes = {}
    for field in FIELDS:
        if field in reference.get('ambiguous_fields', []):
            continue
        value = reference.get(field)
        if not isinstance(value, str):
            return 'invalid', {}
        value = value.strip()
        old = (getattr(airline, field) or '').strip()
        # Conservative: a different existing value may identify a different
        # operator, especially for reassigned designators. Review manually.
        if old and value and old.casefold() != value.casefold():
            return 'conflict', {}
        if not old and value:
            limit = lengths[field]
            if (limit and len(value) > limit) or (field == 'iata' and not re.fullmatch(r'[A-Z0-9]{2}', value)):
                return 'invalid', {}
            changes[field] = value
    return ('proposed' if changes else 'unchanged'), changes


def ingest_airlines(payload, *, apply=False):
    from django.db import transaction, DatabaseError
    from api.models import Airline

    if payload.get('source') != SOURCE or not isinstance(payload.get('airlines'), list):
        raise ValueError('Expected a normalized Wikidata airline payload')
    reference = {}
    ambiguous = set(payload.get('ambiguous_codes', []))
    requested = set(payload.get('requested_codes', []))
    if not requested:
        raise ValueError('Missing requested ICAO codes')
    for row in payload['airlines']:
        if not isinstance(row, dict):
            raise ValueError('Invalid airline payload row')
        code = row.get('icao')
        if not isinstance(code, str) or code not in requested or not re.fullmatch(r'[A-Z]{3}', code):
            raise ValueError('Invalid reference ICAO')
        if code in reference:
            ambiguous.add(code)
        reference[code] = row
    if not reference:
        raise ValueError('No usable airline references')

    lengths = {field: Airline._meta.get_field(field).max_length for field in FIELDS}
    stats = dict(total=0, proposed=0, updated=0, unchanged=0, unmatched=0,
                 ambiguous=0, not_requested=0, conflict=0, invalid=0, failed=0)

    def process(airline):
        code = (airline.icao or '').strip().upper()
        if code in ambiguous:
            return 'ambiguous'
        if code not in requested:
            return 'not_requested'
        if code not in reference:
            return 'unmatched'
        status, changes = plan_update(airline, reference[code], lengths)
        if status == 'proposed':
            if apply:
                # Only update the intended fields (plus auto_now timestamp).
                for field, value in changes.items():
                    setattr(airline, field, value)
                airline.save(update_fields=[*changes, 'updated_at'])
                return 'updated'
        return status

    # Evaluate rows again under a lock before modifying them. The live-flight
    # scraper can create or update airlines concurrently.
    for pk in Airline.objects.order_by('pk').values_list('pk', flat=True).iterator(chunk_size=500):
        stats['total'] += 1
        try:
            if apply:
                with transaction.atomic():
                    airline = Airline.objects.select_for_update().get(pk=pk)
                    status = process(airline)
            else:
                airline = Airline.objects.get(pk=pk)
                status = process(airline)
            stats[status] += 1
            if status in ('proposed', 'updated', 'conflict', 'ambiguous', 'invalid'):
                row = reference.get((airline.icao or '').strip().upper(), {})
                print(f'[{status.upper()}] {airline.icao}: {row.get("iata", "")} | {row.get("name", "")} | {row.get("country", "")} | {row.get("entity", "")} | ambiguous fields: {row.get("ambiguous_fields", [])}', flush=True)
        except (DatabaseError, Airline.DoesNotExist) as exc:
            stats['failed'] += 1
            print(f'[FAILED] Airline #{pk}: {exc}', file=sys.stderr, flush=True)
    return stats


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', help='Write missing values to PostgreSQL')
    parser.add_argument('--only', nargs='+', metavar='ICAO', help='Limit lookup and update to selected existing airline codes')
    args = parser.parse_args()
    try:
        os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
        import django
        django.setup()
        from api.models import Airline
        codes = normalize_codes(Airline.objects.values_list('icao', flat=True))
        if args.only:
            selected = set(normalize_codes(args.only))
            if not selected or not selected.issubset(codes):
                raise ValueError('--only requires existing valid ICAO codes')
            codes = sorted(selected)
        if not codes:
            print('[SUCCESS] No existing valid ICAO codes to enrich')
            return 0
        print('[INFO] Source: Wikidata', flush=True)
        print(f'[INFO] Requesting {len(codes)} existing airline codes...', flush=True)
        payload = scrape(codes)
        print(f"[INFO] Partial references: {payload['partial_records']}", flush=True)
        print(f"[INFO] Valid references: {payload['total']}", flush=True)
        print('[APPLY] Database updates enabled' if args.apply else '[DRY RUN] No database writes', flush=True)
        stats = ingest_airlines(payload, apply=args.apply)
        print('-' * 48)
        print('AIRLINE INGESTION SUMMARY')
        print('-' * 48)
        for key, value in stats.items():
            print(f'{key.replace("_", " ").title():22}: {value}')
        print('-' * 48)
        if stats['failed']:
            print('[FAILED] Some records failed; successful updates may have committed', file=sys.stderr)
            return 1
        print('[SUCCESS] Airline ingestion completed' if args.apply else '[SUCCESS] Preview completed; no database changes')
        return 0
    except Exception as exc:
        print(f'[FAILED] {exc}', file=sys.stderr, flush=True)
        return 1


if __name__ == '__main__':
    sys.exit(main())
