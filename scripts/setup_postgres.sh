#!/usr/bin/env bash
#
# Create the Postgres role and database this project expects.
#
# Needs to run as the postgres superuser, which is why it is a script you run
# yourself rather than something the app does:
#
#     bash scripts/setup_postgres.sh
#
# It reads DB_NAME / DB_USER / DB_PASSWORD / DB_TEST_NAME from .env (or the
# environment) and is idempotent — running it twice is harmless, and it only
# resets the password of a role it finds, never any other role's.

set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${ENV_FILE:-$PROJECT_DIR/.env}"

if [[ -f "$ENV_FILE" ]]; then
    # shellcheck disable=SC2046
    set -a
    # Strip comments and blank lines, then source.
    eval "$(grep -vE '^\s*(#|$)' "$ENV_FILE" | sed 's/^/export /')"
    set +a
fi

DB_NAME="${DB_NAME:-plan_tracker}"
DB_USER="${DB_USER:-plan_tracker}"
DB_PASSWORD="${DB_PASSWORD:-}"
DB_TEST_NAME="${DB_TEST_NAME:-test_${DB_NAME}}"

if [[ -z "$DB_PASSWORD" ]]; then
    echo "DB_PASSWORD is empty. Set it in $ENV_FILE first." >&2
    exit 1
fi

echo "Role:          $DB_USER"
echo "Database:      $DB_NAME"
echo "Test database: $DB_TEST_NAME (created and dropped by manage.py test)"
echo

# Everything runs as the postgres superuser over its local socket.
run_psql() {
    sudo -u postgres psql -v ON_ERROR_STOP=1 -X -q "$@"
}

# The role. CREATEDB is required so `manage.py test` can build the test database.
run_psql <<SQL
DO \$\$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '${DB_USER}') THEN
        ALTER ROLE ${DB_USER} WITH LOGIN CREATEDB PASSWORD '${DB_PASSWORD}';
        RAISE NOTICE 'role ${DB_USER} updated';
    ELSE
        CREATE ROLE ${DB_USER} WITH LOGIN CREATEDB PASSWORD '${DB_PASSWORD}';
        RAISE NOTICE 'role ${DB_USER} created';
    END IF;
END
\$\$;
SQL

# The database. CREATE DATABASE cannot run inside a transaction or a DO block,
# so it is guarded from the shell instead.
if run_psql -tAc "SELECT 1 FROM pg_database WHERE datname = '${DB_NAME}'" | grep -q 1; then
    echo "database ${DB_NAME} already exists"
else
    run_psql -c "CREATE DATABASE ${DB_NAME} OWNER ${DB_USER} ENCODING 'UTF8'"
    echo "database ${DB_NAME} created"
fi

# Django creates tables itself, but it needs rights on the public schema
# (Postgres 15+ no longer grants these to every role by default).
run_psql -d "${DB_NAME}" <<SQL
GRANT ALL ON DATABASE ${DB_NAME} TO ${DB_USER};
GRANT ALL ON SCHEMA public TO ${DB_USER};
ALTER SCHEMA public OWNER TO ${DB_USER};
SQL

echo
echo "Done. Next:"
echo "  ./venv/bin/python manage.py migrate"
echo "  ./venv/bin/python manage.py test api"
