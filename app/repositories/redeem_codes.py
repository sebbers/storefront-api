"""Single-use redeem codes and the redemption order they turn into. SQL only."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Row, text
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class ClaimedCode:
    id: int
    code: str
    price_id: int
    batch: str
    redeemed_at: datetime


@dataclass(frozen=True)
class CodePrice:
    """What a code grants, with the snapshot fields an order item copies."""

    price_id: int
    product_id: int
    product_name: str
    price_kind: str
    amount_cents: int
    currency: str
    active: bool
    product_status: str
    delivers_license_key: bool
    download_url: str | None


@dataclass(frozen=True)
class RedeemCode:
    id: int
    code: str
    batch: str
    price_id: int
    product_id: int
    product_name: str
    redeemed_by: int | None
    redeemed_by_email: str | None
    redeemed_at: datetime | None
    order_number: str | None
    created_at: datetime


def claim(session: Session, code: str, *, user_id: int, now: datetime) -> ClaimedCode | None:
    """THE claim: one statement. A concurrent claimer of the same code waits on the row lock,
    then re-checks `redeemed_at IS NULL` against the committed row and matches nothing."""
    row = session.execute(
        text(
            """
            UPDATE redeem_codes SET redeemed_by = :user_id, redeemed_at = :now
             WHERE code = :code AND redeemed_at IS NULL
            RETURNING id, code, price_id, batch, redeemed_at
            """
        ),
        {"user_id": user_id, "now": now, "code": code},
    ).one_or_none()
    if row is None:
        return None
    return ClaimedCode(row.id, row.code, row.price_id, row.batch, row.redeemed_at)


def exists(session: Session, code: str) -> bool:
    return session.execute(text("SELECT 1 FROM redeem_codes WHERE code = :code"), {"code": code}).first() is not None


def code_price(session: Session, price_id: int) -> CodePrice | None:
    row = session.execute(
        text(
            """
            SELECT pr.id AS price_id, pr.product_id, p.name AS product_name, pr.kind AS price_kind,
                   pr.amount_cents, pr.currency, pr.active, p.status AS product_status,
                   p.delivers_license_key, p.download_url
              FROM prices pr JOIN products p ON p.id = pr.product_id
             WHERE pr.id = :id
            """
        ),
        {"id": price_id},
    ).one_or_none()
    if row is None:
        return None
    return CodePrice(
        price_id=row.price_id,
        product_id=row.product_id,
        product_name=row.product_name,
        price_kind=row.price_kind,
        amount_cents=int(row.amount_cents),
        currency=row.currency.strip(),
        active=row.active,
        product_status=row.product_status,
        delivers_license_key=bool(row.delivers_license_key),
        download_url=row.download_url,
    )


def lock_subscription_slot(session: Session, user_id: int, product_id: int) -> None:
    """Serialize redemptions that could start a subscription to one product for one user, so
    the has_live_subscription check below can't be passed by two of them at once. Released at
    the end of the transaction."""
    session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"sub:{user_id}:{product_id}"})


def has_live_subscription(session: Session, user_id: int, product_id: int) -> bool:
    """The subscriptions table allows one live subscription per user per product."""
    return (
        session.execute(
            text(
                "SELECT 1 FROM subscriptions WHERE user_id = :u AND product_id = :p"
                " AND status IN ('trialing', 'active', 'past_due')"
            ),
            {"u": user_id, "p": product_id},
        ).first()
        is not None
    )


def insert_redemption_item(session: Session, order_id: int, price: CodePrice) -> int:
    """The order item snapshot of what the code grants: one unit at no charge.

    Deliberate: unit_amount_cents, line_total_cents and the tax columns are 0/NULL because the
    redemption order totals 0 (the code was paid for elsewhere, e.g. by a reseller), so the
    items sum to the order. Revenue/MRR reports and the subscriptions subscriber must read a
    recurring price's renewal amount from prices.amount_cents via price_id, never from this
    item. delivers_license_key and download_url are snapshotted like checkout's items."""
    return int(
        session.execute(
            text(
                """
                INSERT INTO order_items (order_id, product_id, price_id, product_name, price_kind,
                                         unit_amount_cents, quantity, discount_cents, tax_cents,
                                         line_total_cents, delivers_license_key, download_url)
                VALUES (:order_id, :product_id, :price_id, :product_name, :price_kind,
                        0, 1, 0, 0, 0, :license, :download_url)
                RETURNING id
                """
            ),
            {
                "order_id": order_id,
                "product_id": price.product_id,
                "price_id": price.price_id,
                "product_name": price.product_name,
                "price_kind": price.price_kind,
                "license": price.delivers_license_key,
                "download_url": price.download_url,
            },
        ).scalar_one()
    )


def link_order(session: Session, code_id: int, order_id: int) -> None:
    session.execute(text("UPDATE redeem_codes SET order_id = :o WHERE id = :id"), {"o": order_id, "id": code_id})


# ---------------------------------------------------------------- batches (admin)


def lock_batch(session: Session, batch: str) -> None:
    """Serialize batch generation per label, so two admins can't fill one label with two
    different prices. Released at the end of the transaction."""
    session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:b, 0))"), {"b": f"redeem_batch:{batch}"})


def batch_price_ids(session: Session, batch: str) -> list[int]:
    rows = session.execute(
        text("SELECT DISTINCT price_id FROM redeem_codes WHERE batch = :b ORDER BY price_id"), {"b": batch}
    ).scalars()
    return [int(r) for r in rows]


def insert_codes(session: Session, codes: list[str], *, price_id: int, batch: str, now: datetime) -> list[str]:
    """Insert in one statement; a code that already exists is skipped (the caller generates a
    replacement). Returns the codes that were inserted."""
    rows = session.execute(
        text(
            """
            INSERT INTO redeem_codes (code, price_id, batch, created_at)
            SELECT c, :price_id, :batch, :now FROM unnest(CAST(:codes AS text[])) AS c
            ON CONFLICT (code) DO NOTHING
            RETURNING code
            """
        ),
        {"codes": codes, "price_id": price_id, "batch": batch, "now": now},
    ).scalars()
    return list(rows)


_LIST_COLUMNS = """
    rc.id, rc.code, rc.batch, rc.price_id, pr.product_id, p.name AS product_name, rc.redeemed_by,
    u.email::text AS redeemed_by_email, rc.redeemed_at, o.number AS order_number, rc.created_at
"""
_LIST_FROM = """
    FROM redeem_codes rc
    JOIN prices pr ON pr.id = rc.price_id
    JOIN products p ON p.id = pr.product_id
    LEFT JOIN users u ON u.id = rc.redeemed_by
    LEFT JOIN orders o ON o.id = rc.order_id
"""


def _code(r: Row[Any]) -> RedeemCode:
    return RedeemCode(
        id=r.id,
        code=r.code,
        batch=r.batch,
        price_id=r.price_id,
        product_id=r.product_id,
        product_name=r.product_name,
        redeemed_by=r.redeemed_by,
        redeemed_by_email=r.redeemed_by_email,
        redeemed_at=r.redeemed_at,
        order_number=r.order_number,
        created_at=r.created_at,
    )


def list_codes(
    session: Session, *, batch: str | None, redeemed: bool | None, after_id: int | None, limit: int
) -> list[RedeemCode]:
    """Newest first, keyset on id."""
    rows = session.execute(
        text(
            f"""
            SELECT {_LIST_COLUMNS} {_LIST_FROM}
             WHERE (CAST(:batch AS text) IS NULL OR rc.batch = :batch)
               AND (CAST(:redeemed AS boolean) IS NULL OR (rc.redeemed_at IS NOT NULL) = :redeemed)
               AND (CAST(:after AS bigint) IS NULL OR rc.id < :after)
             ORDER BY rc.id DESC
             LIMIT :limit
            """
        ),
        {"batch": batch, "redeemed": redeemed, "after": after_id, "limit": limit},
    ).all()
    return [_code(r) for r in rows]


def batch_codes(session: Session, batch: str) -> list[RedeemCode]:
    """Every code of a batch in creation order (for the CSV export)."""
    rows = session.execute(
        text(f"SELECT {_LIST_COLUMNS} {_LIST_FROM} WHERE rc.batch = :batch ORDER BY rc.id"), {"batch": batch}
    ).all()
    return [_code(r) for r in rows]
