# plan_tracker

Flight tracking API: Django + DRF over PlaneFinder / RadarBox scrapers.

```
api/          models, serializers, APIViews, tests
config/       settings and root URLconf
scrapers/     the 11 standalone scrapers (see scrapers/README.md)
scripts/      setup_postgres.sh
```

## Setup

### 1. Dependencies

```bash
python3 -m venv venv
./venv/bin/pip install -r requirements.txt
```

### 2. Configuration

Settings read the environment, falling back to a `.env` file in the project
root. Real environment variables always win, so `.env` is for local development
only and is gitignored.

```bash
cp .env.example .env   # then edit DB_PASSWORD
```

| Variable | Default | Notes |
|---|---|---|
| `DB_NAME` | `plan_tracker` | |
| `DB_USER` | `plan_tracker` | |
| `DB_PASSWORD` | — | required |
| `DB_HOST` | `localhost` | empty value uses the local unix socket |
| `DB_PORT` | `5432` | |
| `DB_CONN_MAX_AGE` | `60` | connection reuse, seconds; `0` disables |
| `DB_TEST_NAME` | `test_plan_tracker` | created and dropped by `manage.py test` |
| `DB_SSLMODE` | unset | set to `require` etc. for managed Postgres |
| `DJANGO_SECRET_KEY` | insecure dev key | set this outside local dev |
| `DJANGO_DEBUG` | `true` | |
| `DJANGO_ALLOWED_HOSTS` | empty | comma-separated; needed once `DEBUG=false` |

### 3. Postgres

The database is Postgres (the high-volume `FlightPosition` table makes sqlite a
poor fit). Creating the role needs superuser rights, so it is one script you run
yourself:

```bash
bash scripts/setup_postgres.sh
```

It creates the role (with `CREATEDB`, so the test database can be built), the
database, and the `public` schema grants that Postgres 15+ no longer gives
away by default. It is idempotent.

### 4. Migrate and run

```bash
./venv/bin/python manage.py migrate
```

```bash
./venv/bin/python manage.py test api
```

```bash
./venv/bin/python manage.py runserver
```

## API

Reads are open; writes need a token.

```bash
curl -X POST http://localhost:8000/api/auth/token/ -d "username=USER&password=PASS"
```

Then send `Authorization: Token <key>`. Endpoint list is in the module docstring
of `api/views.py`; `/api/status/` reports row counts and scraper health.

## Scrapers

Each one runs standalone and is importable from Django code — see
[scrapers/README.md](scrapers/README.md).

```bash
python scrapers/planefinder_airports_list.py -o airports.json
```

### Recorded runs

Run a scraper through `manage.py scrape` and two things happen: the payload is
written into the models (`api/ingest.py`), and the attempt is recorded as a
`ScrapeRun` row — including the failures, which is the point: an empty result
and a Cloudflare block look identical otherwise. Pass `--no-store` to record the
run without storing the data.

Ingest is idempotent: reference data upserts on its natural key, positions rely
on the unique constraint over (adshex, recorded_at, source), and path points on
their offset, so re-running a scrape updates rather than duplicates.

```bash
./venv/bin/python manage.py scrape --list
```

```bash
./venv/bin/python manage.py scrape arrivals JFK
```

Several in one call, sharing one Chrome session so Cloudflare is cleared once:

```bash
./venv/bin/python manage.py scrape arrivals JFK departures JFK --share-browser
```

Extra keyword arguments go through `--kwarg`:

```bash
./venv/bin/python manage.py scrape airline_schedule UAE --kwarg airport_code=DXB
```

The command exits non-zero if any scrape fails, so cron and CI notice. A run
that was turned away (HTTP 401/403/429, Cloudflare wording) is recorded as
`blocked` rather than `failed`, because the fix is a fresh bypass and not a
retry. Results are visible at `/api/scrape-runs/latest/` and summarised in
`/api/status/`.

From Python — `api.scraping.run_scraper` returns the row alongside the data,
and records failures instead of raising:

```python
from api.scraping import run_scraper

outcome = run_scraper("arrivals", "JFK")
if outcome.ok:
    print(outcome.run.record_count, "arrivals")
```

Running a scraper as a plain script writes nothing, by design — that path has
no settings and no database.
