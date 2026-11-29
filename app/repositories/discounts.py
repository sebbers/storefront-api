"""Discounts, their product scope and their redemptions. SQL only."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Row, text
from sqlalchemy.orm import Session

from app.db import execute_count


@dataclass(frozen=True)
class Discount:
    id: int
    code: str
    kind: str
    percent_off: int | None
    amount_off_cents: int | None
    starts_at: datetime | None
    ends_at: datetime | None
    max_redemptions: int | None
    redemption_count: int
    per_customer_limit: int | None
    min_subtotal_cents: int
    duration: str
    duration_periods: int | None
    active: bool
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True)
class Redemption:
    id: int
    discount_id: int
    user_id: int
    user_email: str
    order_id: int
    order_number: str
    created_at: datetime


# The columns an admin may write (everything but id, redemption_count and timestamps).
EDITABLE = (
    "code",
    "kind",
    "percent_off",
    "amount_off_cents",
    "starts_at",
    "ends_at",
    "max_redemptions",
    "per_customer_limit",
    "min_subtotal_cents",
    "duration",
    "duration_periods",
    "active",
)

_COLUMNS = """
    id, code::text AS code, kind, percent_off, amount_off_cents, starts_at, ends_at, max_redemptions,
    redemption_count, per_customer_limit, min_subtotal_cents, duration, duration_periods, active,
    created_at, updated_at
"""


def _discount(r: Row[Any]) -> Discount:
    return Discount(
        id=r.id,
        code=r.code,
        kind=r.kind,
        percent_off=r.percent_off,
        amount_off_cents=int(r.amount_off_cents) if r.amount_off_cents is not None else None,
        starts_at=r.starts_at,
        ends_at=r.ends_at,
        max_redemptions=r.max_redemptions,
        redemption_count=r.redemption_count,
        per_customer_limit=r.per_customer_limit,
        min_subtotal_cents=int(r.min_subtotal_cents),
        duration=r.duration,
        duration_periods=r.duration_periods,
        active=r.active,
        created_at=r.created_at,
        updated_at=r.updated_at,
    )


def get(session: Session, discount_id: int) -> Discount | None:
    row = session.execute(text(f"SELECT {_COLUMNS} FROM discounts WHERE id = :id"), {"id": discount_id}).one_or_none()
    return _discount(row) if row is not None else None


def lock(session: Session, discount_id: int) -> Discount | None:
    row = session.execute(
        text(f"SELECT {_COLUMNS} FROM discounts WHERE id = :id FOR UPDATE"), {"id": discount_id}
    ).one_or_none()
    return _discount(row) if row is not None else None


def lock_for_redemption(session: Session, discount_id: int) -> Discount | None:
    """FOR NO KEY UPDATE: serializes redemptions of one discount with each other and with
    claim_slot, but stays compatible with the FOR KEY SHARE that inserting an order with this
    discount_id takes. A $0 checkout inserts the order and redeems in one transaction, so a
    FOR UPDATE here deadlocks two concurrent free checkouts with the same code."""
    row = session.execute(
        text(f"SELECT {_COLUMNS} FROM discounts WHERE id = :id FOR NO KEY UPDATE"), {"id": discount_id}
    ).one_or_none()
    return _discount(row) if row is not None else None


def find_by_code(session: Session, code: str) -> Discount | None:
    """Case-insensitive (the column is citext)."""
    row = session.execute(text(f"SELECT {_COLUMNS} FROM discounts WHERE code = :code"), {"code": code}).one_or_none()
    return _discount(row) if row is not None else None


def code_taken(session: Session, code: str, *, exclude_id: int | None = None) -> bool:
    return (
        session.execute(
            text("SELECT 1 FROM discounts WHERE code = :code AND (CAST(:ex AS bigint) IS NULL OR id <> :ex)"),
            {"code": code, "ex": exclude_id},
        ).first()
        is not None
    )


def insert(session: Session, fields: dict[str, Any], *, now: datetime) -> Discount:
    values = {k: fields[k] for k in EDITABLE}
    row = session.execute(
        text(
            f"""
            INSERT INTO discounts ({", ".join(EDITABLE)}, created_at, updated_at)
            VALUES ({", ".join(f":{k}" for k in EDITABLE)}, :now, :now)
            RETURNING {_COLUMNS}
            """
        ),
        {**values, "now": now},
    ).one()
    return _discount(row)


def update(session: Session, discount_id: int, fields: dict[str, Any], *, now: datetime) -> Discount | None:
    """Write the given editable columns (names come from EDITABLE, values are bound)."""
    names = [k for k in EDITABLE if k in fields]
    assignments = ", ".join([f"{k} = :{k}" for k in names] + ["updated_at = :now"])
    row = session.execute(
        text(f"UPDATE discounts SET {assignments} WHERE id = :id RETURNING {_COLUMNS}"),
        {**{k: fields[k] for k in names}, "now": now, "id": discount_id},
    ).one_or_none()
    return _discount(row) if row is not None else None


def deactivate(session: Session, discount_id: int, *, now: datetime) -> Discount | None:
    row = session.execute(
        text(
            f"UPDATE discounts SET active = false, updated_at = CASE WHEN active THEN :now ELSE updated_at END"
            f" WHERE id = :id RETURNING {_COLUMNS}"
        ),
        {"id": discount_id, "now": now},
    ).one_or_none()
    return _discount(row) if row is not None else None


def is_referenced(session: Session, discount_id: int) -> bool:
    """Used by an order, a subscription or a redemption (rows that must keep pointing at it)."""
    return bool(
        session.execute(
            text(
                """
                SELECT EXISTS (SELECT 1 FROM orders WHERE discount_id = :id)
                    OR EXISTS (SELECT 1 FROM subscriptions WHERE discount_id = :id)
                    OR EXISTS (SELECT 1 FROM discount_redemptions WHERE discount_id = :id)
                """
            ),
            {"id": discount_id},
        ).scalar_one()
    )


def delete(session: Session, discount_id: int) -> bool:
    return execute_count(session, text("DELETE FROM discounts WHERE id = :id"), {"id": discount_id}) == 1


def list_discounts(
    session: Session, *, q: str | None, active: bool | None, after_id: int | None, limit: int
) -> list[Discount]:
    """Newest first, keyset on id."""
    pattern = None
    if q:
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
    rows = session.execute(
        text(
            f"""
            SELECT {_COLUMNS} FROM discounts
             WHERE (CAST(:pattern AS text) IS NULL OR code ILIKE :pattern)
               AND (CAST(:active AS boolean) IS NULL OR active = :active)
               AND (CAST(:after AS bigint) IS NULL OR id < :after)
             ORDER BY id DESC
             LIMIT :limit
            """
        ),
        {"pattern": pattern, "active": active, "after": after_id, "limit": limit},
    ).all()
    return [_discount(r) for r in rows]


# ---------------------------------------------------------------- product scope


def product_ids(session: Session, discount_id: int) -> frozenset[int]:
    rows = session.execute(
        text("SELECT product_id FROM discount_products WHERE discount_id = :id"), {"id": discount_id}
    ).scalars()
    return frozenset(int(r) for r in rows)


def product_ids_for(session: Session, discount_ids: list[int]) -> dict[int, list[int]]:
    if not discount_ids:
        return {}
    rows = session.execute(
        text(
            "SELECT discount_id, product_id FROM discount_products WHERE discount_id = ANY(:ids)"
            " ORDER BY discount_id, product_id"
        ),
        {"ids": discount_ids},
    ).all()
    out: dict[int, list[int]] = {i: [] for i in discount_ids}
    for r in rows:
        out[r.discount_id].append(int(r.product_id))
    return out


def existing_products(session: Session, ids: list[int]) -> set[int]:
    if not ids:
        return set()
    rows = session.execute(text("SELECT id FROM products WHERE id = ANY(:ids)"), {"ids": ids}).scalars()
    return {int(r) for r in rows}


def set_products(session: Session, discount_id: int, ids: list[int]) -> None:
    """Replace the scope. An empty list means the discount applies to every product."""
    session.execute(text("DELETE FROM discount_products WHERE discount_id = :id"), {"id": discount_id})
    if ids:
        session.execute(
            text(
                "INSERT INTO discount_products (discount_id, product_id)"
                " SELECT :id, unnest(CAST(:ids AS bigint[])) ON CONFLICT DO NOTHING"
            ),
            {"id": discount_id, "ids": ids},
        )


# ---------------------------------------------------------------- redemptions


def customer_redemptions(
    session: Session, discount_id: int, user_id: int, *, excluding_order: int | None = None
) -> int:
    """How many times this user has redeemed this discount (optionally not counting one order)."""
    return int(
        session.execute(
            text(
                "SELECT count(*) FROM discount_redemptions WHERE discount_id = :d AND user_id = :u"
                " AND (CAST(:o AS bigint) IS NULL OR order_id <> :o)"
            ),
            {"d": discount_id, "u": user_id, "o": excluding_order},
        ).scalar_one()
    )


# Redemption timestamps come from the order's paid_at, which mark_order_paid set from the Clock
# earlier in the same transaction (record_redemption's contract takes no `now`). now() is only
# a fallback for an order that somehow isn't marked paid yet.
_PAID_AT = "COALESCE((SELECT paid_at FROM orders WHERE id = :o), now())"


def insert_redemption(session: Session, *, discount_id: int, user_id: int, order_id: int) -> bool:
    """False if this order already redeemed this discount. A concurrent insert for the same
    order waits on the unique index until the first transaction ends."""
    inserted = session.execute(
        text(
            f"""
            INSERT INTO discount_redemptions (discount_id, user_id, order_id, created_at)
            VALUES (:d, :u, :o, {_PAID_AT})
            ON CONFLICT (discount_id, order_id) DO NOTHING
            RETURNING id
            """
        ),
        {"d": discount_id, "u": user_id, "o": order_id},
    ).scalar()
    return inserted is not None


def delete_redemption(session: Session, *, discount_id: int, order_id: int) -> None:
    session.execute(
        text("DELETE FROM discount_redemptions WHERE discount_id = :d AND order_id = :o"),
        {"d": discount_id, "o": order_id},
    )


def claim_slot(session: Session, discount_id: int, *, order_id: int) -> bool:
    """The C5 conditional update: take one redemption if the cap allows it. Concurrent callers
    queue on the row lock and re-check the condition against the committed count, so the last
    slot goes to exactly one of them. The CHECK (redemption_count <= max_redemptions) is the
    backstop. updated_at is the paying order's paid_at (the Clock's time, see _PAID_AT)."""
    return (
        execute_count(
            session,
            text(
                f"""
                UPDATE discounts SET redemption_count = redemption_count + 1, updated_at = {_PAID_AT}
                 WHERE id = :id AND (max_redemptions IS NULL OR redemption_count < max_redemptions)
                """
            ),
            {"id": discount_id, "o": order_id},
        )
        == 1
    )


def list_redemptions(session: Session, discount_id: int, *, after_id: int | None, limit: int) -> list[Redemption]:
    rows = session.execute(
        text(
            """
            SELECT r.id, r.discount_id, r.user_id, u.email::text AS user_email, r.order_id,
                   o.number AS order_number, r.created_at
              FROM discount_redemptions r
              JOIN users u ON u.id = r.user_id
              JOIN orders o ON o.id = r.order_id
             WHERE r.discount_id = :d AND (CAST(:after AS bigint) IS NULL OR r.id < :after)
             ORDER BY r.id DESC
             LIMIT :limit
            """
        ),
        {"d": discount_id, "after": after_id, "limit": limit},
    ).all()
    return [
        Redemption(
            id=r.id,
            discount_id=r.discount_id,
            user_id=r.user_id,
            user_email=r.user_email,
            order_id=r.order_id,
            order_number=r.order_number,
            created_at=r.created_at,
        )
        for r in rows
    ]
