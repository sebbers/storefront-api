"""HTTP tests for Sign in with GitHub. GitHub itself is replaced by FakeGitHub (no network)."""

from collections.abc import Iterator
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.oauth import STATE_COOKIE, get_github_client
from app.auth.sessions import SESSION_COOKIE
from app.auth.tokens import hash_token
from app.config import get_settings
from app.services.oauth import pkce_challenge
from tests.factories import make_user
from tests.factories.auth import FakeGitHub, app, freeze

OAUTH = "/api/v1/auth/oauth/github"


@pytest.fixture
def github(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeGitHub]:
    monkeypatch.setattr(get_settings(), "github_client_id", "test-client-id")
    monkeypatch.setattr(get_settings(), "github_client_secret", "test-client-secret")
    fake = FakeGitHub()
    app(client).dependency_overrides[get_github_client] = lambda: fake
    yield fake


def start(client: TestClient, redirect_to: str | None = "/account") -> tuple[str, dict[str, list[str]]]:
    params = {} if redirect_to is None else {"redirect_to": redirect_to}
    res = client.get(f"{OAUTH}/start", params=params, follow_redirects=False)
    assert res.status_code == 302, res.text
    location = res.headers["location"]
    return location, parse_qs(urlsplit(location).query)


def callback(client: TestClient, state: str, code: str = "the-code") -> object:
    return client.get(f"{OAUTH}/callback", params={"code": code, "state": state}, follow_redirects=False)


def test_start_redirects_to_github_with_state_and_pkce(client: TestClient, db: Session, github: FakeGitHub) -> None:
    location, query = start(client)
    assert location.startswith("https://github.com/login/oauth/authorize?")
    assert query["client_id"] == ["test-client-id"]
    assert query["redirect_uri"] == ["http://localhost:8000/api/v1/auth/oauth/github/callback"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["scope"] == ["read:user user:email"]
    state = query["state"][0]
    assert client.cookies.get(STATE_COOKIE) == state

    row = db.execute(
        text(
            "SELECT code_verifier, redirect_to, expires_at - created_at AS ttl FROM oauth_states WHERE state_hash = :h"
        ),
        {"h": hash_token(state)},
    ).one()
    assert pkce_challenge(row.code_verifier) == query["code_challenge"][0]
    assert row.redirect_to == "/account"
    assert row.ttl.total_seconds() == 600
    raw = db.execute(text("SELECT count(*) FROM oauth_states WHERE state_hash = :s"), {"s": state.encode()})
    assert raw.scalar_one() == 0  # the raw state is never stored


def test_callback_creates_user_and_signs_in(client: TestClient, db: Session, github: FakeGitHub) -> None:
    _, query = start(client, "/p/cool-app?x=1")
    res = callback(client, query["state"][0])
    assert res.status_code == 302  # type: ignore[attr-defined]
    assert res.headers["location"] == "http://localhost:3000/p/cool-app?x=1"  # type: ignore[attr-defined]
    me = client.get("/api/v1/auth/me").json()
    assert me["email"] == "octo@example.com"
    assert me["has_password"] is False and me["email_verified"] is True
    # PKCE: the verifier sent to GitHub is the one stored at start
    [exchange] = github.exchanges
    assert pkce_challenge(exchange["code_verifier"]) == query["code_challenge"][0]
    assert exchange["code"] == "the-code"
    assert client.cookies.get(STATE_COOKIE) is None


def test_oauth_account_linking_by_verified_email(client: TestClient, db: Session, github: FakeGitHub) -> None:
    uid = make_user(db, email="octo@example.com", name="Existing")
    _, query = start(client)
    callback(client, query["state"][0])
    me = client.get("/api/v1/auth/me").json()
    assert (me["id"], me["name"], me["has_password"]) == (uid, "Existing", True)
    linked = db.execute(
        text("SELECT user_id FROM oauth_identities WHERE provider = 'github' AND provider_user_id = '9001'")
    ).scalar_one()
    assert linked == uid

    # Next time the identity is found directly, even if the GitHub email changed.
    github.email = "octo.renamed@example.com"
    client.cookies.clear()
    _, query = start(client)
    callback(client, query["state"][0])
    assert client.get("/api/v1/auth/me").json()["id"] == uid


def test_unverified_github_email_does_not_link(client: TestClient, db: Session, github: FakeGitHub) -> None:
    make_user(db, email="octo@example.com")
    github.email = None  # GitHub has no verified primary email
    _, query = start(client)
    res = callback(client, query["state"][0])
    assert res.headers["location"] == "http://localhost:3000/login?error=oauth_email_unverified"  # type: ignore[attr-defined]
    assert client.get("/api/v1/auth/me").status_code == 401


def test_oauth_state_mismatch_rejected(client: TestClient, db: Session, github: FakeGitHub) -> None:
    start(client)
    res = callback(client, "forged-state")
    assert res.status_code == 302  # type: ignore[attr-defined]
    assert res.headers["location"] == "http://localhost:3000/login?error=oauth_state_invalid"  # type: ignore[attr-defined]
    assert SESSION_COOKIE not in (res.headers.get("set-cookie") or "")  # type: ignore[attr-defined]
    assert github.exchanges == []


def test_oauth_state_from_another_browser_rejected(client: TestClient, db: Session, github: FakeGitHub) -> None:
    """Login CSRF: an attacker starts a flow and sends the victim their callback URL. The state
    is valid in the database but the victim's browser doesn't hold the matching cookie."""
    _, query = start(client)
    attacker_state = query["state"][0]
    client.cookies.clear()  # the victim's browser
    res = callback(client, attacker_state)
    assert res.headers["location"].endswith("error=oauth_state_invalid")  # type: ignore[attr-defined]
    assert github.exchanges == []
    assert client.get("/api/v1/auth/me").status_code == 401


def test_oauth_state_cannot_be_replayed(client: TestClient, db: Session, github: FakeGitHub) -> None:
    _, query = start(client)
    state = query["state"][0]
    assert callback(client, state).headers["location"] == "http://localhost:3000/account"  # type: ignore[attr-defined]
    client.cookies.set(STATE_COOKIE, state, path="/api/v1/auth/oauth/github")
    res = callback(client, state)
    assert res.headers["location"].endswith("error=oauth_state_invalid")  # type: ignore[attr-defined]


def test_oauth_state_expires_after_10_minutes(client: TestClient, db: Session, github: FakeGitHub) -> None:
    clock = freeze(client)
    _, query = start(client)
    clock.advance(minutes=10, seconds=1)
    res = callback(client, query["state"][0])
    assert res.headers["location"].endswith("error=oauth_state_invalid")  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "target",
    ["https://evil.example.com/", "//evil.example.com", "/\\evil.example.com", "javascript:alert(1)"],
)
def test_open_redirect_blocked(client: TestClient, db: Session, github: FakeGitHub, target: str) -> None:
    res = client.get(f"{OAUTH}/start", params={"redirect_to": target}, follow_redirects=False)
    assert res.status_code == 400
    assert res.json()["error"] == {
        "code": "invalid_redirect",
        "message": "redirect_to must be a relative path",
        "field": "redirect_to",
    }
    assert db.execute(text("SELECT count(*) FROM oauth_states")).scalar_one() == 0


def test_open_redirect_blocked_even_if_stored(client: TestClient, db: Session, github: FakeGitHub) -> None:
    """Defence in depth: a bad redirect_to that somehow got into oauth_states isn't followed."""
    _, query = start(client)
    db.execute(text("UPDATE oauth_states SET redirect_to = '//evil.example.com'"))
    res = callback(client, query["state"][0])
    assert res.headers["location"] == "http://localhost:3000/"  # type: ignore[attr-defined]


def test_start_without_redirect_defaults_to_root(client: TestClient, db: Session, github: FakeGitHub) -> None:
    _, query = start(client, None)
    assert callback(client, query["state"][0]).headers["location"] == "http://localhost:3000/"  # type: ignore[attr-defined]


def test_user_cancelling_on_github(client: TestClient, db: Session, github: FakeGitHub) -> None:
    _, query = start(client)
    res = client.get(
        f"{OAUTH}/callback", params={"error": "access_denied", "state": query["state"][0]}, follow_redirects=False
    )
    assert res.headers["location"] == "http://localhost:3000/login?error=oauth_denied"


def test_github_rejecting_the_code(client: TestClient, db: Session, github: FakeGitHub) -> None:
    github.fail_exchange = True
    _, query = start(client)
    res = callback(client, query["state"][0])
    assert res.headers["location"].endswith("error=oauth_failed")  # type: ignore[attr-defined]
    assert db.execute(text("SELECT count(*) FROM users")).scalar_one() == 0


def test_callback_merges_guest_cart_via_event(client: TestClient, db: Session, github: FakeGitHub) -> None:
    from app import events

    seen: list[dict[str, object]] = []

    def spy(session: Session, **data: object) -> None:
        seen.append(data)

    events.on("user.logged_in")(spy)
    try:
        client.cookies.set("sf_cart", "guest-cart")
        _, query = start(client)
        callback(client, query["state"][0])
    finally:
        events._subscribers["user.logged_in"].remove(spy)
    assert len(seen) == 1 and seen[0]["cart_token"] == "guest-cart"


def test_start_when_not_configured(client: TestClient) -> None:
    res = client.get(f"{OAUTH}/start", follow_redirects=False)
    assert res.status_code == 503
    assert res.json()["error"]["code"] == "oauth_not_configured"
