"""Every setting the app reads. Values come from the environment or .env.

All settings for every feature are declared here up front, so parallel work never edits this
file. Secrets default to empty; features that need one fail loudly at use, not at import.
"""

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: Literal["dev", "test", "prod"] = "dev"
    database_url: str = "postgresql+psycopg://localhost:5433/storefront_dev"
    # Per process. Fly Managed Postgres (developer plan) allows 20 connections in total, shared
    # by the API and the worker, so production sets these low (e.g. 4 + 2 per process).
    db_pool_size: int = 5
    db_max_overflow: int = 10
    log_level: str = "INFO"
    log_json: bool = False  # JSON logs in prod; readable console logs everywhere else.

    # Public URLs (emails, OAuth redirects, Stripe return URLs).
    app_url: str = "http://localhost:3000"
    api_url: str = "http://localhost:8000"

    # Payments. "fake" works with no keys (dev and tests); "stripe" needs both secrets.
    payment_provider: Literal["fake", "stripe"] = "fake"
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_publishable_key: str = ""
    fake_webhook_secret: str = "whsec_fake_dev_secret"

    # Email: "console" logs messages, "smtp" (Mailpit locally), or "resend".
    email_backend: Literal["console", "smtp", "resend"] = "console"
    email_from: str = "Storefront <receipts@example.com>"
    smtp_host: str = "localhost"
    smtp_port: int = 1025
    resend_api_key: str = ""

    # OAuth ("Sign in with GitHub").
    github_client_id: str = ""
    github_client_secret: str = ""

    # Tax lookup service (address -> jurisdiction). Empty = table/postal fallback only.
    tax_service_url: str = ""

    # Observability. Empty = tracing off.
    otel_exporter_otlp_endpoint: str = ""
    metrics_enabled: bool = True

    # Security knobs.
    # Only behind a proxy you control (Fly, Railway, Caddy) may client IPs come from headers.
    trust_proxy: bool = False
    session_cookie_secure: bool = False  # True in prod (HTTPS only)
    login_max_failures: int = 5
    login_lockout_minutes: int = 15
    admin_mcp_token: str = ""  # bearer token for the admin MCP server


@lru_cache
def get_settings() -> Settings:
    return Settings()
