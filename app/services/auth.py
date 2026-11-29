"""Account use cases: register, login (with lockout), logout, email verification, password
reset, profile, password and email changes, session management.

Each function owns its transaction and commits where it finishes. Failures that must leave a
trace (a failed login attempt) commit *before* raising, because the request session rolls back
anything left uncommitted.

Security notes worth reading before changing anything here:
- Login answers `invalid_credentials` for both unknown email and wrong password, and spends an
  argon2 verification either way (`verify_or_dummy`), so neither the body nor the timing tells
  an attacker which emails have accounts.
- Lockout counts failures per email (whether or not the account exists, again so it reveals
  nothing). Logins for one email are serialized with a transaction-scoped advisory lock, so
  parallel guesses can't race past the limit.
- Tokens (verify, reset, change email) are stored as SHA-256 hashes and claimed with a single
  conditional UPDATE: single use even under concurrent requests.
- forgot-password always succeeds, whether or not the email exists.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.auth import passwords
from app.auth import sessions as auth_sessions
from app.auth.sessions import create_session, revoke_all_for_user
from app.auth.tokens import hash_token, new_token
from app.config import get_settings
from app.emails import enqueue_email
from app.errors import AppError, Conflict, NotFound
from app.events import emit
from app.repositories import users as repo
from app.repositories.users import SessionRecord, UserRecord

VERIFY_EMAIL_TTL = timedelta(hours=48)
RESET_PASSWORD_TTL = timedelta(hours=1)
CHANGE_EMAIL_TTL = timedelta(hours=24)


@dataclass(frozen=True)
class ClientContext:
    """What the HTTP layer knows about the caller, passed down so services stay HTTP-free."""

    ip: str | None = None
    user_agent: str | None = None
    cart_token: str | None = None  # guest cart cookie, merged into the user's cart on login
    visitor_id: str | None = None  # analytics visitor cookie


@dataclass(frozen=True)
class AuthResult:
    user: UserRecord
    session_token: str


# ---------- errors ----------


def _email_taken() -> AppError:
    return Conflict("email_taken", "An account with this email already exists", field="email")


def _invalid_credentials() -> AppError:
    return AppError("invalid_credentials", "Email or password is incorrect", status=401)


def _token_invalid() -> AppError:
    return AppError("token_invalid", "This link is invalid or has expired", field="token")


def _invalid_password(field: str) -> AppError:
    return AppError("invalid_password", "Password is incorrect", field=field)


# ---------- helpers ----------


def _link(path: str) -> str:
    return get_settings().app_url.rstrip("/") + path


def _issue_token(
    session: Session,
    user: UserRecord,
    *,
    purpose: str,
    ttl: timedelta,
    now: datetime,
    new_email: str | None = None,
) -> tuple[str, int]:
    token, digest = new_token()
    token_id = repo.insert_auth_token(
        session,
        user_id=user.id,
        purpose=purpose,
        token_hash=digest,
        expires_at=now + ttl,
        now=now,
        new_email=new_email,
    )
    return token, token_id


def _send_verification(session: Session, user: UserRecord, *, now: datetime) -> None:
    token, token_id = _issue_token(session, user, purpose="verify_email", ttl=VERIFY_EMAIL_TTL, now=now)
    enqueue_email(
        session,
        to=user.email,
        template="verify_email",
        context={"url": _link(f"/verify-email/{token}"), "name": user.name},
        dedupe_key=f"auth_token:{token_id}",
    )


def send_welcome(session: Session, user: UserRecord) -> None:
    enqueue_email(
        session,
        to=user.email,
        template="welcome",
        context={"url": _link("/account"), "name": user.name},
        dedupe_key=f"welcome:{user.id}",
    )


def start_session(session: Session, user_id: int, ctx: ClientContext, *, now: datetime) -> str:
    """Create a session row and announce the login so other areas (cart merge, analytics) can
    attach guest state to the user. Shared by password login, registration, reset and OAuth.
    Doesn't commit: the caller does, so the event's subscribers share the transaction."""
    token = create_session(session, user_id, now=now, ip=ctx.ip, user_agent=ctx.user_agent)
    emit(session, "user.logged_in", user_id=user_id, cart_token=ctx.cart_token, visitor_id=ctx.visitor_id)
    return token


def _require_user(session: Session, user_id: int) -> UserRecord:
    user = repo.get_by_id(session, user_id)
    if user is None:
        raise NotFound("user")
    return user


# ---------- registration and login ----------


def register(
    session: Session, *, email: str, password: str, name: str, ctx: ClientContext, now: datetime
) -> AuthResult:
    password_hash = passwords.hash_password(password)  # slow on purpose; before touching the DB
    user_id = repo.create_user(session, email=email, password_hash=password_hash, name=name, now=now)
    if user_id is None:
        raise _email_taken()
    user = _require_user(session, user_id)
    _send_verification(session, user, now=now)
    emit(session, "user.registered", user_id=user.id)
    token = start_session(session, user.id, ctx, now=now)
    session.commit()
    return AuthResult(user, token)


def login(session: Session, *, email: str, password: str, ctx: ClientContext, now: datetime) -> AuthResult:
    settings = get_settings()
    # Serialize logins for this email until we commit, so parallel wrong guesses can't all read
    # "4 failures so far" and all get a try.
    repo.lock_login_email(session, email)

    failures = repo.recent_failures(session, email, since=now - timedelta(minutes=settings.login_lockout_minutes))
    if failures >= settings.login_max_failures:
        repo.record_login_attempt(session, email=email, ip=ctx.ip, succeeded=False, now=now)
        session.commit()
        raise AppError(
            "account_locked",
            f"Too many failed attempts. Try again in {settings.login_lockout_minutes} minutes or reset your password.",
            status=429,
        )

    user = repo.get_by_email(session, email)
    ok = passwords.verify_or_dummy(user.password_hash if user else None, password)
    if not ok or user is None:
        repo.record_login_attempt(session, email=email, ip=ctx.ip, succeeded=False, now=now)
        session.commit()
        raise _invalid_credentials()

    repo.record_login_attempt(session, email=email, ip=ctx.ip, succeeded=True, now=now)
    if user.password_hash and passwords.needs_rehash(user.password_hash):
        repo.set_password_hash(session, user.id, passwords.hash_password(password), now=now)
    token = start_session(session, user.id, ctx, now=now)
    session.commit()
    return AuthResult(user, token)


def logout(session: Session, *, session_id: int, now: datetime) -> None:
    auth_sessions.revoke_session(session, session_id, now=now)
    session.commit()


def get_user(session: Session, user_id: int) -> UserRecord:
    return _require_user(session, user_id)


# ---------- email verification ----------


@dataclass(frozen=True)
class VerifyResult:
    status: str  # "verified" | "email_changed"
    email: str


def verify_email(session: Session, *, token: str, now: datetime) -> VerifyResult:
    """One endpoint for both link kinds the frontend's /verify-email/<token> page can receive:
    the registration link and the email-change link (sent to the new address)."""
    claimed = repo.consume_auth_token(
        session, token_hash=hash_token(token), purposes=("verify_email", "change_email"), now=now
    )
    if claimed is None:
        raise _token_invalid()

    if claimed.purpose == "change_email":
        assert claimed.new_email is not None  # CHECK constraint on auth_tokens
        if not repo.change_email(session, claimed.user_id, claimed.new_email, now=now):
            raise _email_taken()  # someone registered it meanwhile; rollback leaves the token unused
        repo.invalidate_auth_tokens(session, claimed.user_id, "change_email", now=now)
        session.commit()
        return VerifyResult("email_changed", claimed.new_email)

    user = _require_user(session, claimed.user_id)
    if repo.mark_email_verified(session, user.id, now=now):
        send_welcome(session, user)
    session.commit()
    return VerifyResult("verified", user.email)


def resend_verification(session: Session, *, user_id: int, now: datetime) -> str:
    user = _require_user(session, user_id)
    if user.email_verified:
        return "already_verified"
    _send_verification(session, user, now=now)
    session.commit()
    return "sent"


# ---------- password reset ----------


def forgot_password(session: Session, *, email: str, now: datetime) -> None:
    """Always returns normally: the response must not reveal whether the email has an account."""
    user = repo.get_by_email(session, email)
    if user is None:
        return
    token, token_id = _issue_token(session, user, purpose="reset_password", ttl=RESET_PASSWORD_TTL, now=now)
    enqueue_email(
        session,
        to=user.email,
        template="reset_password",
        context={"url": _link(f"/reset-password/{token}"), "name": user.name},
        dedupe_key=f"auth_token:{token_id}",
    )
    session.commit()


def reset_password(session: Session, *, token: str, password: str, ctx: ClientContext, now: datetime) -> AuthResult:
    """Set a new password from a reset link. Every existing session is revoked (whoever had the
    old password is signed out) and the browser that used the link gets a fresh session."""
    password_hash = passwords.hash_password(password)
    claimed = repo.consume_auth_token(session, token_hash=hash_token(token), purposes=("reset_password",), now=now)
    if claimed is None:
        raise _token_invalid()
    user_id = claimed.user_id
    repo.set_password_hash(session, user_id, password_hash, now=now)
    repo.invalidate_auth_tokens(session, user_id, "reset_password", now=now)
    repo.mark_email_verified(session, user_id, now=now)  # the link proved they own the address
    revoke_all_for_user(session, user_id, now=now)
    new_session = start_session(session, user_id, ctx, now=now)
    user = _require_user(session, user_id)
    session.commit()
    return AuthResult(user, new_session)


# ---------- account profile ----------


def update_profile(session: Session, *, user_id: int, name: str, now: datetime) -> UserRecord:
    _require_user(session, user_id)
    repo.set_name(session, user_id, name, now=now)
    user = _require_user(session, user_id)
    session.commit()
    return user


def change_password(
    session: Session,
    *,
    user_id: int,
    current_session_id: int,
    current_password: str,
    new_password: str,
    now: datetime,
) -> int:
    """Returns how many other sessions were signed out."""
    user = _require_user(session, user_id)
    if not passwords.verify(user.password_hash, current_password):
        raise _invalid_password("current_password")
    repo.set_password_hash(session, user_id, passwords.hash_password(new_password), now=now)
    repo.invalidate_auth_tokens(session, user_id, "reset_password", now=now)
    revoked = revoke_all_for_user(session, user_id, now=now, except_session_id=current_session_id)
    session.commit()
    return revoked


def request_email_change(session: Session, *, user_id: int, new_email: str, password: str, now: datetime) -> None:
    """Send a confirmation link to the new address. Nothing changes until it's used."""
    user = _require_user(session, user_id)
    if not passwords.verify(user.password_hash, password):
        raise _invalid_password("password")
    if user.email.casefold() == new_email.casefold():
        raise AppError("email_unchanged", "That's already your email address", field="new_email")
    if repo.get_by_email(session, new_email) is not None:
        raise Conflict("email_taken", "An account with this email already exists", field="new_email")
    token, token_id = _issue_token(
        session, user, purpose="change_email", ttl=CHANGE_EMAIL_TTL, now=now, new_email=new_email
    )
    enqueue_email(
        session,
        to=new_email,
        template="change_email",
        context={"url": _link(f"/verify-email/{token}"), "name": user.name, "new_email": new_email},
        dedupe_key=f"auth_token:{token_id}",
    )
    session.commit()


def list_sessions(session: Session, *, user_id: int, now: datetime) -> list[SessionRecord]:
    return repo.list_active_sessions(session, user_id, now=now)


def revoke_session(session: Session, *, user_id: int, session_id: int, now: datetime) -> None:
    if not repo.revoke_user_session(session, user_id, session_id, now=now):
        raise NotFound("session")
    session.commit()
