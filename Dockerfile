# syntax=docker/dockerfile:1.7
#
# Tillset API image. One image, two Fly process groups (see fly.toml):
#   app     uvicorn app.main:app on :8080 (the CMD below)
#   worker  python -m app.jobs.worker
# and the release_command (deploy/release.sh: alembic upgrade head) runs in it before each deploy.
#
# Fly builds it remotely (`fly deploy --remote-only`); nothing here needs a local Docker.

ARG PYTHON_IMAGE=python:3.13-slim-trixie

# ---------------------------------------------------------------- build: resolve the venv
FROM ghcr.io/astral-sh/uv:0.13.10 AS uv

FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /uvx /usr/local/bin/

# Bytecode compiled at build time (faster cold start, nothing written at runtime); copy, not
# hardlink, out of the cache mount; use the image's Python, never a downloaded one; put the
# venv where the runtime stage expects it.
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app
# Dependencies only, from the lockfile: this layer is reused until uv.lock changes.
# (pyproject sets package = false, so there is no project to install afterwards.)
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=.python-version,target=.python-version \
    uv sync --locked --no-dev --no-install-project

# ---------------------------------------------------------------- runtime
FROM ${PYTHON_IMAGE} AS runtime

# A fixed, unprivileged user. Code and venv stay owned by root, so the process can't modify
# what it runs.
RUN groupadd --system --gid 10001 tillset \
 && useradd --system --uid 10001 --gid tillset --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin tillset

# PYTHONPATH: the project isn't an installed package (package = false), so `python -m scripts.seed`
# and friends need /app on the path from any working directory. deploy/entrypoint.sh sets the
# same (and cds to /app) for `fly ssh console` sessions, which may not get this ENV.
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PORT=8080

WORKDIR /app
COPY --from=build /app/.venv /app/.venv
# Only what runs in production: no tests, load tests, docs or notes (see .dockerignore too).
COPY alembic.ini ./
COPY migrations ./migrations
COPY app ./app
COPY scripts ./scripts
COPY deploy/entrypoint.sh deploy/release.sh deploy/serve.py ./deploy/

USER tillset:tillset

# 8080: the public HTTP service (app group). 9091: Prometheus, private network only
# (app/prometheus.py starts it in both groups when ENV=prod).
EXPOSE 8080 9091

# The entrypoint only normalises DATABASE_URL's scheme for SQLAlchemy + psycopg 3, then execs
# the command. Fly keeps it for the process groups and the release_command.
ENTRYPOINT ["/app/deploy/entrypoint.sh"]

# uvicorn serving app.main:app on [::]:8080 for IPv4 *and* IPv6, one process per machine:
# Fly's proxy reaches the machine over IPv4, the web app over the IPv6 private network, and
# `uvicorn --host ::` alone would be IPv6 only. deploy/serve.py explains (and why one process).
CMD ["python", "-m", "deploy.serve"]
