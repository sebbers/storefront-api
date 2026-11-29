"""Auth services and the accounts repository against real Postgres (rolled back per test)."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth import passwords
from app.auth.sessions import load_user
from app.auth.tokens import hash_token, new_token
from app.errors import AppError
from app.events import on
from app.repositories import users as repo
from app.services import auth, oauth
from app.services.auth import ClientContext
from app.services.oauth import OAuthError
from tests.factories import PASSWORD, make_user
from tests.factories.auth import FakeGitHub, emails_to, last_token

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
CTX = ClientContext(ip="203.0.113.7", user_agent="pytest", cart_token="cart-tok", visitor_id="vid-1")
GOOD = "a long enough password"


def register(db: Session, email: str = "ann@example.com", now: datetime = NOW) -> auth.AuthResult:
    return auth.register(db, email=email, password=GOOD, name="Ann", ctx=CTX, now=now)


def attempts(db: Session, email: str) -> list[tuple[bool, str | None]]:
    rows = db.execute(
        text("SELECT succeeded, host(ip) FROM login_attempts WHERE email = :e ORDER BY id"), {"e": email}
    ).all()
    return [(r[0], r[1]) for r in rows]


# ---------- register ----------


def test_register_creates_user_session_and_verification_email(db: Session) -> None:
    result = register(db)
    assert result.user.email == "ann@example.com"
    assert result.user.email_verified is False
    assert passwords.verify(result.user.password_hash, GOOD)
    assert load_user(db, result.session_token, now=NOW) is not None
    [message] = emails_to(db, "ann@example.com", "verify_email")
    assert message["context"]["url"].startswith("http://localhost:3000/verify-email/")


def test_register_stores_only_token_hashes(db: Session) -> None:
    result = register(db)
    token = last_token(db, "ann@example.com", "verify_email")
    stored = db.execute(text("SELECT token_hash FROM auth_tokens WHERE user_id = :u"), {"u": result.user.id}).scalar()
    assert bytes(stored) == hash_token(token)
    session_hash = db.execute(text("SELECT token_hash FROM sessions WHERE user_id = :u"), {"u": result.user.id})
    assert bytes(session_hash.scalar_one()) == hash_token(result.session_token)


def test_register_duplicate_email_is_case_insensitive(db: Session) -> None:
    register(db, "ann@example.com")
    with pytest.raises(AppError) as exc:
        register(db, "ANN@Example.COM")
    assert (exc.value.code, exc.value.status) == ("email_taken", 409)


def test_register_emits_registered_and_logged_in(db: Session) -> None:
    seen: list[tuple[str, dict[str, object]]] = []

    @on("user.registered")
    def _registered(session: Session, **data: object) -> None:
        seen.append(("user.registered", data))

    @on("user.logged_in")
    def _logged_in(session: Session, **data: object) -> None:
        seen.append(("user.logged_in", data))

    try:
        result = register(db)
    finally:
        from app import events

        events._subscribers["user.registered"].remove(_registered)
        events._subscribers["user.logged_in"].remove(_logged_in)
    assert seen == [
        ("user.registered", {"user_id": result.user.id}),
        ("user.logged_in", {"user_id": result.user.id, "cart_token": "cart-tok", "visitor_id": "vid-1"}),
    ]


# ---------- login and lockout ----------


def test_login_records_attempts_with_ip(db: Session) -> None:
    make_user(db, email="bo@example.com")
    with pytest.raises(AppError):
        auth.login(db, email="bo@example.com", password="wrong password", ctx=CTX, now=NOW)
    auth.login(db, email="bo@example.com", password=PASSWORD, ctx=CTX, now=NOW)
    assert attempts(db, "bo@example.com") == [(False, "203.0.113.7"), (True, "203.0.113.7")]


def test_unknown_email_and_wrong_password_give_same_error(db: Session) -> None:
    make_user(db, email="bo@example.com")
    errors = []
    for email in ("bo@example.com", "nobody@example.com"):
        with pytest.raises(AppError) as exc:
            auth.login(db, email=email, password="wrong password", ctx=CTX, now=NOW)
        errors.append((exc.value.code, exc.value.message, exc.value.status))
    assert errors[0] == errors[1] == ("invalid_credentials", "Email or password is incorrect", 401)


def test_unknown_email_still_spends_a_hash(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str | None] = []
    real = passwords.verify_or_dummy

    def spy(password_hash: str | None, password: str) -> bool:
        calls.append(password_hash)
        return real(password_hash, password)

    monkeypatch.setattr(passwords, "verify_or_dummy", spy)
    with pytest.raises(AppError):
        auth.login(db, email="nobody@example.com", password="whatever", ctx=CTX, now=NOW)
    assert calls == [None]  # verify_or_dummy(None, ...) hashes against a dummy


def test_lockout_after_5_failures(db: Session) -> None:
    make_user(db, email="bo@example.com")
    for _ in range(5):
        with pytest.raises(AppError) as exc:
            auth.login(db, email="bo@example.com", password="wrong password", ctx=CTX, now=NOW)
        assert exc.value.code == "invalid_credentials"
    with pytest.raises(AppError) as exc:
        auth.login(db, email="bo@example.com", password=PASSWORD, ctx=CTX, now=NOW)  # even the right one
    assert (exc.value.code, exc.value.status) == ("account_locked", 429)
    # The refused attempt is recorded in the audit log, not as one more failure (which would
    # keep sliding the lockout window).
    assert len(attempts(db, "bo@example.com")) == 5
    locked = db.execute(text("SELECT after FROM audit_log WHERE action = 'auth.login_locked'")).scalars().all()
    assert [(a["email"], a["ip"]) for a in locked] == [("bo@example.com", "203.0.113.7")]


def test_lockout_applies_to_unknown_emails_too(db: Session) -> None:
    """Otherwise "locked" vs "invalid" would reveal which emails exist."""
    for _ in range(5):
        with pytest.raises(AppError):
            auth.login(db, email="ghost@example.com", password="nope", ctx=CTX, now=NOW)
    with pytest.raises(AppError) as exc:
        auth.login(db, email="ghost@example.com", password="nope", ctx=CTX, now=NOW)
    assert exc.value.code == "account_locked"


def test_lockout_is_case_insensitive(db: Session) -> None:
    make_user(db, email="bo@example.com")
    for i in range(5):
        with pytest.raises(AppError):
            auth.login(db, email="BO@example.com" if i % 2 else "bo@EXAMPLE.com", password="x", ctx=CTX, now=NOW)
    with pytest.raises(AppError) as exc:
        auth.login(db, email="bo@example.com", password=PASSWORD, ctx=CTX, now=NOW)
    assert exc.value.code == "account_locked"


def test_lockout_expires_after_window(db: Session) -> None:
    make_user(db, email="bo@example.com")
    for _ in range(5):
        with pytest.raises(AppError):
            auth.login(db, email="bo@example.com", password="wrong", ctx=CTX, now=NOW)
    later = NOW + timedelta(minutes=15, seconds=1)
    assert auth.login(db, email="bo@example.com", password=PASSWORD, ctx=CTX, now=later).user.email == "bo@example.com"


def test_successful_login_resets_failure_count(db: Session) -> None:
    make_user(db, email="bo@example.com")
    for _ in range(4):
        with pytest.raises(AppError):
            auth.login(db, email="bo@example.com", password="wrong", ctx=CTX, now=NOW)
    auth.login(db, email="bo@example.com", password=PASSWORD, ctx=CTX, now=NOW + timedelta(seconds=1))
    for _ in range(4):
        with pytest.raises(AppError) as exc:
            auth.login(db, email="bo@example.com", password="wrong", ctx=CTX, now=NOW + timedelta(seconds=2))
        assert exc.value.code == "invalid_credentials"


def test_lockout_respects_settings(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "login_max_failures", 2)
    make_user(db, email="bo@example.com")
    for _ in range(2):
        with pytest.raises(AppError):
            auth.login(db, email="bo@example.com", password="wrong", ctx=CTX, now=NOW)
    with pytest.raises(AppError) as exc:
        auth.login(db, email="bo@example.com", password=PASSWORD, ctx=CTX, now=NOW)
    assert exc.value.code == "account_locked"


def test_login_rehashes_outdated_hash(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    uid = make_user(db, email="bo@example.com")
    old = repo.get_by_id(db, uid)
    assert old is not None
    monkeypatch.setattr(passwords, "needs_rehash", lambda h: True)
    auth.login(db, email="bo@example.com", password=PASSWORD, ctx=CTX, now=NOW)
    new = repo.get_by_id(db, uid)
    assert new is not None and new.password_hash != old.password_hash
    assert passwords.verify(new.password_hash, PASSWORD)


def test_login_without_password_hash_fails(db: Session) -> None:
    uid = make_user(db, email="gh@example.com")
    repo.set_password_hash(db, uid, None, now=NOW)
    with pytest.raises(AppError) as exc:
        auth.login(db, email="gh@example.com", password=PASSWORD, ctx=CTX, now=NOW)
    assert exc.value.code == "invalid_credentials"


# ---------- tokens ----------


def test_verify_email_once(db: Session) -> None:
    register(db)
    token = last_token(db, "ann@example.com", "verify_email")
    assert auth.verify_email(db, token=token, now=NOW).status == "verified"
    assert repo.get_by_email(db, "ann@example.com").email_verified  # type: ignore[union-attr]
    assert len(emails_to(db, "ann@example.com", "welcome")) == 1
    with pytest.raises(AppError) as exc:
        auth.verify_email(db, token=token, now=NOW)
    assert exc.value.code == "token_invalid"


def test_expired_token(db: Session) -> None:
    register(db)
    token = last_token(db, "ann@example.com", "verify_email")
    with pytest.raises(AppError) as exc:
        auth.verify_email(db, token=token, now=NOW + timedelta(hours=48, seconds=1))
    assert (exc.value.code, exc.value.status) == ("token_invalid", 400)
    assert auth.verify_email(db, token=token, now=NOW + timedelta(hours=47)).status == "verified"


def test_tokens_are_purpose_bound(db: Session) -> None:
    register(db)
    verify = last_token(db, "ann@example.com", "verify_email")
    with pytest.raises(AppError):
        auth.reset_password(db, token=verify, password="another long password", ctx=CTX, now=NOW)


def test_reset_token_expires_after_an_hour(db: Session) -> None:
    make_user(db, email="bo@example.com")
    auth.forgot_password(db, email="bo@example.com", now=NOW)
    token = last_token(db, "bo@example.com", "reset_password")
    with pytest.raises(AppError) as exc:
        auth.reset_password(
            db, token=token, password="another long password", ctx=CTX, now=NOW + timedelta(hours=1, seconds=1)
        )
    assert exc.value.code == "token_invalid"


def test_reused_reset_token(db: Session) -> None:
    make_user(db, email="bo@example.com")
    auth.forgot_password(db, email="bo@example.com", now=NOW)
    token = last_token(db, "bo@example.com", "reset_password")
    auth.reset_password(db, token=token, password="first new password", ctx=CTX, now=NOW)
    with pytest.raises(AppError) as exc:
        auth.reset_password(db, token=token, password="second new password", ctx=CTX, now=NOW)
    assert exc.value.code == "token_invalid"
    user = repo.get_by_email(db, "bo@example.com")
    assert user is not None and passwords.verify(user.password_hash, "first new password")


def test_reset_burns_other_outstanding_reset_links(db: Session) -> None:
    make_user(db, email="bo@example.com")
    auth.forgot_password(db, email="bo@example.com", now=NOW)
    first = last_token(db, "bo@example.com", "reset_password")
    auth.forgot_password(db, email="bo@example.com", now=NOW)
    second = last_token(db, "bo@example.com", "reset_password")
    auth.reset_password(db, token=second, password="first new password", ctx=CTX, now=NOW)
    with pytest.raises(AppError):
        auth.reset_password(db, token=first, password="attacker password!", ctx=CTX, now=NOW)


def test_reset_revokes_other_sessions(db: Session) -> None:
    uid = make_user(db, email="bo@example.com", verified=False)
    old = [auth.login(db, email="bo@example.com", password=PASSWORD, ctx=CTX, now=NOW).session_token for _ in "ab"]
    auth.forgot_password(db, email="bo@example.com", now=NOW)
    result = auth.reset_password(
        db, token=last_token(db, "bo@example.com", "reset_password"), password="brand new password", ctx=CTX, now=NOW
    )
    assert all(load_user(db, t, now=NOW) is None for t in old)
    assert load_user(db, result.session_token, now=NOW) is not None
    assert result.user.id == uid and result.user.email_verified  # the link proved the address


def test_no_account_enumeration_on_forgot_password_service(db: Session) -> None:
    auth.forgot_password(db, email="nobody@example.com", now=NOW)  # returns normally
    assert emails_to(db, "nobody@example.com") == []


def test_consume_rejects_unknown_token(db: Session) -> None:
    _, digest = new_token()
    assert repo.consume_auth_token(db, token_hash=digest, purposes=("verify_email",), now=NOW) is None


# ---------- email change ----------


def test_email_change_applies_only_on_verify(db: Session) -> None:
    uid = make_user(db, email="bo@example.com")
    auth.request_email_change(db, user_id=uid, new_email="bo.new@example.com", password=PASSWORD, now=NOW)
    assert repo.get_by_id(db, uid).email == "bo@example.com"  # type: ignore[union-attr]
    token = last_token(db, "bo.new@example.com", "change_email")
    result = auth.verify_email(db, token=token, now=NOW + timedelta(hours=23))
    assert (result.status, result.email) == ("email_changed", "bo.new@example.com")
    user = repo.get_by_id(db, uid)
    assert user is not None and user.email == "bo.new@example.com" and user.email_verified


def test_email_change_token_expires_after_24h(db: Session) -> None:
    uid = make_user(db, email="bo@example.com")
    auth.request_email_change(db, user_id=uid, new_email="bo.new@example.com", password=PASSWORD, now=NOW)
    token = last_token(db, "bo.new@example.com", "change_email")
    with pytest.raises(AppError) as exc:
        auth.verify_email(db, token=token, now=NOW + timedelta(hours=24, seconds=1))
    assert exc.value.code == "token_invalid"


def test_email_change_needs_password_and_a_free_address(db: Session) -> None:
    uid = make_user(db, email="bo@example.com")
    make_user(db, email="taken@example.com")
    with pytest.raises(AppError) as exc:
        auth.request_email_change(db, user_id=uid, new_email="x@example.com", password="wrong", now=NOW)
    assert (exc.value.code, exc.value.field) == ("invalid_password", "password")
    with pytest.raises(AppError) as exc:
        auth.request_email_change(db, user_id=uid, new_email="TAKEN@example.com", password=PASSWORD, now=NOW)
    assert (exc.value.code, exc.value.status) == ("email_taken", 409)
    with pytest.raises(AppError) as exc:
        auth.request_email_change(db, user_id=uid, new_email="Bo@Example.com", password=PASSWORD, now=NOW)
    assert exc.value.code == "email_unchanged"


def test_email_change_to_address_taken_meanwhile_is_rejected(db: Session) -> None:
    uid = make_user(db, email="bo@example.com")
    auth.request_email_change(db, user_id=uid, new_email="race@example.com", password=PASSWORD, now=NOW)
    token = last_token(db, "race@example.com", "change_email")
    make_user(db, email="race@example.com")
    with pytest.raises(AppError) as exc:
        auth.verify_email(db, token=token, now=NOW)
    assert exc.value.code == "email_taken"
    assert repo.get_by_id(db, uid).email == "bo@example.com"  # type: ignore[union-attr]


# ---------- password change and sessions ----------


def test_change_password_revokes_other_sessions_only(db: Session) -> None:
    uid = make_user(db, email="bo@example.com")
    keep = auth.login(db, email="bo@example.com", password=PASSWORD, ctx=CTX, now=NOW).session_token
    other = auth.login(db, email="bo@example.com", password=PASSWORD, ctx=CTX, now=NOW).session_token
    current = load_user(db, keep, now=NOW)
    assert current is not None
    revoked = auth.change_password(
        db,
        user_id=uid,
        current_session_id=current.session_id,
        current_password=PASSWORD,
        new_password="a different password",
        now=NOW,
    )
    assert revoked == 1
    assert load_user(db, keep, now=NOW) is not None
    assert load_user(db, other, now=NOW) is None


def test_change_password_rejects_wrong_current(db: Session) -> None:
    uid = make_user(db)
    with pytest.raises(AppError) as exc:
        auth.change_password(
            db, user_id=uid, current_session_id=0, current_password="nope", new_password="whatever long", now=NOW
        )
    assert (exc.value.code, exc.value.field) == ("invalid_password", "current_password")


def test_revoke_session_is_scoped_to_owner(db: Session) -> None:
    mine = make_user(db)
    theirs = make_user(db)
    from app.auth.sessions import create_session

    token = create_session(db, theirs, now=NOW)
    their_session = load_user(db, token, now=NOW)
    assert their_session is not None
    with pytest.raises(AppError) as exc:
        auth.revoke_session(db, user_id=mine, session_id=their_session.session_id, now=NOW)
    assert exc.value.code == "session_not_found"
    assert load_user(db, token, now=NOW) is not None


# ---------- OAuth account resolution ----------


@pytest.fixture
def github_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "github_client_id", "cid")
    monkeypatch.setattr(get_settings(), "github_client_secret", "secret")


def oauth_callback(db: Session, gh: FakeGitHub, redirect_to: str = "/account") -> oauth.CallbackResult:
    started = oauth.start(db, redirect_to=redirect_to, now=NOW)
    return oauth.callback(
        db, code="code-1", state=started.state, cookie_state=started.state, client=gh, ctx=CTX, now=NOW
    )


@pytest.mark.usefixtures("github_configured")
def test_oauth_creates_passwordless_verified_user(db: Session) -> None:
    result = oauth_callback(db, FakeGitHub(email="new.gh@example.com", name=None, login="newbie"))
    assert result.created and not result.linked and result.redirect_to == "/account"
    user = repo.get_by_id(db, result.user_id)
    assert user is not None
    assert (user.email, user.name, user.password_hash, user.email_verified) == (
        "new.gh@example.com",
        "newbie",
        None,
        True,
    )
    assert len(emails_to(db, "new.gh@example.com", "welcome")) == 1


@pytest.mark.usefixtures("github_configured")
def test_oauth_account_linking_by_verified_email(db: Session) -> None:
    uid = make_user(db, email="Octo@Example.com")
    result = oauth_callback(db, FakeGitHub(email="octo@example.com"))
    assert (result.user_id, result.created, result.linked) == (uid, False, True)
    assert repo.get_oauth_identity_user(db, "github", "9001") == uid
    user = repo.get_by_id(db, uid)
    assert user is not None and passwords.verify(user.password_hash, PASSWORD)  # verified account keeps it


@pytest.mark.usefixtures("github_configured")
def test_oauth_link_to_unverified_account_clears_squatters_password(db: Session) -> None:
    uid = make_user(db, email="octo@example.com", verified=False)
    from app.auth.sessions import create_session

    squatter = create_session(db, uid, now=NOW)
    result = oauth_callback(db, FakeGitHub(email="octo@example.com"))
    user = repo.get_by_id(db, uid)
    assert result.user_id == uid
    assert user is not None and user.password_hash is None and user.email_verified
    assert load_user(db, squatter, now=NOW) is None
    assert load_user(db, result.session_token, now=NOW) is not None


@pytest.mark.usefixtures("github_configured")
def test_oauth_existing_identity_wins_over_email(db: Session) -> None:
    first = oauth_callback(db, FakeGitHub(user_id="77", email="one@example.com"))
    make_user(db, email="two@example.com")
    again = oauth_callback(db, FakeGitHub(user_id="77", email="two@example.com"))  # changed email on GitHub
    assert again.user_id == first.user_id and not again.created


@pytest.mark.usefixtures("github_configured")
def test_oauth_requires_verified_email_for_new_accounts(db: Session) -> None:
    with pytest.raises(OAuthError) as exc:
        oauth_callback(db, FakeGitHub(email=None))
    assert exc.value.code == "oauth_email_unverified"


@pytest.mark.usefixtures("github_configured")
def test_oauth_conflict_when_email_already_linked_to_another_github(db: Session) -> None:
    oauth_callback(db, FakeGitHub(user_id="1", email="octo@example.com"))
    with pytest.raises(OAuthError) as exc:
        oauth_callback(db, FakeGitHub(user_id="2", email="octo@example.com"))
    assert exc.value.code == "oauth_account_conflict"


@pytest.mark.usefixtures("github_configured")
def test_oauth_state_is_single_use_and_expires(db: Session) -> None:
    a = oauth.start(db, redirect_to="/", now=NOW)
    b = oauth.start(db, redirect_to="/", now=NOW)
    gh = FakeGitHub()
    oauth.callback(db, code="c", state=a.state, cookie_state=a.state, client=gh, ctx=CTX, now=NOW)
    with pytest.raises(OAuthError) as exc:
        oauth.callback(db, code="c", state=a.state, cookie_state=a.state, client=gh, ctx=CTX, now=NOW)
    assert exc.value.code == "oauth_state_invalid"
    with pytest.raises(OAuthError) as exc:
        oauth.callback(
            db, code="c", state=b.state, cookie_state=b.state, client=gh, ctx=CTX, now=NOW + timedelta(minutes=11)
        )
    assert exc.value.code == "oauth_state_invalid"
    assert len(gh.exchanges) == 1  # GitHub was never called for the rejected states


def test_oauth_start_requires_configuration(db: Session) -> None:
    with pytest.raises(AppError) as exc:
        oauth.start(db, redirect_to="/", now=NOW)
    assert (exc.value.code, exc.value.status) == ("oauth_not_configured", 503)
