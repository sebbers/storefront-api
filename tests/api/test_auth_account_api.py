"""HTTP tests for /account/profile, /account/password, /account/email and /account/sessions."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.auth.sessions import SESSION_COOKIE
from tests.factories import PASSWORD, login, make_user
from tests.factories.auth import (
    emails_to,
    last_token,
    mount_account_routes,
    no_rate_limits,  # noqa: F401  (fixture)
    session_count,
)

pytestmark = pytest.mark.usefixtures("no_rate_limits")

ACCOUNT = "/api/v1/account"


@pytest.fixture
def account(client: TestClient) -> TestClient:
    mount_account_routes(client)
    return client


def sign_in(client: TestClient, email: str = "bo@example.com") -> int:
    res = client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert res.status_code == 200, res.text
    return int(res.json()["id"])


# ---------- profile ----------


def test_update_profile(account: TestClient, db: Session) -> None:
    login(account, db, make_user(db, name="Old"))
    res = account.patch(f"{ACCOUNT}/profile", json={"name": "  New Name "})
    assert res.status_code == 200
    assert res.json()["name"] == "New Name"
    assert account.get("/api/v1/auth/me").json()["name"] == "New Name"


def test_update_profile_rejects_blank_name(account: TestClient, db: Session) -> None:
    login(account, db, make_user(db))
    res = account.patch(f"{ACCOUNT}/profile", json={"name": "  "})
    assert res.status_code == 422 and res.json()["error"]["field"] == "name"


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("PATCH", "/profile", {"name": "x"}),
        ("PATCH", "/password", {"current_password": "x", "new_password": "long enough pw"}),
        ("POST", "/email", {"new_email": "a@example.com", "password": "x"}),
        ("GET", "/sessions", None),
        ("DELETE", "/sessions/1", None),
    ],
)
def test_account_routes_require_login(account: TestClient, method: str, path: str, body: object) -> None:
    res = account.request(method, f"{ACCOUNT}{path}", json=body)
    assert res.status_code == 401


# ---------- password ----------


def test_change_password_revokes_other_sessions(account: TestClient, db: Session) -> None:
    uid = make_user(db, email="bo@example.com")
    login(account, db, uid)  # another device
    login(account, db, uid)  # and another
    sign_in(account)  # this browser
    res = account.patch(
        f"{ACCOUNT}/password", json={"current_password": PASSWORD, "new_password": "a brand new password"}
    )
    assert res.status_code == 204
    assert session_count(db, uid) == 1
    assert account.get("/api/v1/auth/me").status_code == 200  # this session survives
    account.cookies.clear()
    assert (
        account.post("/api/v1/auth/login", json={"email": "bo@example.com", "password": "a brand new password"})
    ).status_code == 200


def test_change_password_wrong_current(account: TestClient, db: Session) -> None:
    make_user(db, email="bo@example.com")
    sign_in(account)
    res = account.patch(
        f"{ACCOUNT}/password", json={"current_password": "not it", "new_password": "a brand new password"}
    )
    assert res.status_code == 400
    assert res.json()["error"] == {
        "code": "invalid_password",
        "message": "Password is incorrect",
        "field": "current_password",
    }


def test_change_password_enforces_policy(account: TestClient, db: Session) -> None:
    login(account, db, make_user(db))
    res = account.patch(f"{ACCOUNT}/password", json={"current_password": PASSWORD, "new_password": "short"})
    assert res.status_code == 422 and res.json()["error"]["field"] == "new_password"


# ---------- email change ----------


def test_email_change_sends_link_to_new_address_and_applies_on_verify(account: TestClient, db: Session) -> None:
    login(account, db, make_user(db, email="bo@example.com"))
    res = account.post(f"{ACCOUNT}/email", json={"new_email": "bo.new@example.com", "password": PASSWORD})
    assert res.status_code == 202
    assert res.json() == {"status": "verification_sent", "new_email": "bo.new@example.com"}
    assert emails_to(db, "bo@example.com") == []  # nothing to the old address
    [message] = emails_to(db, "bo.new@example.com", "change_email")
    assert "/verify-email/" in message["context"]["url"]
    assert account.get("/api/v1/auth/me").json()["email"] == "bo@example.com"  # not yet

    token = last_token(db, "bo.new@example.com", "change_email")
    done = account.post("/api/v1/auth/verify-email", json={"token": token})
    assert done.status_code == 200
    assert done.json() == {"status": "email_changed", "email": "bo.new@example.com"}
    assert account.get("/api/v1/auth/me").json()["email"] == "bo.new@example.com"


def test_email_change_wrong_password(account: TestClient, db: Session) -> None:
    login(account, db, make_user(db))
    res = account.post(f"{ACCOUNT}/email", json={"new_email": "x@example.com", "password": "wrong"})
    assert res.status_code == 400 and res.json()["error"]["field"] == "password"


def test_email_change_to_taken_address(account: TestClient, db: Session) -> None:
    make_user(db, email="taken@example.com")
    login(account, db, make_user(db))
    res = account.post(f"{ACCOUNT}/email", json={"new_email": "taken@example.com", "password": PASSWORD})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "email_taken"


def test_email_change_invalid_address(account: TestClient, db: Session) -> None:
    login(account, db, make_user(db))
    res = account.post(f"{ACCOUNT}/email", json={"new_email": "nope", "password": PASSWORD})
    assert res.status_code == 422


# ---------- sessions ----------


def test_list_sessions_marks_current(account: TestClient, db: Session) -> None:
    uid = make_user(db, email="bo@example.com")
    login(account, db, uid)  # elsewhere
    other = make_user(db)
    login(account, db, other)  # someone else's session isn't listed
    account.cookies.clear()
    sign_in(account)
    res = account.get(f"{ACCOUNT}/sessions")
    assert res.status_code == 200
    sessions = res.json()
    assert len(sessions) == 2
    assert [s["current"] for s in sessions].count(True) == 1
    current = next(s for s in sessions if s["current"])
    assert current["user_agent"] == "testclient"
    assert set(current) == {"id", "created_at", "last_seen_at", "expires_at", "ip", "user_agent", "current"}


def test_revoke_other_session(account: TestClient, db: Session) -> None:
    uid = make_user(db, email="bo@example.com")
    login(account, db, uid)
    other_cookie = account.cookies.get(SESSION_COOKIE)
    account.cookies.clear()
    sign_in(account)
    other_id = next(s["id"] for s in account.get(f"{ACCOUNT}/sessions").json() if not s["current"])
    res = account.delete(f"{ACCOUNT}/sessions/{other_id}")
    assert res.status_code == 204
    assert SESSION_COOKIE not in (res.headers.get("set-cookie") or "")
    assert account.get("/api/v1/auth/me").status_code == 200
    account.cookies.set(SESSION_COOKIE, other_cookie or "")
    assert account.get("/api/v1/auth/me").status_code == 401


def test_revoke_current_session_clears_cookie(account: TestClient, db: Session) -> None:
    make_user(db, email="bo@example.com")
    sign_in(account)
    current_id = account.get(f"{ACCOUNT}/sessions").json()[0]["id"]
    res = account.delete(f"{ACCOUNT}/sessions/{current_id}")
    assert res.status_code == 204
    assert SESSION_COOKIE in (res.headers.get("set-cookie") or "")
    assert account.get("/api/v1/auth/me").status_code == 401


def test_cannot_revoke_someone_elses_session(account: TestClient, db: Session) -> None:
    victim = make_user(db)
    login(account, db, victim)
    victim_cookie = account.cookies.get(SESSION_COOKIE)
    victim_session = account.get(f"{ACCOUNT}/sessions").json()[0]["id"]
    login(account, db, make_user(db))
    res = account.delete(f"{ACCOUNT}/sessions/{victim_session}")
    assert res.status_code == 404
    assert res.json()["error"]["code"] == "session_not_found"
    account.cookies.set(SESSION_COOKIE, victim_cookie or "")
    assert account.get("/api/v1/auth/me").status_code == 200


def test_openapi_account_operations(account: TestClient) -> None:
    spec = account.get("/api/v1/openapi.json").json()
    ops = {
        op["operationId"]: op["tags"]
        for path, item in spec["paths"].items()
        if path.startswith("/api/v1/account/")
        for op in item.values()
    }
    assert (
        ops.items()
        >= {
            "updateProfile": ["account"],
            "changePassword": ["account"],
            "requestEmailChange": ["account"],
            "listSessions": ["account"],
            "revokeSession": ["account"],
        }.items()
    )
