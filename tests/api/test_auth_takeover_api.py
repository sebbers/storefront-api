"""HTTP walk-throughs of the account-takeover paths the auth review found, end to end."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app import ratelimit
from app.auth.sessions import SESSION_COOKIE
from tests.factories import PASSWORD, login, make_user
from tests.factories.auth import (
    freeze,
    last_token,
    mount_account_routes,
    no_rate_limits,  # noqa: F401  (fixture)
    session_count,
)

pytestmark = pytest.mark.usefixtures("no_rate_limits")

AUTH = "/api/v1/auth"
ACCOUNT = "/api/v1/account"


@pytest.fixture
def account(client: TestClient) -> TestClient:
    mount_account_routes(client)
    return client


def test_squatted_change_email_link_is_dead_after_owner_resets(account: TestClient, db: Session) -> None:
    # Attacker pre-registers the victim's address and points an email change at their inbox.
    squat = {"email": "victim@example.com", "password": "squatter pass", "name": ""}
    res = account.post(f"{AUTH}/register", json=squat)
    assert res.status_code == 201
    res = account.post(f"{ACCOUNT}/email", json={"new_email": "attacker@example.net", "password": "squatter pass"})
    assert res.status_code == 202
    held = last_token(db, "attacker@example.net", "change_email")

    # The real owner takes the account back through forgot / reset password.
    account.cookies.clear()
    assert account.post(f"{AUTH}/forgot-password", json={"email": "victim@example.com"}).status_code == 200
    reset = last_token(db, "victim@example.com", "reset_password")
    res = account.post(f"{AUTH}/reset-password", json={"token": reset, "password": "the owner's own password"})
    assert res.status_code == 200
    owner_cookie = account.cookies.get(SESSION_COOKIE)

    # The attacker's held link must not move the account to their inbox.
    account.cookies.clear()
    res = account.post(f"{AUTH}/verify-email", json={"token": held})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "token_invalid"
    account.cookies.set(SESSION_COOKIE, owner_cookie or "")
    me = account.get(f"{AUTH}/me").json()
    assert (me["email"], me["email_verified"]) == ("victim@example.com", True)


def test_change_email_link_is_dead_after_password_change(account: TestClient, db: Session) -> None:
    login(account, db, make_user(db, email="bo@example.com"))
    account.post(f"{ACCOUNT}/email", json={"new_email": "thief@example.net", "password": PASSWORD})
    held = last_token(db, "thief@example.net", "change_email")
    res = account.patch(
        f"{ACCOUNT}/password", json={"current_password": PASSWORD, "new_password": "a brand new password"}
    )
    assert res.status_code == 204
    res = account.post(f"{AUTH}/verify-email", json={"token": held})
    assert (res.status_code, res.json()["error"]["code"]) == (400, "token_invalid")
    assert account.get(f"{AUTH}/me").json()["email"] == "bo@example.com"


def test_applied_email_change_signs_out_other_devices_only(account: TestClient, db: Session) -> None:
    uid = make_user(db, email="bo@example.com")
    for _ in range(2):  # two other devices
        login(account, db, uid)
    login(account, db, uid)  # this browser
    account.post(f"{ACCOUNT}/email", json={"new_email": "bo.new@example.com", "password": PASSWORD})
    res = account.post(f"{AUTH}/verify-email", json={"token": last_token(db, "bo.new@example.com", "change_email")})
    assert res.json() == {"status": "email_changed", "email": "bo.new@example.com"}
    assert session_count(db, uid) == 1
    assert account.get(f"{AUTH}/me").json()["email"] == "bo.new@example.com"


def test_old_inbox_reset_link_is_dead_after_email_change(account: TestClient, db: Session) -> None:
    login(account, db, make_user(db, email="old@example.com"))
    account.post(f"{AUTH}/forgot-password", json={"email": "old@example.com"})
    old_reset = last_token(db, "old@example.com", "reset_password")
    account.post(f"{ACCOUNT}/email", json={"new_email": "new@example.com", "password": PASSWORD})
    account.post(f"{AUTH}/verify-email", json={"token": last_token(db, "new@example.com", "change_email")})
    res = account.post(f"{AUTH}/reset-password", json={"token": old_reset, "password": "from the old inbox"})
    assert (res.status_code, res.json()["error"]["code"]) == (400, "token_invalid")


def test_lockout_cannot_be_held_open_by_repeated_attempts(client: TestClient, db: Session) -> None:
    clock = freeze(client)
    make_user(db, email="bo@example.com")
    for _ in range(5):
        client.post(f"{AUTH}/login", json={"email": "bo@example.com", "password": "wrong password"})
    for _ in range(14):
        clock.advance(minutes=1)
        ratelimit.reset()  # the per-IP limit runs on wall time; a minute passes here per request
        res = client.post(f"{AUTH}/login", json={"email": "bo@example.com", "password": "wrong password"})
        assert (res.status_code, res.json()["error"]["code"]) == (429, "account_locked")
    clock.advance(minutes=1)  # 15 minutes after the 5th real failure
    ratelimit.reset()
    assert client.post(f"{AUTH}/login", json={"email": "bo@example.com", "password": PASSWORD}).status_code == 200
