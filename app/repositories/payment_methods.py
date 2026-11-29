"""Saved payment methods (cards confirmed through a SetupIntent or saved during checkout) and
the user's provider customer id. SQL only.

A removed card is soft-deleted (`detached_at`): old subscriptions and payments may still point
at its row. At most one non-detached default per user (partial unique index).
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Row, text
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class PaymentMethod:
    id: int
    user_id: int
    provider: str
    provider_payment_method_id: str
    brand: str
    last4: str | None
    exp_month: int | None
    exp_year: int | None
    is_default: bool
    detached_at: datetime | None
    created_at: datetime


_COLUMNS = (
    "id, user_id, provider, provider_payment_method_id, brand, last4, exp_month, exp_year,"
    " is_default, detached_at, created_at"
)


def _pm(r: Row[Any]) -> PaymentMethod:
    return PaymentMethod(
        id=r.id,
        user_id=r.user_id,
        provider=r.provider,
        provider_payment_method_id=r.provider_payment_method_id,
        brand=r.brand,
        last4=r.last4.strip() if r.last4 else None,
        exp_month=r.exp_month,
        exp_year=r.exp_year,
        is_default=bool(r.is_default),
        detached_at=r.detached_at.astimezone(UTC) if r.detached_at else None,
        created_at=r.created_at.astimezone(UTC),
    )


def list_for_user(session: Session, user_id: int) -> list[PaymentMethod]:
    rows = session.execute(
        text(
            f"SELECT {_COLUMNS} FROM payment_methods WHERE user_id = :uid AND detached_at IS NULL"
            " ORDER BY is_default DESC, created_at DESC, id DESC"
        ),
        {"uid": user_id},
    ).all()
    return [_pm(r) for r in rows]


def get_for_user(
    session: Session, payment_method_id: int, user_id: int, *, for_update: bool = False
) -> PaymentMethod | None:
    """An active (not detached) method that belongs to the user."""
    lock = " FOR UPDATE" if for_update else ""
    row = session.execute(
        text(f"SELECT {_COLUMNS} FROM payment_methods WHERE id = :id AND user_id = :uid AND detached_at IS NULL{lock}"),
        {"id": payment_method_id, "uid": user_id},
    ).one_or_none()
    return _pm(row) if row is not None else None


def get(session: Session, payment_method_id: int) -> PaymentMethod | None:
    row = session.execute(
        text(f"SELECT {_COLUMNS} FROM payment_methods WHERE id = :id"), {"id": payment_method_id}
    ).one_or_none()
    return _pm(row) if row is not None else None


def default_for_user(session: Session, user_id: int) -> PaymentMethod | None:
    row = session.execute(
        text(f"SELECT {_COLUMNS} FROM payment_methods WHERE user_id = :uid AND is_default AND detached_at IS NULL"),
        {"uid": user_id},
    ).one_or_none()
    return _pm(row) if row is not None else None


def by_provider_id(session: Session, provider_payment_method_id: str) -> PaymentMethod | None:
    row = session.execute(
        text(f"SELECT {_COLUMNS} FROM payment_methods WHERE provider_payment_method_id = :pid FOR UPDATE"),
        {"pid": provider_payment_method_id},
    ).one_or_none()
    return _pm(row) if row is not None else None


def lock_user(session: Session, user_id: int) -> None:
    """Serialise changes to one user's set of cards (default flag, removal)."""
    session.execute(text("SELECT id FROM users WHERE id = :id FOR UPDATE"), {"id": user_id})


def insert(
    session: Session,
    *,
    user_id: int,
    provider: str,
    provider_payment_method_id: str,
    brand: str,
    last4: str,
    exp_month: int,
    exp_year: int,
    is_default: bool,
    now: datetime,
) -> PaymentMethod:
    row = session.execute(
        text(
            f"""
            INSERT INTO payment_methods (user_id, provider, provider_payment_method_id, brand, last4,
                                         exp_month, exp_year, is_default, created_at)
            VALUES (:uid, :provider, :pid, :brand, :last4, :exp_month, :exp_year, :default, :now)
            RETURNING {_COLUMNS}
            """
        ),
        {
            "uid": user_id,
            "provider": provider,
            "pid": provider_payment_method_id,
            "brand": brand,
            "last4": last4,
            "exp_month": exp_month,
            "exp_year": exp_year,
            "default": is_default,
            "now": now,
        },
    ).one()
    return _pm(row)


def reattach(
    session: Session, payment_method_id: int, *, brand: str, last4: str, exp_month: int, exp_year: int, is_default: bool
) -> PaymentMethod:
    row = session.execute(
        text(
            f"""
            UPDATE payment_methods
               SET detached_at = NULL, brand = :brand, last4 = :last4, exp_month = :exp_month,
                   exp_year = :exp_year, is_default = :default
             WHERE id = :id
            RETURNING {_COLUMNS}
            """
        ),
        {
            "id": payment_method_id,
            "brand": brand,
            "last4": last4,
            "exp_month": exp_month,
            "exp_year": exp_year,
            "default": is_default,
        },
    ).one()
    return _pm(row)


def set_default(session: Session, user_id: int, payment_method_id: int) -> None:
    """Two statements: the partial unique index is checked row by row, so the old default is
    cleared before the new one is set."""
    session.execute(
        text("UPDATE payment_methods SET is_default = false WHERE user_id = :uid AND is_default AND id <> :id"),
        {"uid": user_id, "id": payment_method_id},
    )
    session.execute(
        text("UPDATE payment_methods SET is_default = true WHERE id = :id AND user_id = :uid AND detached_at IS NULL"),
        {"uid": user_id, "id": payment_method_id},
    )


def detach(session: Session, payment_method_id: int, *, now: datetime) -> None:
    session.execute(
        text("UPDATE payment_methods SET detached_at = :now, is_default = false WHERE id = :id"),
        {"id": payment_method_id, "now": now},
    )


def customer(session: Session, user_id: int) -> tuple[str, str, str | None]:
    """(email, name, provider customer id) for the user."""
    row = session.execute(
        text("SELECT email::text AS email, name, stripe_customer_id FROM users WHERE id = :id"), {"id": user_id}
    ).one()
    return row.email, row.name, row.stripe_customer_id


def set_customer_id(session: Session, user_id: int, customer_id: str) -> str:
    """Store the provider customer id unless one is already set; returns the stored one."""
    session.execute(
        text("UPDATE users SET stripe_customer_id = :c WHERE id = :id AND stripe_customer_id IS NULL"),
        {"c": customer_id, "id": user_id},
    )
    return str(
        session.execute(text("SELECT stripe_customer_id FROM users WHERE id = :id"), {"id": user_id}).scalar_one()
    )
