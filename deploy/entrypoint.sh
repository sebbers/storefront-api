#!/bin/sh
# Container entrypoint for the Tillset API image (app, worker and release_command).
#
# Fly Managed Postgres hands out URLs as postgres://... or postgresql://..., which SQLAlchemy
# maps to psycopg2 (not installed). The app uses psycopg 3, so rewrite the scheme to
# postgresql+psycopg:// and run the command. A URL that already names a driver is left alone.
# deploy/bootstrap.sh stores DATABASE_URL in this form already; this is the safety net for a
# URL set some other way (for example re-attaching the cluster from the dashboard).
#
# `fly ssh console -C ...` does not go through this entrypoint, which is one more reason the
# secret itself is stored with the right scheme.
set -eu

case "${DATABASE_URL:-}" in
  postgres://*)   DATABASE_URL="postgresql+psycopg://${DATABASE_URL#postgres://}" ;;
  postgresql://*) DATABASE_URL="postgresql+psycopg://${DATABASE_URL#postgresql://}" ;;
esac
export DATABASE_URL

exec "$@"
