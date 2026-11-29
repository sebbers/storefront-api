"""Token invalidation across flows, lockout that can't be held open, and forgot-password timing.

Each test here pins one finding from the auth review: it fails on the code before the fix.
"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.sessions import create_session, load_user
from app.errors import AppError
from app.repositories import users as repo
from app.services import auth, oauth
from app.services.auth import ClientContext
from tests.factories import PASSWORD, make_user
from tests.factories.auth import FakeGitHub, emails_to, last_token

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
CTX = ClientContext(ip="203.0.113.7", user_agent="pytest")
SQUAT = "attacker chosen password"


def assert_token_invalid(db: Session, token: str, *, now: datetime = NOW) -> None:
    with pytest.raises(AppError) as exc:
        auth.verify_email(db, token=token, now=now)
    assert (exc.value.code, exc.value.status) == ("token_invalid", 400)


def squat_and_redirect(db: Session) -> tuple[int, str]:
    """The pre-account-takeover setup: an attacker registers the victim's address (it stays
    unverified) and points an email change at their own inbox. Returns (user id, held token)."""
    result = auth.register(db, email="victim@example.com", password=SQUAT, name="", ctx=CTX, now=NOW)
    auth.request_email_change(db, user_id=result.user.id, new_email="attacker@example.net", password=SQUAT, now=NOW)
    return result.user.id, last_token(db, "attacker@example.net", "change_email")


def outstanding_tokens(db: Session, user_id: int) -> list[str]:
    rows = db.execute(
        text("SELECT purpose FROM auth_tokens WHERE user_id = :u AND used_at IS NULL ORDER BY id"), {"u": user_id}
    )
    return list(rows.scalars())


# ---------- finding: change_email token survives a takeback ----------


def test_change_email_token_dies_when_owner_resets_password(db: Session) -> None:
    uid, held = squat_and_redirect(db)
    auth.forgot_password(db, email="victim@example.com", now=NOW + timedelta(minutes=5))
    reset = last_token(db, "victim@example.com", "reset_password")
    auth.reset_password(db, token=reset, password="the owner's password", ctx=CTX, now=NOW + timedelta(minutes=6))

    assert_token_invalid(db, held, now=NOW + timedelta(minutes=7))
    user = repo.get_by_id(db, uid)
    assert user is not None and user.email == "victim@example.com"


def test_change_email_token_dies_when_password_is_changed(db: Session) -> None:
    """The stolen-password variant: the thief requests an email change, the owner notices and
    changes the password; the pending link must be dead."""
    uid = make_user(db, email="bo@example.com")
    auth.request_email_change(db, user_id=uid, new_email="thief@example.net", password=PASSWORD, now=NOW)
    held = last_token(db, "thief@example.net", "change_email")
    auth.change_password(
        db, user_id=uid, current_session_id=0, current_password=PASSWORD, new_password="a fresh password", now=NOW
    )
    assert_token_invalid(db, held)
    assert repo.get_by_id(db, uid).email == "bo@example.com"  # type: ignore[union-attr]


def test_change_email_token_dies_when_github_claims_unverified_account(
    db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "github_client_id", "cid")
    monkeypatch.setattr(get_settings(), "github_client_secret", "secret")
    uid, held = squat_and_redirect(db)
    started = oauth.start(db, redirect_to="/", now=NOW)
    result = oauth.callback(
        db,
        code="c",
        state=started.state,
        cookie_state=started.state,
        client=FakeGitHub(email="victim@example.com"),
        ctx=CTX,
        now=NOW,
    )
    assert result.user_id == uid and result.linked
    assert outstanding_tokens(db, uid) == []
    assert_token_invalid(db, held)
    user = repo.get_by_id(db, uid)
    assert user is not None and user.email == "victim@example.com" and user.password_hash is None


def test_reset_password_burns_tokens_of_every_purpose(db: Session) -> None:
    uid, _ = squat_and_redirect(db)
    assert outstanding_tokens(db, uid) == ["verify_email", "change_email"]
    auth.forgot_password(db, email="victim@example.com", now=NOW)
    auth.reset_password(
        db, token=last_token(db, "victim@example.com", "reset_password"), password="owner pass!!", ctx=CTX, now=NOW
    )
    assert outstanding_tokens(db, uid) == []


# ---------- finding: an applied email change leaves old-inbox links alive ----------


def test_applied_email_change_burns_reset_and_verify_links(db: Session) -> None:
    uid = make_user(db, email="old@example.com", verified=False)
    auth.resend_verification(db, user_id=uid, now=NOW)
    old_verify = last_token(db, "old@example.com", "verify_email")
    auth.forgot_password(db, email="old@example.com", now=NOW)
    old_reset = last_token(db, "old@example.com", "reset_password")
    auth.request_email_change(db, user_id=uid, new_email="new@example.com", password=PASSWORD, now=NOW)
    first = last_token(db, "new@example.com", "change_email")
    auth.request_email_change(db, user_id=uid, new_email="other@example.com", password=PASSWORD, now=NOW)
    second = last_token(db, "other@example.com", "change_email")

    assert auth.verify_email(db, token=first, now=NOW).status == "email_changed"

    with pytest.raises(AppError) as exc:  # whoever reads the old inbox can't take it back
        auth.reset_password(db, token=old_reset, password="from the old inbox", ctx=CTX, now=NOW)
    assert exc.value.code == "token_invalid"
    assert_token_invalid(db, old_verify)
    assert_token_invalid(db, second)
    assert outstanding_tokens(db, uid) == []


def test_applied_email_change_revokes_other_sessions_but_keeps_callers(db: Session) -> None:
    uid = make_user(db, email="bo@example.com")
    mine = create_session(db, uid, now=NOW)
    elsewhere = create_session(db, uid, now=NOW)
    current = load_user(db, mine, now=NOW)
    assert current is not None
    auth.request_email_change(db, user_id=uid, new_email="bo.new@example.com", password=PASSWORD, now=NOW)
    auth.verify_email(
        db,
        token=last_token(db, "bo.new@example.com", "change_email"),
        now=NOW,
        current_user_id=uid,
        current_session_id=current.session_id,
    )
    assert load_user(db, mine, now=NOW) is not None
    assert load_user(db, elsewhere, now=NOW) is None


def test_applied_email_change_keeps_no_session_for_a_different_signed_in_user(db: Session) -> None:
    """The link may be opened in a browser signed in as someone else: their session id must not
    shield one of the changed account's sessions."""
    uid = make_user(db, email="bo@example.com")
    victim_session = create_session(db, uid, now=NOW)
    other = make_user(db)
    other_session = load_user(db, create_session(db, other, now=NOW), now=NOW)
    assert other_session is not None
    auth.request_email_change(db, user_id=uid, new_email="bo.new@example.com", password=PASSWORD, now=NOW)
    auth.verify_email(
        db,
        token=last_token(db, "bo.new@example.com", "change_email"),
        now=NOW,
        current_user_id=other,
        current_session_id=other_session.session_id,
    )
    assert load_user(db, victim_session, now=NOW) is None


def test_applied_email_change_notifies_old_address(db: Session) -> None:
    uid = make_user(db, email="bo@example.com", name="Bo")
    auth.request_email_change(db, user_id=uid, new_email="bo.new@example.com", password=PASSWORD, now=NOW)
    assert emails_to(db, "bo@example.com") == []  # nothing before the change applies
    auth.verify_email(db, token=last_token(db, "bo.new@example.com", "change_email"), now=NOW)
    [notice] = emails_to(db, "bo@example.com", "change_email")
    assert notice["context"]["notice"] is True
    assert (notice["context"]["old_email"], notice["context"]["new_email"]) == ("bo@example.com", "bo.new@example.com")


def test_failed_email_change_burns_nothing(db: Session) -> None:
    """If the new address was taken meanwhile, the change rolls back, and so must the burns."""
    uid = make_user(db, email="bo@example.com")
    other = create_session(db, uid, now=NOW)
    auth.request_email_change(db, user_id=uid, new_email="race@example.com", password=PASSWORD, now=NOW)
    token = last_token(db, "race@example.com", "change_email")
    make_user(db, email="race@example.com")
    with pytest.raises(AppError) as exc:
        auth.verify_email(db, token=token, now=NOW)
    assert exc.value.code == "email_taken"
    db.rollback()  # what the request session does with an error
    assert load_user(db, other, now=NOW) is not None


# ---------- finding: attempts while locked kept the lockout sliding ----------


def test_lockout_lifts_on_time_despite_attempts_while_locked(db: Session) -> None:
    make_user(db, email="bo@example.com")
    for _ in range(5):
        with pytest.raises(AppError):
            auth.login(db, email="bo@example.com", password="wrong", ctx=CTX, now=NOW)
    # The attacker keeps poking, once a minute, for the whole window.
    for minute in range(1, 15):
        with pytest.raises(AppError) as exc:
            auth.login(db, email="bo@example.com", password="wrong", ctx=CTX, now=NOW + timedelta(minutes=minute))
        assert exc.value.code == "account_locked"
    # The owner gets in exactly when the window after the 5th real failure ends.
    at_unlock = NOW + timedelta(minutes=15)
    assert auth.login(db, email="bo@example.com", password=PASSWORD, ctx=CTX, now=at_unlock).user.email == (
        "bo@example.com"
    )
    audited = db.execute(text("SELECT count(*) FROM audit_log WHERE action = 'auth.login_locked'")).scalar_one()
    assert audited == 14


def test_fresh_real_failures_after_unlock_lock_again(db: Session) -> None:
    """The fix must not weaken the lock itself: 5 new real failures after it lifts re-lock."""
    make_user(db, email="bo@example.com")
    later = NOW + timedelta(minutes=15)
    for when in (NOW, later):
        for _ in range(5):
            with pytest.raises(AppError) as exc:
                auth.login(db, email="bo@example.com", password="wrong", ctx=CTX, now=when)
            assert exc.value.code == "invalid_credentials"
        with pytest.raises(AppError) as exc:
            auth.login(db, email="bo@example.com", password=PASSWORD, ctx=CTX, now=when)
        assert exc.value.code == "account_locked"


# ---------- finding: forgot-password timing ----------


class PaddingSpy:
    """Replaces auth._monotonic / _sleep: time stands still, sleeps are recorded."""

    def __init__(self) -> None:
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return 100.0

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)


@pytest.mark.parametrize("email", ["bo@example.com", "nobody@example.com"])
def test_forgot_password_commits_and_pads_on_both_paths(
    db: Session, monkeypatch: pytest.MonkeyPatch, email: str
) -> None:
    make_user(db, email="bo@example.com")
    spy = PaddingSpy()
    monkeypatch.setattr(auth, "_monotonic", spy.monotonic)
    monkeypatch.setattr(auth, "_sleep", spy.sleep)
    commits: list[int] = []
    real_commit = db.commit

    def counting_commit() -> None:
        commits.append(1)
        real_commit()

    monkeypatch.setattr(db, "commit", counting_commit)
    auth.forgot_password(db, email=email, now=NOW)
    assert commits == [1]
    assert spy.sleeps == [auth.FORGOT_PASSWORD_MIN_SECONDS]


def test_forgot_password_takes_at_least_the_floor(db: Session) -> None:
    import time

    started = time.monotonic()
    auth.forgot_password(db, email="nobody@example.com", now=NOW)
    assert time.monotonic() - started >= auth.FORGOT_PASSWORD_MIN_SECONDS
