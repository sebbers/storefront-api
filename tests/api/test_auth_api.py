"""HTTP tests for /auth/*: status codes, error codes, cookies and the security requirements."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.sessions import SESSION_COOKIE, SESSION_TTL
from app.config import get_settings
from tests.factories import PASSWORD, login, make_user
from tests.factories.auth import (
    emails_to,
    freeze,
    last_token,
    no_rate_limits,  # noqa: F401  (fixture)
    register,
    session_count,
)

pytestmark = pytest.mark.usefixtures("no_rate_limits")

API = "/api/v1/auth"


def set_cookie_header(res: object) -> str:
    return "; ".join(res.headers.get_list("set-cookie"))  # type: ignore[attr-defined]


# ---------- register ----------


def test_register_returns_user_and_sets_session_cookie(client: TestClient, db: Session) -> None:
    res = client.post(f"{API}/register", json={"email": "ann@example.com", "password": "long password!", "name": "Ann"})
    assert res.status_code == 201
    body = res.json()
    assert {k: body[k] for k in ("email", "name", "role", "email_verified", "has_password")} == {
        "email": "ann@example.com",
        "name": "Ann",
        "role": "customer",
        "email_verified": False,
        "has_password": True,
    }
    cookie = set_cookie_header(res).lower()
    assert f"{SESSION_COOKIE}=" in cookie
    assert "httponly" in cookie and "samesite=lax" in cookie and "path=/" in cookie
    assert f"max-age={int(SESSION_TTL.total_seconds())}" in cookie
    assert "secure" not in cookie  # session_cookie_secure is False outside prod
    assert client.get(f"{API}/me").json()["email"] == "ann@example.com"
    assert len(emails_to(db, "ann@example.com", "verify_email")) == 1


def test_session_cookie_secure_follows_settings(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "session_cookie_secure", True)
    res = client.post(f"{API}/register", json={"email": "s@example.com", "password": "long password!"})
    assert "secure" in set_cookie_header(res).lower()


def test_register_duplicate_email_conflicts(client: TestClient, db: Session) -> None:
    make_user(db, email="ann@example.com")
    res = client.post(f"{API}/register", json={"email": "Ann@Example.com", "password": "long password!"})
    assert res.status_code == 409
    assert res.json()["error"] == {
        "code": "email_taken",
        "message": "An account with this email already exists",
        "field": "email",
    }


def test_register_rejects_short_password(client: TestClient) -> None:
    res = client.post(f"{API}/register", json={"email": "a@example.com", "password": "123456789"})
    assert res.status_code == 422
    assert res.json()["error"]["code"] == "invalid_request"
    assert res.json()["error"]["field"] == "password"


def test_register_rejects_bad_email(client: TestClient) -> None:
    res = client.post(f"{API}/register", json={"email": "not-an-email", "password": "long password!"})
    assert res.status_code == 422
    assert res.json()["error"]["field"] == "email"


def test_register_needs_csrf_header(client: TestClient) -> None:
    res = client.post(
        f"{API}/register",
        json={"email": "a@example.com", "password": "long password!"},
        headers={"X-Requested-With": ""},
    )
    assert res.status_code == 403


def test_register_is_rate_limited(client: TestClient) -> None:
    codes = [
        client.post(f"{API}/register", json={"email": f"r{i}@example.com", "password": "long password!"}).status_code
        for i in range(6)
    ]
    assert codes == [201] * 5 + [429]


# ---------- login / logout / me ----------


def test_login_sets_cookie_and_me_works(client: TestClient, db: Session) -> None:
    make_user(db, email="bo@example.com", name="Bo")
    res = client.post(f"{API}/login", json={"email": "bo@example.com", "password": PASSWORD})
    assert res.status_code == 200
    assert res.json()["name"] == "Bo"
    assert f"{SESSION_COOKIE}=" in set_cookie_header(res)
    me = client.get(f"{API}/me")
    assert me.status_code == 200 and me.json()["email"] == "bo@example.com"


def test_login_unknown_email_and_wrong_password_look_the_same(client: TestClient, db: Session) -> None:
    make_user(db, email="bo@example.com")
    wrong = client.post(f"{API}/login", json={"email": "bo@example.com", "password": "wrong password"})
    unknown = client.post(f"{API}/login", json={"email": "nobody@example.com", "password": "wrong password"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()
    assert wrong.json()["error"]["code"] == "invalid_credentials"
    assert SESSION_COOKIE not in set_cookie_header(wrong)


def test_lockout_after_5_failures(client: TestClient, db: Session) -> None:
    make_user(db, email="bo@example.com")
    for _ in range(5):
        res = client.post(f"{API}/login", json={"email": "bo@example.com", "password": "wrong password"})
        assert res.status_code == 401
    locked = client.post(f"{API}/login", json={"email": "bo@example.com", "password": PASSWORD})
    assert locked.status_code == 429
    assert locked.json()["error"]["code"] == "account_locked"
    rows = db.execute(
        text("SELECT count(*), bool_or(succeeded) FROM login_attempts WHERE email = 'bo@example.com'")
    ).one()
    assert (rows[0], rows[1]) == (5, False)  # the refused attempt is logged, not counted
    audited = db.execute(text("SELECT count(*) FROM audit_log WHERE action = 'auth.login_locked'")).scalar_one()
    assert audited == 0  # never written to the append-only audit log (unbounded growth)


def test_lockout_lifts_after_window(client: TestClient, db: Session) -> None:
    clock = freeze(client)
    make_user(db, email="bo@example.com")
    for _ in range(5):
        client.post(f"{API}/login", json={"email": "bo@example.com", "password": "wrong password"})
    assert client.post(f"{API}/login", json={"email": "bo@example.com", "password": PASSWORD}).status_code == 429
    clock.advance(minutes=16)  # 15-minute window, and the locked attempt at t=0 ages out too
    assert client.post(f"{API}/login", json={"email": "bo@example.com", "password": PASSWORD}).status_code == 200


def test_login_emits_cart_and_visitor_cookies(client: TestClient, db: Session) -> None:
    from app import events

    seen: list[dict[str, object]] = []

    def spy(session: Session, **data: object) -> None:
        seen.append(data)

    events.on("user.logged_in")(spy)
    try:
        uid = make_user(db, email="bo@example.com")
        client.cookies.set("sf_cart", "guest-cart-token")
        client.cookies.set("sf_vid", "visitor-42")
        client.post(f"{API}/login", json={"email": "bo@example.com", "password": PASSWORD})
        client.cookies.delete("sf_cart")
        client.cookies.delete("sf_vid")
        client.post(f"{API}/login", json={"email": "bo@example.com", "password": PASSWORD})
    finally:
        events._subscribers["user.logged_in"].remove(spy)
    assert seen == [
        {"user_id": uid, "cart_token": "guest-cart-token", "visitor_id": "visitor-42"},
        {"user_id": uid, "cart_token": None, "visitor_id": None},
    ]


def test_login_is_rate_limited_per_ip(client: TestClient, db: Session) -> None:
    codes = [
        client.post(f"{API}/login", json={"email": f"x{i}@example.com", "password": "nope"}).status_code
        for i in range(11)
    ]
    assert codes[:10] == [401] * 10
    assert codes[10] == 429
    assert (
        client.post(f"{API}/login", json={"email": "y@example.com", "password": "nope"}).json()["error"]["code"]
        == "rate_limited"
    )


def test_logout_revokes_session_and_clears_cookie(client: TestClient, db: Session) -> None:
    uid = make_user(db, email="bo@example.com")
    client.post(f"{API}/login", json={"email": "bo@example.com", "password": PASSWORD})
    token = client.cookies.get(SESSION_COOKIE)
    res = client.post(f"{API}/logout")
    assert res.status_code == 204
    assert f'{SESSION_COOKIE}=""' in set_cookie_header(res) or "max-age=0" in set_cookie_header(res).lower()
    assert session_count(db, uid) == 0
    client.cookies.set(SESSION_COOKIE, token or "")  # replaying the old cookie doesn't work
    assert client.get(f"{API}/me").status_code == 401


def test_logout_without_session_is_fine(client: TestClient) -> None:
    assert client.post(f"{API}/logout").status_code == 204


def test_me_requires_login(client: TestClient) -> None:
    res = client.get(f"{API}/me")
    assert res.status_code == 401
    assert res.json()["error"]["code"] == "unauthorized"


def test_expired_session_is_rejected(client: TestClient, db: Session) -> None:
    clock = freeze(client)
    make_user(db, email="bo@example.com")
    client.post(f"{API}/login", json={"email": "bo@example.com", "password": PASSWORD})
    clock.advance(days=31)
    assert client.get(f"{API}/me").status_code == 401


# ---------- email verification ----------


def test_verify_email_flow(client: TestClient, db: Session) -> None:
    register(client, "ann@example.com")
    token = last_token(db, "ann@example.com", "verify_email")
    res = client.post(f"{API}/verify-email", json={"token": token})
    assert res.status_code == 200
    assert res.json() == {"status": "verified", "email": "ann@example.com"}
    assert client.get(f"{API}/me").json()["email_verified"] is True
    assert len(emails_to(db, "ann@example.com", "welcome")) == 1


def test_expired_token(client: TestClient, db: Session) -> None:
    clock = freeze(client)
    register(client, "ann@example.com")
    token = last_token(db, "ann@example.com", "verify_email")
    clock.advance(hours=48, seconds=1)
    res = client.post(f"{API}/verify-email", json={"token": token})
    assert res.status_code == 400
    assert res.json()["error"] == {
        "code": "token_invalid",
        "message": "This link is invalid or has expired",
        "field": "token",
    }


def test_verify_email_rejects_garbage_and_reuse(client: TestClient, db: Session) -> None:
    assert client.post(f"{API}/verify-email", json={"token": "nope"}).json()["error"]["code"] == "token_invalid"
    register(client, "ann@example.com")
    token = last_token(db, "ann@example.com", "verify_email")
    assert client.post(f"{API}/verify-email", json={"token": token}).status_code == 200
    assert client.post(f"{API}/verify-email", json={"token": token}).status_code == 400


def test_resend_verification(client: TestClient, db: Session) -> None:
    register(client, "ann@example.com")
    res = client.post(f"{API}/resend-verification")
    assert res.status_code == 200 and res.json() == {"status": "sent"}
    assert len(emails_to(db, "ann@example.com", "verify_email")) == 2
    first, second = (m["context"]["url"] for m in emails_to(db, "ann@example.com", "verify_email"))
    assert first != second  # a fresh token each time


def test_resend_verification_when_already_verified(client: TestClient, db: Session) -> None:
    login(client, db, make_user(db, email="bo@example.com", verified=True))
    assert client.post(f"{API}/resend-verification").json() == {"status": "already_verified"}
    assert emails_to(db, "bo@example.com") == []


def test_resend_verification_requires_login(client: TestClient) -> None:
    assert client.post(f"{API}/resend-verification").status_code == 401


def test_resend_verification_is_rate_limited(client: TestClient, db: Session) -> None:
    login(client, db, make_user(db, verified=False))
    codes = [client.post(f"{API}/resend-verification").status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]


# ---------- forgot / reset password ----------


def test_no_account_enumeration_on_forgot_password(client: TestClient, db: Session) -> None:
    make_user(db, email="bo@example.com")
    known = client.post(f"{API}/forgot-password", json={"email": "bo@example.com"})
    unknown = client.post(f"{API}/forgot-password", json={"email": "nobody@example.com"})
    assert known.status_code == unknown.status_code == 200
    assert known.json() == unknown.json() == {"status": "sent"}
    assert known.headers.get("set-cookie") == unknown.headers.get("set-cookie")
    assert len(emails_to(db, "bo@example.com", "reset_password")) == 1
    assert emails_to(db, "nobody@example.com") == []


def test_forgot_password_is_rate_limited(client: TestClient) -> None:
    codes = [client.post(f"{API}/forgot-password", json={"email": "a@example.com"}).status_code for _ in range(6)]
    assert codes == [200] * 5 + [429]


def test_reset_password_flow(client: TestClient, db: Session) -> None:
    make_user(db, email="bo@example.com")
    client.post(f"{API}/forgot-password", json={"email": "bo@example.com"})
    token = last_token(db, "bo@example.com", "reset_password")
    res = client.post(f"{API}/reset-password", json={"token": token, "password": "my new password"})
    assert res.status_code == 200
    assert res.json()["email"] == "bo@example.com"
    assert f"{SESSION_COOKIE}=" in set_cookie_header(res)
    assert client.post(f"{API}/login", json={"email": "bo@example.com", "password": PASSWORD}).status_code == 401
    assert (
        client.post(f"{API}/login", json={"email": "bo@example.com", "password": "my new password"}).status_code == 200
    )


def test_reused_reset_token(client: TestClient, db: Session) -> None:
    make_user(db, email="bo@example.com")
    client.post(f"{API}/forgot-password", json={"email": "bo@example.com"})
    token = last_token(db, "bo@example.com", "reset_password")
    assert client.post(f"{API}/reset-password", json={"token": token, "password": "first new pass"}).status_code == 200
    again = client.post(f"{API}/reset-password", json={"token": token, "password": "second new pass"})
    assert again.status_code == 400
    assert again.json()["error"]["code"] == "token_invalid"


def test_reset_token_expires_after_an_hour(client: TestClient, db: Session) -> None:
    clock = freeze(client)
    make_user(db, email="bo@example.com")
    client.post(f"{API}/forgot-password", json={"email": "bo@example.com"})
    token = last_token(db, "bo@example.com", "reset_password")
    clock.advance(hours=1, seconds=1)
    res = client.post(f"{API}/reset-password", json={"token": token, "password": "a new password"})
    assert res.status_code == 400 and res.json()["error"]["code"] == "token_invalid"


def test_reset_revokes_other_sessions(client: TestClient, db: Session) -> None:
    uid = make_user(db, email="bo@example.com")
    for _ in range(3):  # three other devices
        login(client, db, uid)
    other_device = client.cookies.get(SESSION_COOKIE)
    client.cookies.clear()
    client.post(f"{API}/forgot-password", json={"email": "bo@example.com"})
    token = last_token(db, "bo@example.com", "reset_password")
    res = client.post(f"{API}/reset-password", json={"token": token, "password": "my new password"})
    assert res.status_code == 200
    assert session_count(db, uid) == 1  # only the session the reset just created
    assert client.get(f"{API}/me").status_code == 200
    client.cookies.set(SESSION_COOKIE, other_device or "")
    assert client.get(f"{API}/me").status_code == 401


def test_reset_password_validates_new_password(client: TestClient) -> None:
    res = client.post(f"{API}/reset-password", json={"token": "x", "password": "short"})
    assert res.status_code == 422


def test_reset_window_matches_spec(client: TestClient, db: Session) -> None:
    clock = freeze(client)
    make_user(db, email="bo@example.com")
    client.post(f"{API}/forgot-password", json={"email": "bo@example.com"})
    token = last_token(db, "bo@example.com", "reset_password")
    clock.advance(minutes=59)
    assert client.post(f"{API}/reset-password", json={"token": token, "password": "a new password"}).status_code == 200


def test_verify_window_matches_spec(client: TestClient, db: Session) -> None:
    clock = freeze(client)
    register(client, "ann@example.com")
    clock.advance(hours=47, minutes=59)
    token = last_token(db, "ann@example.com", "verify_email")
    assert client.post(f"{API}/verify-email", json={"token": token}).status_code == 200


def test_openapi_has_operation_ids_and_tags(client: TestClient) -> None:
    spec = client.get("/api/v1/openapi.json").json()
    ops = {
        op["operationId"]: op
        for path, item in spec["paths"].items()
        if path.startswith("/api/v1/auth")
        for op in item.values()
    }
    assert {
        "registerUser",
        "loginUser",
        "logoutUser",
        "verifyEmail",
        "resendVerification",
        "forgotPassword",
        "resetPassword",
        "getMe",
        "startGithubOauth",
        "githubOauthCallback",
    } <= set(ops)
    assert all(op["tags"] == ["auth"] for op in ops.values())
    assert "UserOut" in spec["components"]["schemas"]
