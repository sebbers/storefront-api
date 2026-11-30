from functools import cache
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import FastAPI, Response
from sqlalchemy import text

from app import observability
from app.config import get_settings
from app.db import get_engine
from app.deps import DB
from app.errors import install_error_handlers
from app.log import configure_logging
from app.middleware import csrf_middleware, request_id_middleware
from app.schemas.health import ReadyOut

ROOT = Path(__file__).resolve().parent.parent


@cache
def migrations_head() -> str | None:
    """The newest migration revision of this code. Parsed from migrations/ once per process:
    the scripts can't change under a running release, and /readyz asks on every probe."""
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    return ScriptDirectory.from_config(cfg).get_current_head()


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level, json=settings.log_json)
    # Before anything logs: tracing (when configured) adds trace_id/span_id to log lines.
    tracing = observability.setup_tracing(settings, service_name="storefront-api", engine=get_engine())

    app = FastAPI(
        title="Storefront API",
        version="0.1.0",
        openapi_url="/api/v1/openapi.json",
        telemetry=observability.fastapi_telemetry(tracing),
    )
    app.middleware("http")(csrf_middleware)
    app.middleware("http")(request_id_middleware)
    if settings.metrics_enabled:
        from app import prometheus

        # Added last, so it is the outermost middleware and times everything inside it. In prod
        # /metrics is on a private listener, not this app (see app/prometheus.py).
        prometheus.install(app, env=settings.env)
    install_error_handlers(app)

    @app.get("/healthz", tags=["ops"])
    def healthz() -> dict[str, str]:
        """The process is up. Says nothing about the database: that's /readyz."""
        return {"status": "ok"}

    @app.get("/readyz", tags=["ops"], response_model=ReadyOut)
    def readyz(response: Response, session: DB) -> ReadyOut:
        """The database is reachable and migrations are at this code's head (equality: a
        database ahead of the code is not ready either). 503 otherwise, so a load balancer
        stops sending traffic to an instance that can't serve it. One indexed read of
        alembic_version per probe; the head itself is read from disk once per process. The
        body says which revision the database is at and which one the code expects."""
        expected = migrations_head()
        try:
            current = session.execute(text("SELECT version_num FROM alembic_version")).scalar()
        except Exception:
            response.status_code = 503
            return ReadyOut(status="database_unavailable", current=None, expected=expected)
        current = str(current) if current is not None else None
        if current != expected:
            response.status_code = 503
            return ReadyOut(status="migrations_pending", current=current, expected=expected)
        return ReadyOut(status="ready", current=current, expected=expected)

    from app.api import register_routers
    from app.plugins import load_handlers

    register_routers(app)
    from app.graphql.router import router as graphql_router

    app.include_router(graphql_router)
    load_handlers()
    return app


app = create_app()
