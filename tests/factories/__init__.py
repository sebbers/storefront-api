"""Core test factories. Tracks add their own modules here (tests/factories/<area>.py)."""

from datetime import UTC, datetime
from itertools import count

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.passwords import hash_password
from app.auth.sessions import SESSION_COOKIE, create_session

_seq = count(1)
PASSWORD = "correct horse battery staple"
_HASH = hash_password(PASSWORD)  # hashing is slow on purpose; do it once


def make_user(
    db: Session,
    *,
    role: str = "customer",
    email: str | None = None,
    name: str = "Test User",
    verified: bool = True,
) -> int:
    n = next(_seq)
    return int(
        db.execute(
            text(
                "INSERT INTO users (email, password_hash, name, role, email_verified_at)"
                " VALUES (:email, :ph, :name, :role, CASE WHEN :verified THEN now() END) RETURNING id"
            ),
            {
                "email": email or f"user{n}@example.com",
                "ph": _HASH,
                "name": name,
                "role": role,
                "verified": verified,
            },
        ).scalar_one()
    )


def login(client: TestClient, db: Session, user_id: int) -> None:
    token = create_session(db, user_id, now=datetime.now(UTC))
    client.cookies.set(SESSION_COOKIE, token)


def make_product(
    db: Session,
    *,
    name: str | None = None,
    status: str = "active",
    license: bool = False,
    amount_cents: int = 4900,
    kind: str = "one_time",
    interval: str | None = None,
    trial_days: int = 0,
) -> tuple[int, int]:
    """Returns (product_id, price_id)."""
    n = next(_seq)
    product_id = int(
        db.execute(
            text(
                "INSERT INTO products (slug, name, status, delivers_license_key) VALUES (:slug, :name, :status, :lic)"
                " RETURNING id"
            ),
            {
                "slug": f"product-{n}",
                "name": name or f"Product {n}",
                "status": status,
                "lic": license,
            },
        ).scalar_one()
    )
    price_id = int(
        db.execute(
            text(
                "INSERT INTO prices (product_id, amount_cents, kind, interval, trial_days)"
                " VALUES (:pid, :amt, :kind, :interval, :trial) RETURNING id"
            ),
            {
                "pid": product_id,
                "amt": amount_cents,
                "kind": kind,
                "interval": interval,
                "trial": trial_days,
            },
        ).scalar_one()
    )
    return product_id, price_id
