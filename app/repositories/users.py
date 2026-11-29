"""SQL for the accounts aggregate: users, auth tokens, login attempts, sessions (listing and
per-user revocation; creation lives in app.auth.sessions) and OAuth identities and states.

Every function takes `now` explicitly: the database default `now()` is the transaction start,
which is wrong for tests with a frozen clock and subtly wrong for long transactions.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Row, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import execute_count

# ---------- users ----------


@dataclass(frozen=True)
class UserRecord:
    id: int
    email: str
    name: str
    role: str
    password_hash: str | None
    email_verified_at: datetime | None
    created_at: datetime

    @property
    def email_verified(self) -> bool:
        return self.email_verified_at is not None


_USER_COLUMNS = "id, email, name, role, password_hash, email_verified_at, created_at"


def _user(row: Row[Any]) -> UserRecord:
    r = row._mapping
    return UserRecord(
        id=r["id"],
        email=str(r["email"]),
        name=r["name"],
        role=r["role"],
        password_hash=r["password_hash"],
        email_verified_at=r["email_verified_at"],
        created_at=r["created_at"],
    )


def get_by_id(session: Session, user_id: int) -> UserRecord | None:
    row = session.execute(text(f"SELECT {_USER_COLUMNS} FROM users WHERE id = :id"), {"id": user_id}).one_or_none()
    return _user(row) if row else None


def get_by_email(session: Session, email: str) -> UserRecord | None:
    """Case-insensitive: `email` is citext."""
    row = session.execute(
        text(f"SELECT {_USER_COLUMNS} FROM users WHERE email = :email"), {"email": email}
    ).one_or_none()
    return _user(row) if row else None


def create_user(
    session: Session,
    *,
    email: str,
    password_hash: str | None,
    name: str,
    now: datetime,
    email_verified_at: datetime | None = None,
) -> int | None:
    """Insert a user. Returns None when the email is already taken (including by a concurrent
    insert: the UNIQUE constraint decides, not a prior SELECT)."""
    new_id = session.execute(
        text(
            "INSERT INTO users (email, password_hash, name, email_verified_at, created_at, updated_at)"
            " VALUES (:email, :ph, :name, :verified, :now, :now)"
            " ON CONFLICT (email) DO NOTHING RETURNING id"
        ),
        {"email": email, "ph": password_hash, "name": name, "verified": email_verified_at, "now": now},
    ).scalar()
    return int(new_id) if new_id is not None else None


def set_password_hash(session: Session, user_id: int, password_hash: str | None, *, now: datetime) -> None:
    session.execute(
        text("UPDATE users SET password_hash = :ph, updated_at = :now WHERE id = :id"),
        {"id": user_id, "ph": password_hash, "now": now},
    )


def set_name(session: Session, user_id: int, name: str, *, now: datetime) -> None:
    session.execute(
        text("UPDATE users SET name = :name, updated_at = :now WHERE id = :id"),
        {"id": user_id, "name": name, "now": now},
    )


def mark_email_verified(session: Session, user_id: int, *, now: datetime) -> bool:
    """Set email_verified_at if it isn't set yet. True if this call verified it."""
    return bool(
        execute_count(
            session,
            text(
                "UPDATE users SET email_verified_at = :now, updated_at = :now"
                " WHERE id = :id AND email_verified_at IS NULL"
            ),
            {"id": user_id, "now": now},
        )
    )


def change_email(session: Session, user_id: int, new_email: str, *, now: datetime) -> bool:
    """Switch to a new (verified) address. False if another account took it in the meantime.
    Runs in a savepoint so a unique violation doesn't poison the caller's transaction."""
    try:
        with session.begin_nested():
            session.execute(
                text("UPDATE users SET email = :email, email_verified_at = :now, updated_at = :now WHERE id = :id"),
                {"id": user_id, "email": new_email, "now": now},
            )
    except IntegrityError:
        return False
    return True


# ---------- auth tokens (verify email, reset password, change email) ----------


@dataclass(frozen=True)
class ConsumedToken:
    id: int
    user_id: int
    purpose: str
    new_email: str | None


def insert_auth_token(
    session: Session,
    *,
    user_id: int,
    purpose: str,
    token_hash: bytes,
    expires_at: datetime,
    now: datetime,
    new_email: str | None = None,
) -> int:
    return int(
        session.execute(
            text(
                "INSERT INTO auth_tokens (purpose, token_hash, user_id, new_email, expires_at, created_at)"
                " VALUES (:purpose, :h, :uid, :new_email, :exp, :now) RETURNING id"
            ),
            {
                "purpose": purpose,
                "h": token_hash,
                "uid": user_id,
                "new_email": new_email,
                "exp": expires_at,
                "now": now,
            },
        ).scalar_one()
    )


def consume_auth_token(
    session: Session, *, token_hash: bytes, purposes: tuple[str, ...], now: datetime
) -> ConsumedToken | None:
    """Claim a token in one statement: unused, unexpired and of an accepted purpose. Two
    concurrent requests with the same token can't both get a row back (the second one waits on
    the row lock, then sees used_at set and matches nothing)."""
    row = session.execute(
        text(
            """
            UPDATE auth_tokens SET used_at = :now
             WHERE token_hash = :h AND purpose = ANY(:purposes)
               AND used_at IS NULL AND expires_at > :now
            RETURNING id, user_id, purpose, new_email
            """
        ),
        {"h": token_hash, "purposes": list(purposes), "now": now},
    ).one_or_none()
    if row is None:
        return None
    return ConsumedToken(row.id, row.user_id, row.purpose, str(row.new_email) if row.new_email else None)


def invalidate_all_auth_tokens(session: Session, user_id: int, *, now: datetime) -> int:
    """Burn every outstanding token of every purpose for this user. Called whenever the
    account's credentials or address change hands (password reset or change, email change,
    GitHub proving ownership of an unverified address): a link issued before that moment was
    issued to whoever controlled the account *then*, and must not outlive the change."""
    return execute_count(
        session,
        text("UPDATE auth_tokens SET used_at = :now WHERE user_id = :uid AND used_at IS NULL"),
        {"uid": user_id, "now": now},
    )


# ---------- login attempts ----------


def record_login_attempt(session: Session, *, email: str, ip: str | None, succeeded: bool, now: datetime) -> None:
    session.execute(
        text(
            "INSERT INTO login_attempts (email, ip, succeeded, created_at)"
            " VALUES (:email, CAST(:ip AS inet), :ok, :now)"
        ),
        {"email": email, "ip": ip, "ok": succeeded, "now": now},
    )


def lock_login_email(session: Session, email: str) -> None:
    """Transaction-scoped advisory lock on one email's login attempts. Keyed on the lowercased
    email to match citext equality; released at commit or rollback."""
    session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(lower(:email), 0))"), {"email": email})


def recent_failures(session: Session, email: str, *, since: datetime) -> int:
    """Failed attempts for this email since `since`, not counting any before the latest
    successful login (a success resets the counter). Uses login_attempts_email_idx."""
    return int(
        session.execute(
            text(
                """
                SELECT count(*) FROM login_attempts
                 WHERE email = :email AND NOT succeeded
                   AND created_at > greatest(
                       CAST(:since AS timestamptz),
                       (SELECT max(created_at) FROM login_attempts
                         WHERE email = :email AND succeeded AND created_at > :since))
                """
            ),
            {"email": email, "since": since},
        ).scalar_one()
    )


# ---------- sessions ----------


@dataclass(frozen=True)
class SessionRecord:
    id: int
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    ip: str | None
    user_agent: str | None


def list_active_sessions(session: Session, user_id: int, *, now: datetime) -> list[SessionRecord]:
    rows = session.execute(
        text(
            """
            SELECT id, created_at, last_seen_at, expires_at, host(ip) AS ip, user_agent
              FROM sessions
             WHERE user_id = :uid AND revoked_at IS NULL AND expires_at > :now
             ORDER BY last_seen_at DESC, id DESC
            """
        ),
        {"uid": user_id, "now": now},
    ).all()
    return [SessionRecord(r.id, r.created_at, r.last_seen_at, r.expires_at, r.ip, r.user_agent) for r in rows]


def revoke_user_session(session: Session, user_id: int, session_id: int, *, now: datetime) -> bool:
    """Revoke one of this user's sessions. Scoped by user_id, so an id belonging to someone
    else matches nothing (no IDOR)."""
    return bool(
        execute_count(
            session,
            text(
                "UPDATE sessions SET revoked_at = :now"
                " WHERE id = :id AND user_id = :uid AND revoked_at IS NULL AND expires_at > :now"
            ),
            {"id": session_id, "uid": user_id, "now": now},
        )
    )


# ---------- OAuth ----------


def insert_oauth_state(
    session: Session,
    *,
    state_hash: bytes,
    provider: str,
    code_verifier: str,
    redirect_to: str,
    expires_at: datetime,
    now: datetime,
) -> None:
    session.execute(
        text(
            "INSERT INTO oauth_states (state_hash, provider, code_verifier, redirect_to, expires_at, created_at)"
            " VALUES (:h, :provider, :verifier, :redirect_to, :exp, :now)"
        ),
        {
            "h": state_hash,
            "provider": provider,
            "verifier": code_verifier,
            "redirect_to": redirect_to,
            "exp": expires_at,
            "now": now,
        },
    )


@dataclass(frozen=True)
class OAuthState:
    code_verifier: str
    redirect_to: str


def consume_oauth_state(session: Session, *, state_hash: bytes, provider: str, now: datetime) -> OAuthState | None:
    """Delete-and-return: a state works once, and only before it expires."""
    row = session.execute(
        text(
            "DELETE FROM oauth_states WHERE state_hash = :h AND provider = :provider"
            " RETURNING code_verifier, redirect_to, expires_at"
        ),
        {"h": state_hash, "provider": provider},
    ).one_or_none()
    if row is None or row.expires_at <= now:
        return None
    return OAuthState(row.code_verifier, row.redirect_to)


def delete_expired_oauth_states(session: Session, *, now: datetime) -> int:
    return execute_count(session, text("DELETE FROM oauth_states WHERE expires_at <= :now"), {"now": now})


def get_oauth_identity_user(session: Session, provider: str, provider_user_id: str) -> int | None:
    uid = session.execute(
        text("SELECT user_id FROM oauth_identities WHERE provider = :p AND provider_user_id = :pid"),
        {"p": provider, "pid": provider_user_id},
    ).scalar()
    return int(uid) if uid is not None else None


def user_has_identity(session: Session, user_id: int, provider: str) -> bool:
    return (
        session.execute(
            text("SELECT 1 FROM oauth_identities WHERE user_id = :uid AND provider = :p"),
            {"uid": user_id, "p": provider},
        ).scalar()
        is not None
    )


def insert_oauth_identity(
    session: Session, *, user_id: int, provider: str, provider_user_id: str, email: str | None, now: datetime
) -> bool:
    """False if this provider account is already linked (to anyone) or the user already has an
    identity for this provider."""
    new_id = session.execute(
        text(
            "INSERT INTO oauth_identities (user_id, provider, provider_user_id, email, created_at)"
            " VALUES (:uid, :p, :pid, :email, :now) ON CONFLICT DO NOTHING RETURNING id"
        ),
        {"uid": user_id, "p": provider, "pid": provider_user_id, "email": email, "now": now},
    ).scalar()
    return new_id is not None


def update_oauth_identity_email(session: Session, provider: str, provider_user_id: str, email: str | None) -> None:
    session.execute(
        text("UPDATE oauth_identities SET email = :email WHERE provider = :p AND provider_user_id = :pid"),
        {"p": provider, "pid": provider_user_id, "email": email},
    )
