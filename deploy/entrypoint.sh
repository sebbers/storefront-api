#!/bin/sh
# Container entrypoint for the Tillset API image (app, worker and release_command), and the
# wrapper for one-off commands over `fly ssh console -C`.
#
# 1. Work from the project root. The project is not an installed package (pyproject sets
#    package = false), so `python -m scripts.seed`, `python -m deploy.serve` and `alembic`
#    (which reads ./alembic.ini) only resolve from /app. Fly starts the process groups in the
#    image's WORKDIR, but `fly ssh console` sessions do not start there and may not carry the
#    image's ENV either, so this sets both itself: cd to the root, put the venv first on PATH
#    and the root on PYTHONPATH. That makes
#        fly ssh console -C "/app/deploy/entrypoint.sh python -m scripts.seed --force"
#    work from any directory.
# 2. Fly Managed Postgres hands out URLs as postgres://... or postgresql://..., which
#    SQLAlchemy maps to psycopg2 (not installed). The app uses psycopg 3, so rewrite the scheme
#    to postgresql+psycopg://. A URL that already names a driver is left alone.
#    deploy/bootstrap.sh stores DATABASE_URL in that form already; this is the safety net for a
#    URL set some other way (for example re-attaching the cluster from the dashboard).
#
# Then exec the command, so it is PID 1's child exactly as without the wrapper (signals reach it).
# Tested by deploy/tests/test_deploy_scripts.py.
set -eu

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
if [ -d "$ROOT/.venv/bin" ]; then
  PATH="$ROOT/.venv/bin:$PATH"
fi
PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
export PATH PYTHONPATH

case "${DATABASE_URL:-}" in
  postgres://*)   DATABASE_URL="postgresql+psycopg://${DATABASE_URL#postgres://}" ;;
  postgresql://*) DATABASE_URL="postgresql+psycopg://${DATABASE_URL#postgresql://}" ;;
esac
export DATABASE_URL

exec "$@"
