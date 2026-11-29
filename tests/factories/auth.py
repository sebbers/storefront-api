"""Auth test helpers: read queued emails, pull tokens out of links, a fake GitHub, a frozen
clock wired into the app, and mounting the account router."""

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import ratelimit
from app.api.account import profile
from app.clock import FrozenClock, get_clock
from app.services.oauth import GitHubUser, OAuthError

HEADERS = {"X-Requested-With": "storefront"}


@pytest.fixture
def no_rate_limits() -> Iterator[None]:
    """Rate limits live in process memory; reset them so tests don't trip each other."""
    ratelimit.reset()
    yield
    ratelimit.reset()


def emails_to(db: Session, address: str, template: str | None = None) -> list[dict[str, Any]]:
    rows = (
        db.execute(
            text(
                "SELECT payload FROM jobs WHERE kind = 'send_email' AND lower(payload->>'to') = lower(:to)"
                " AND (CAST(:tpl AS text) IS NULL OR payload->>'template' = :tpl) ORDER BY id"
            ),
            {"to": address, "tpl": template},
        )
        .scalars()
        .all()
    )
    return list(rows)


def last_token(db: Session, address: str, template: str) -> str:
    """The token at the end of the link in the newest email of this template to `address`."""
    messages = emails_to(db, address, template)
    assert messages, f"no {template} email to {address}"
    return urlsplit(messages[-1]["context"]["url"]).path.rsplit("/", 1)[-1]


def freeze(client: TestClient, at: datetime | None = None) -> FrozenClock:
    clock = FrozenClock(at or datetime.now(UTC))
    app(client).dependency_overrides[get_clock] = lambda: clock
    return clock


def app(client: TestClient) -> FastAPI:
    application = client.app
    assert isinstance(application, FastAPI)
    return application


def mount_account_routes(client: TestClient) -> None:
    """app/api/account/ has no __init__.py on main yet, so route discovery skips it. Mount the
    router by hand until it does (and not twice once it does)."""
    application = app(client)
    paths = {getattr(r, "path", None) for r in application.routes}
    if "/api/v1/account/profile" not in paths:
        application.include_router(profile.router, prefix="/api/v1")


def register(
    client: TestClient, email: str = "new@example.com", password: str = "a long enough password", name: str = "New"
) -> Any:
    res = client.post("/api/v1/auth/register", json={"email": email, "password": password, "name": name})
    assert res.status_code == 201, res.text
    return res.json()


def session_count(db: Session, user_id: int, *, active: bool = True) -> int:
    return int(
        db.execute(
            text(
                "SELECT count(*) FROM sessions WHERE user_id = :uid"
                " AND (NOT :active OR (revoked_at IS NULL AND expires_at > now()))"
            ),
            {"uid": user_id, "active": active},
        ).scalar_one()
    )


class FakeGitHub:
    """Stands in for HttpGitHubClient. Records what it was asked so tests can check PKCE."""

    def __init__(
        self,
        *,
        user_id: str = "9001",
        login: str = "octo",
        name: str | None = "Octo Cat",
        email: str | None = "octo@example.com",
        fail_exchange: bool = False,
    ):
        self.user = GitHubUser(id=user_id, login=login, name=name)
        self.email = email
        self.fail_exchange = fail_exchange
        self.exchanges: list[dict[str, str]] = []

    def exchange_code(self, *, code: str, code_verifier: str, redirect_uri: str) -> str:
        self.exchanges.append({"code": code, "code_verifier": code_verifier, "redirect_uri": redirect_uri})
        if self.fail_exchange:
            raise OAuthError("oauth_failed", "GitHub didn't accept the sign-in, try again")
        return f"gho_token_for_{code}"

    def get_user(self, access_token: str) -> GitHubUser:
        assert access_token.startswith("gho_token_for_")
        return self.user

    def get_verified_primary_email(self, access_token: str) -> str | None:
        return self.email
