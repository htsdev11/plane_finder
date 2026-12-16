"""Wikidata airline directory lookup; Python 3.10+, standard library only.

Queries only requested ICAO codes. No browser or database is used.
Structured data source: https://www.wikidata.org/wiki/Wikidata:Licensing
"""
import argparse
from collections import defaultdict
import json
import os
from pathlib import Path
import re
import sys
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

SOURCE = "wikidata"
DEFAULT_ENDPOINT = "https://query.wikidata.org/sparql"
MAX_BYTES = 5 * 1024 * 1024
BATCH_SIZE = 150
REQUEST_TIMEOUT = 35
RUN_BUDGET = 100
MAX_RETRY_WAIT = 60
MAX_ATTEMPTS = 2

QUERY = """
PREFIX p: <http://www.wikidata.org/prop/>
PREFIX ps: <http://www.wikidata.org/prop/statement/>
PREFIX pq: <http://www.wikidata.org/prop/qualifier/>
PREFIX wdt: <http://www.wikidata.org/prop/direct/>
PREFIX wikibase: <http://wikiba.se/ontology#>
PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>
SELECT DISTINCT ?icao ?airline ?name ?iata ?country
WHERE {
    VALUES ?icao { %s }
    ?airline p:P230 ?codeStatement .
    ?codeStatement ps:P230 ?icao ; wikibase:rank ?codeRank .
    FILTER(?codeRank != wikibase:DeprecatedRank)
    FILTER NOT EXISTS {
        ?codeStatement pq:P582 ?end . FILTER(?end <= NOW())
    }
    FILTER NOT EXISTS {
        ?codeStatement pq:P580 ?start . FILTER(?start > NOW())
    }
    FILTER NOT EXISTS {
        ?airline wdt:P576 ?closed . FILTER(?closed <= NOW())
    }
    ?airline rdfs:label ?name .
    FILTER(LANG(?name) = "en")
    OPTIONAL {
        ?airline p:P229 ?iataStatement .
        ?iataStatement ps:P229 ?iata ; wikibase:rank ?iataRank .
        FILTER(?iataRank != wikibase:DeprecatedRank)
        FILTER NOT EXISTS {
            ?iataStatement pq:P582 ?iataEnd . FILTER(?iataEnd <= NOW())
        }
        FILTER NOT EXISTS {
            ?iataStatement pq:P580 ?iataStart . FILTER(?iataStart > NOW())
        }
    }
    OPTIONAL {
        ?airline wdt:P17 ?countryItem .
        ?countryItem rdfs:label ?country .
        FILTER(LANG(?country) = "en")
    }
}
"""


def normalize_codes(values):
    return sorted({
        value.strip().upper() for value in values
        if isinstance(value, str) and re.fullmatch(r"[A-Z]{3}", value.strip().upper())
    })


def binding_value(row, field):
    item = row.get(field, {})
    value = item.get("value", "") if isinstance(item, dict) else ""
    return value.strip() if isinstance(value, str) else ""


def parse_bindings(rows, codes):
    """Group by actual entity, not by a combination of optional fields."""
    requested = set(normalize_codes(codes))
    groups = defaultdict(dict)
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid Wikidata row")
        code, entity = binding_value(row, "icao"), binding_value(row, "airline")
        if code not in requested or not re.fullmatch(r"https?://www\.wikidata\.org/entity/Q[1-9][0-9]*", entity):
            continue
        fields = groups[code].setdefault(entity, {"name": set(), "iata": set(), "country": set()})
        for field in fields:
            value = binding_value(row, field)
            if field == "iata" and not re.fullmatch(r"[A-Z0-9]{2}", value):
                continue
            if value:
                fields[field].add(value)

    records, ambiguous_codes, unmatched = [], [], []
    for code in sorted(requested):
        entities = groups.get(code, {})
        if not entities:
            unmatched.append(code)
            continue
        if len(entities) != 1:
            ambiguous_codes.append(code)
            continue
        entity, fields = next(iter(entities.items()))
        if len(fields["name"]) != 1:
            ambiguous_codes.append(code)
            continue
        ambiguous_fields = sorted(field for field, values in fields.items() if len(values) > 1)
        record = {
            "icao": code, "entity": entity,
            "ambiguous_fields": ambiguous_fields,
        }
        for field, values in fields.items():
            record[field] = next(iter(values)) if len(values) == 1 else ""
        records.append(record)
    return {
        "source": SOURCE, "requested_codes": sorted(requested),
        "total_requested": len(requested), "total": len(records),
        "ambiguous_codes": ambiguous_codes, "unmatched_codes": unmatched,
        "partial_records": sum(not row["iata"] or not row["country"] for row in records),
        "airlines": records,
    }


def retry_after_seconds(value):
    """Respect both forms of Retry-After; absent/invalid defaults to 60s."""
    if value:
        try:
            return max(0, int(value.strip()))
        except (TypeError, ValueError):
            try:
                when = parsedate_to_datetime(value)
                if when.tzinfo is None:
                    when = when.replace(tzinfo=timezone.utc)
                # Round up to avoid retrying before the requested time.
                seconds = (when - datetime.now(timezone.utc)).total_seconds()
                return max(0, int(seconds + 0.999999))
            except (TypeError, ValueError, OverflowError):
                pass
    return 60


def read_response(request, deadline):
    for attempt in range(1, MAX_ATTEMPTS + 1):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise RuntimeError("Wikidata request budget exhausted")
        try:
            with urlopen(request, timeout=min(REQUEST_TIMEOUT, remaining)) as response:
                return response.read(MAX_BYTES + 1)
        except HTTPError as exc:
            if exc.code != 429:
                raise
            delay = retry_after_seconds(exc.headers.get("Retry-After") if exc.headers else None)
            exc.close()
            # Do not retry early or continue sending other batches on a denial.
            if (attempt >= MAX_ATTEMPTS or delay > MAX_RETRY_WAIT
                    or time.monotonic() + delay + 5 > deadline):
                raise RuntimeError(
                    f"Wikidata rate limited this run (HTTP 429). "
                    f"Wait at least {delay} seconds before trying again. "
                    "No database ingestion was performed."
                ) from exc
            delay = max(1, delay)
            print(f"[WARNING] Wikidata HTTP 429; waiting {delay}s before one retry",
                  file=sys.stderr, flush=True)
            time.sleep(delay)
    raise RuntimeError("Wikidata request attempts exhausted")


def fetch_bindings(codes, deadline=None):
    endpoint = os.environ.get("WIKIDATA_SPARQL_URL", DEFAULT_ENDPOINT)
    values = " ".join(json.dumps(code) for code in codes)
    request = Request(
        endpoint,
        data=urlencode({"query": QUERY % values, "format": "json"}).encode(),
        headers={
            "User-Agent": "PlaneTrackerReferenceImporter/2.0 (https://github.com/htsdev11/plane_finder)",
            "Accept": "application/sparql-results+json",
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    if deadline is None:
        deadline = time.monotonic() + RUN_BUDGET
    raw = read_response(request, deadline)
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError("Empty or oversized Wikidata response")
    payload = json.loads(raw)
    rows = payload.get("results", {}).get("bindings")
    if not isinstance(rows, list):
        raise ValueError("Unexpected Wikidata response structure")
    return rows


def scrape(codes):
    codes = normalize_codes(codes)
    if not codes:
        raise ValueError("At least one valid ICAO code is required")
    rows = []
    deadline = time.monotonic() + RUN_BUDGET
    for start in range(0, len(codes), BATCH_SIZE):
        rows.extend(fetch_bindings(codes[start:start + BATCH_SIZE], deadline))
    return parse_bindings(rows, codes)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("codes", nargs="+", help="ICAO codes, e.g. QTR PIA UAE")
    parser.add_argument("-o", "--output", help="Optional JSON output file")
    args = parser.parse_args()
    try:
        payload = scrape(args.codes)
        result = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        if args.output:
            Path(args.output).write_text(result, encoding="utf-8")
            print(f"[SUCCESS] {payload['total']} references saved to {args.output}")
        else:
            print(result, end="")
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"[FAILED] {exc}\n")


if __name__ == "__main__":
    main()
