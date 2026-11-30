#!/bin/sh
# Fly's release_command (fly.toml): `alembic upgrade head`, once per deploy, in a temporary
# machine from the new image, before any app or worker machine is replaced. It hands off to
# deploy/entrypoint.sh (working directory, PATH, DATABASE_URL scheme) itself rather than
# relying on Fly keeping the image ENTRYPOINT for release machines; the entrypoint is
# idempotent, so being wrapped twice is harmless. -c names the config, so it also works when
# run by hand from anywhere.
#
# Migrations run against the live database while the old app and worker keep serving. A DDL
# statement that has to wait for a lock (ALTER TABLE, a non-concurrent CREATE INDEX) queues
# behind any open transaction on that table, for example a job the worker holds, and every
# app query on the table then queues behind the DDL's lock request: the site stalls for as
# long as the migration waits. So the migration connection gets, through libpq's PGOPTIONS
# (psycopg 3 uses libpq; the app's own connections are unaffected):
#
#   lock_timeout       5s    give up on a lock that isn't free quickly: the deploy fails
#                            loudly, nothing is half-applied (each migration is its own
#                            transaction), and re-running the deploy usually succeeds
#   statement_timeout  120s  no single statement holds its locks longer than this
#
# Override for one deploy that needs longer (a large backfill) with
#   fly deploy --env MIGRATION_STATEMENT_TIMEOUT=10min ...   (or set it in [env] for a while)
# and keep it under fly.toml's release_command_timeout. Build indexes on large tables with
# CREATE INDEX CONCURRENTLY in a migration of their own (outside a transaction); see
# docs/deploy.md, "Migrations on a live database".
#
# Tested by deploy/tests/test_deploy_scripts.py.
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
LOCK_TIMEOUT="${MIGRATION_LOCK_TIMEOUT:-5s}"
STATEMENT_TIMEOUT="${MIGRATION_STATEMENT_TIMEOUT:-120s}"

PGOPTIONS="-c lock_timeout=$LOCK_TIMEOUT -c statement_timeout=$STATEMENT_TIMEOUT${PGOPTIONS:+ $PGOPTIONS}"
export PGOPTIONS

echo "release: alembic upgrade head (lock_timeout=$LOCK_TIMEOUT, statement_timeout=$STATEMENT_TIMEOUT)"
exec "$ROOT/deploy/entrypoint.sh" alembic -c "$ROOT/alembic.ini" upgrade head
