from fastapi import FastAPI

from app.config import get_settings
from app.log import configure_logging
from app.middleware import request_id_middleware


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level, json=settings.log_json)

    app = FastAPI(title="Storefront API", version="0.1.0", openapi_url="/api/v1/openapi.json")
    app.middleware("http")(request_id_middleware)

    @app.get("/healthz", tags=["ops"])
    def healthz() -> dict[str, str]:
        """The process is up. Says nothing about the database: that's /readyz."""
        return {"status": "ok"}

    return app


app = create_app()
