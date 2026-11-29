"""Refunds of a payment. SQL only.

The rule "non-failed refunds never add up to more than the payment" is enforced by the
service with a row lock on the payment (C4); `remaining_cents` must be read while holding it.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Row, text
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class Refund:
    id: int
    payment_id: int
    amount_cents: int
    reason: str
    status: str
    provider_refund_id: str | None
    failure_message: str | None
    created_by: int | None
    created_at: datetime
    updated_at: datetime


_COLUMNS = (
    "id, payment_id, amount_cents, reason, status, provider_refund_id, failure_message, created_by,"
    " created_at, updated_at"
)


def _refund(r: Row[Any]) -> Refund:
    return Refund(
        id=r.id,
        payment_id=r.payment_id,
        amount_cents=int(r.amount_cents),
        reason=r.reason,
        status=r.status,
        provider_refund_id=r.provider_refund_id,
        failure_message=r.failure_message,
        created_by=r.created_by,
        created_at=r.created_at,
        updated_at=r.updated_at,
    )


def committed_cents(session: Session, payment_id: int) -> int:
    """Pending plus succeeded refunds: money that is, or may be, on its way back."""
    return int(
        session.execute(
            text("SELECT coalesce(sum(amount_cents), 0) FROM refunds WHERE payment_id = :p AND status <> 'failed'"),
            {"p": payment_id},
        ).scalar_one()
    )


def succeeded_cents(session: Session, payment_id: int) -> int:
    return int(
        session.execute(
            text("SELECT coalesce(sum(amount_cents), 0) FROM refunds WHERE payment_id = :p AND status = 'succeeded'"),
            {"p": payment_id},
        ).scalar_one()
    )


def insert(
    session: Session,
    *,
    payment_id: int,
    amount_cents: int,
    reason: str,
    created_by: int | None,
    now: datetime,
    provider_refund_id: str | None = None,
) -> Refund:
    row = session.execute(
        text(
            f"""
            INSERT INTO refunds (payment_id, amount_cents, reason, status, provider_refund_id, created_by,
                                 created_at, updated_at)
            VALUES (:p, :amount, :reason, 'pending', :prid, :by, :now, :now)
            RETURNING {_COLUMNS}
            """
        ),
        {
            "p": payment_id,
            "amount": amount_cents,
            "reason": reason,
            "prid": provider_refund_id,
            "by": created_by,
            "now": now,
        },
    ).one()
    return _refund(row)


def get(session: Session, refund_id: int) -> Refund | None:
    row = session.execute(text(f"SELECT {_COLUMNS} FROM refunds WHERE id = :id"), {"id": refund_id}).one_or_none()
    return _refund(row) if row is not None else None


def lock(session: Session, refund_id: int) -> Refund | None:
    row = session.execute(
        text(f"SELECT {_COLUMNS} FROM refunds WHERE id = :id FOR UPDATE"), {"id": refund_id}
    ).one_or_none()
    return _refund(row) if row is not None else None


def lock_by_provider_id(session: Session, provider_refund_id: str) -> Refund | None:
    row = session.execute(
        text(f"SELECT {_COLUMNS} FROM refunds WHERE provider_refund_id = :prid FOR UPDATE"),
        {"prid": provider_refund_id},
    ).one_or_none()
    return _refund(row) if row is not None else None


def set_result(
    session: Session,
    refund_id: int,
    *,
    status: str,
    provider_refund_id: str | None,
    failure_message: str | None,
    now: datetime,
) -> Refund:
    """Record the provider's answer. A provider id already stored is kept."""
    row = session.execute(
        text(
            f"""
            UPDATE refunds
               SET status = :status,
                   provider_refund_id = coalesce(provider_refund_id, :prid),
                   failure_message = :msg,
                   updated_at = :now
             WHERE id = :id
            RETURNING {_COLUMNS}
            """
        ),
        {"status": status, "prid": provider_refund_id, "msg": failure_message, "now": now, "id": refund_id},
    ).one()
    return _refund(row)


def for_order(session: Session, order_id: int) -> list[Refund]:
    rows = session.execute(
        text(
            f"""
            SELECT {", ".join("r." + c.strip() for c in _COLUMNS.split(","))}
              FROM refunds r JOIN payments p ON p.id = r.payment_id
             WHERE p.order_id = :o
             ORDER BY r.id
            """
        ),
        {"o": order_id},
    ).all()
    return [_refund(r) for r in rows]


def stale_pending(session: Session, *, before: datetime, limit: int) -> list[Refund]:
    """Pending refunds created before `before` that nobody has flagged yet (a flagged one
    carries a failure_message while still pending), oldest first."""
    rows = session.execute(
        text(
            f"""
            SELECT {_COLUMNS} FROM refunds
             WHERE status = 'pending' AND created_at < :before AND failure_message IS NULL
             ORDER BY created_at, id
             LIMIT :limit
            """
        ),
        {"before": before, "limit": limit},
    ).all()
    return [_refund(r) for r in rows]


def set_note(session: Session, refund_id: int, *, note: str, now: datetime) -> Refund:
    """Keep a note on the refund (shown as failure_message) without changing its status: a
    refund flagged for review."""
    row = session.execute(
        text(
            f"""
            UPDATE refunds SET failure_message = :msg, updated_at = :now
             WHERE id = :id
            RETURNING {_COLUMNS}
            """
        ),
        {"msg": note, "now": now, "id": refund_id},
    ).one()
    return _refund(row)
