"""License key pool. SQL only.

Claiming uses `FOR UPDATE SKIP LOCKED` (C3): two fulfilments racing for the last key don't
block each other; one locks it, the other skips it and sees the pool as empty. The UNIQUE
constraint on license_keys.order_item_id is the backstop.
"""

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class AssignedKey:
    order_item_id: int
    key: str


def claim_free(session: Session, product_id: int, count: int) -> list[int]:
    """Lock up to `count` free keys for a product and return their ids, oldest first."""
    rows = session.execute(
        text(
            """
            SELECT id FROM license_keys
             WHERE product_id = :pid AND order_item_id IS NULL AND revoked_at IS NULL
             ORDER BY id
             LIMIT :n
             FOR UPDATE SKIP LOCKED
            """
        ),
        {"pid": product_id, "n": count},
    ).scalars()
    return [int(r) for r in rows]


def assign(session: Session, key_id: int, order_item_id: int, *, now: datetime) -> str:
    return str(
        session.execute(
            text(
                "UPDATE license_keys SET order_item_id = :item, assigned_at = :now"
                " WHERE id = :id AND order_item_id IS NULL RETURNING key"
            ),
            {"item": order_item_id, "now": now, "id": key_id},
        ).scalar_one()
    )


def assigned_count(session: Session, order_item_id: int) -> int:
    return int(
        session.execute(
            text("SELECT count(*) FROM license_keys WHERE order_item_id = :item"), {"item": order_item_id}
        ).scalar_one()
    )


def for_order(session: Session, order_id: int, *, include_revoked: bool = False) -> list[AssignedKey]:
    rows = session.execute(
        text(
            """
            SELECT lk.order_item_id, lk.key FROM license_keys lk
              JOIN order_items oi ON oi.id = lk.order_item_id
             WHERE oi.order_id = :oid AND (:include_revoked OR lk.revoked_at IS NULL)
             ORDER BY lk.order_item_id, lk.id
            """
        ),
        {"oid": order_id, "include_revoked": include_revoked},
    ).all()
    return [AssignedKey(r.order_item_id, r.key) for r in rows]


def admin_emails(session: Session) -> list[str]:
    """Who gets the shortage alert."""
    return [
        str(e)
        for e in session.execute(text("SELECT email::text FROM users WHERE role = 'admin' ORDER BY id")).scalars()
    ]
