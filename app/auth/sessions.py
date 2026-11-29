"""Server-side sessions in Postgres. The cookie holds a random token; the table holds its hash."""

import ipaddress
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.tokens import hash_token, new_token
from app.db import execute_count

SESSION_COOKIE = "sf_session"
SESSION_TTL = timedelta(days=30)


@dataclass(frozen=True)
class CurrentUser:
    id: int
    email: str
    name: str
    role: str
    email_verified: bool
    session_id: int

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


def valid_ip(ip: str | None) -> str | None:
    """Sessions store the IP as inet; anything that isn't an IP address is stored as NULL."""
    if not ip:
        return None
    try:
        return str(ipaddress.ip_address(ip))
    except ValueError:
        return None


def create_session(
    session: Session,
    user_id: int,
    *,
    now: datetime,
    ip: str | None = None,
    user_agent: str | None = None,
) -> str:
    token, digest = new_token()
    session.execute(
        text(
            "INSERT INTO sessions (token_hash, user_id, expires_at, last_seen_at, ip, user_agent)"
            " VALUES (:h, :uid, :exp, :now, CAST(:ip AS inet), :ua)"
        ),
        {
            "h": digest,
            "uid": user_id,
            "exp": now + SESSION_TTL,
            "now": now,
            "ip": ip,
            "ua": (user_agent or "")[:500],
        },
    )
    return token


def load_user(session: Session, token: str, *, now: datetime) -> CurrentUser | None:
    row = session.execute(
        text(
            """
            SELECT s.id AS session_id, u.id, u.email, u.name, u.role, u.email_verified_at IS NOT NULL AS verified
              FROM sessions s JOIN users u ON u.id = s.user_id
             WHERE s.token_hash = :h AND s.revoked_at IS NULL AND s.expires_at > :now
            """
        ),
        {"h": hash_token(token), "now": now},
    ).one_or_none()
    if row is None:
        return None
    # Track activity for the sessions list, at most once a minute per session.
    session.execute(
        text("UPDATE sessions SET last_seen_at = :now WHERE id = :id AND last_seen_at < :stale"),
        {"id": row.session_id, "now": now, "stale": now - timedelta(minutes=1)},
    )
    return CurrentUser(row.id, str(row.email), row.name, row.role, row.verified, row.session_id)


def revoke_session(session: Session, session_id: int, *, now: datetime) -> None:
    session.execute(
        text("UPDATE sessions SET revoked_at = :now WHERE id = :id AND revoked_at IS NULL"),
        {"id": session_id, "now": now},
    )


def revoke_all_for_user(session: Session, user_id: int, *, now: datetime, except_session_id: int | None = None) -> int:
    return execute_count(
        session,
        text(
            "UPDATE sessions SET revoked_at = :now WHERE user_id = :uid AND revoked_at IS NULL"
            " AND (CAST(:keep AS bigint) IS NULL OR id <> :keep)"
        ),
        {"uid": user_id, "now": now, "keep": except_session_id},
    )
