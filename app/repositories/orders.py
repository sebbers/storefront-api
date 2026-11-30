"""Orders and order items. SQL only.

Order items are snapshots (C9): product name, unit amount, quantity, discount, tax, line
total, whether the product delivers a license key and its download URL are copied at checkout
and never recomputed from the catalog.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Row, text
from sqlalchemy.orm import Session

from app.db import execute_count
from app.domain.pricing import LineTotal, OrderTotals


@dataclass(frozen=True)
class Order:
    id: int
    number: str
    user_id: int
    kind: str
    status: str
    currency: str
    subtotal_cents: int
    discount_cents: int
    tax_cents: int
    total_cents: int
    discount_id: int | None
    cart_id: int | None
    billing_address: dict[str, Any] | None
    paid_at: datetime | None
    created_at: datetime


@dataclass(frozen=True)
class OrderItem:
    id: int
    order_id: int
    product_id: int
    price_id: int | None
    product_name: str
    price_kind: str
    unit_amount_cents: int
    quantity: int
    discount_cents: int
    tax_cents: int
    tax_rate_bps: int | None
    line_total_cents: int
    delivers_license_key: bool
    download_url: str | None


@dataclass(frozen=True)
class OrderSummary:
    id: int
    number: str
    status: str
    currency: str
    total_cents: int
    item_count: int
    created_at: datetime
    paid_at: datetime | None


@dataclass(frozen=True)
class Contact:
    email: str
    name: str
    stripe_customer_id: str | None


_ORDER_COLUMNS = """
    id, number, user_id, kind, status, currency, subtotal_cents, discount_cents, tax_cents,
    total_cents, discount_id, cart_id, billing_address, paid_at, created_at
"""


def _order(r: Row[Any]) -> Order:
    return Order(
        id=r.id,
        number=r.number,
        user_id=r.user_id,
        kind=r.kind,
        status=r.status,
        currency=r.currency,
        subtotal_cents=int(r.subtotal_cents),
        discount_cents=int(r.discount_cents),
        tax_cents=int(r.tax_cents),
        total_cents=int(r.total_cents),
        discount_id=r.discount_id,
        cart_id=r.cart_id,
        billing_address=r.billing_address,
        paid_at=r.paid_at,
        created_at=r.created_at,
    )


def insert_order(
    session: Session,
    *,
    user_id: int,
    kind: str,
    totals: OrderTotals,
    cart_id: int | None,
    discount_id: int | None,
    billing_address: dict[str, Any] | None,
    tax_detail: dict[str, Any] | None,
) -> Order:
    row = session.execute(
        text(
            f"""
            INSERT INTO orders (user_id, kind, currency, subtotal_cents, discount_cents, tax_cents,
                                total_cents, discount_id, cart_id, billing_address, tax_detail)
            VALUES (:user_id, :kind, :currency, :subtotal, :discount, :tax, :total, :discount_id,
                    :cart_id, CAST(:address AS jsonb), CAST(:tax_detail AS jsonb))
            RETURNING {_ORDER_COLUMNS}
            """
        ),
        {
            "user_id": user_id,
            "kind": kind,
            "currency": totals.currency,
            "subtotal": totals.subtotal_cents,
            "discount": totals.discount_cents,
            "tax": totals.tax_cents,
            "total": totals.total_cents,
            "discount_id": discount_id,
            "cart_id": cart_id,
            "address": json.dumps(billing_address) if billing_address is not None else None,
            "tax_detail": json.dumps(tax_detail, default=str) if tax_detail is not None else None,
        },
    ).one()
    return _order(row)


def insert_item(
    session: Session,
    order_id: int,
    line: LineTotal,
    *,
    tax_jurisdiction: str | None,
    delivers_license_key: bool = False,
    download_url: str | None = None,
) -> int:
    """Insert one item snapshot. `delivers_license_key` and `download_url` are copied from the
    product at checkout (C9): editing the product later never changes what this order delivers."""
    return int(
        session.execute(
            text(
                """
                INSERT INTO order_items (order_id, product_id, price_id, product_name, price_kind,
                                         unit_amount_cents, quantity, discount_cents, tax_cents,
                                         tax_rate_bps, tax_jurisdiction, line_total_cents,
                                         delivers_license_key, download_url)
                VALUES (:order_id, :product_id, :price_id, :product_name, :price_kind, :unit, :qty,
                        :discount, :tax, :rate, :jurisdiction, :line_total, :delivers, :download_url)
                RETURNING id
                """
            ),
            {
                "order_id": order_id,
                "product_id": line.product_id,
                "price_id": line.price_id,
                "product_name": line.product_name,
                "price_kind": line.price_kind,
                "unit": line.unit_amount_cents,
                "qty": line.quantity,
                "discount": line.discount_cents,
                "tax": line.tax_cents,
                "rate": line.tax_rate_bps,
                "jurisdiction": tax_jurisdiction,
                "line_total": line.line_total_cents,
                "delivers": delivers_license_key,
                "download_url": download_url,
            },
        ).scalar_one()
    )


def get(session: Session, order_id: int) -> Order | None:
    row = session.execute(text(f"SELECT {_ORDER_COLUMNS} FROM orders WHERE id = :id"), {"id": order_id}).one_or_none()
    return _order(row) if row is not None else None


def lock(session: Session, order_id: int) -> Order | None:
    row = session.execute(
        text(f"SELECT {_ORDER_COLUMNS} FROM orders WHERE id = :id FOR UPDATE"), {"id": order_id}
    ).one_or_none()
    return _order(row) if row is not None else None


def find_for_user(session: Session, number: str, user_id: int) -> Order | None:
    row = session.execute(
        text(f"SELECT {_ORDER_COLUMNS} FROM orders WHERE number = :n AND user_id = :uid"),
        {"n": number, "uid": user_id},
    ).one_or_none()
    return _order(row) if row is not None else None


def set_status(session: Session, order_id: int, status: str, *, paid_at: datetime | None, now: datetime) -> None:
    session.execute(
        text("UPDATE orders SET status = :status, paid_at = :paid_at, updated_at = :now WHERE id = :id"),
        {"status": status, "paid_at": paid_at, "now": now, "id": order_id},
    )


def items(session: Session, order_id: int) -> list[OrderItem]:
    rows = session.execute(
        text(
            """
            SELECT oi.id, oi.order_id, oi.product_id, oi.price_id, oi.product_name, oi.price_kind,
                   oi.unit_amount_cents, oi.quantity, oi.discount_cents, oi.tax_cents, oi.tax_rate_bps,
                   oi.line_total_cents, oi.delivers_license_key, oi.download_url
              FROM order_items oi
             WHERE oi.order_id = :id
             ORDER BY oi.id
            """
        ),
        {"id": order_id},
    ).all()
    return [
        OrderItem(
            id=r.id,
            order_id=r.order_id,
            product_id=r.product_id,
            price_id=r.price_id,
            product_name=r.product_name,
            price_kind=r.price_kind,
            unit_amount_cents=int(r.unit_amount_cents),
            quantity=r.quantity,
            discount_cents=int(r.discount_cents),
            tax_cents=int(r.tax_cents),
            tax_rate_bps=r.tax_rate_bps,
            line_total_cents=int(r.line_total_cents),
            delivers_license_key=bool(r.delivers_license_key),
            download_url=r.download_url,
        )
        for r in rows
    ]


def has_recurring_items(session: Session, order_id: int) -> bool:
    return bool(
        session.execute(
            text("SELECT EXISTS (SELECT 1 FROM order_items WHERE order_id = :id AND price_kind = 'recurring')"),
            {"id": order_id},
        ).scalar_one()
    )


def list_for_user(
    session: Session, user_id: int, *, limit: int, after: tuple[datetime, int] | None
) -> list[OrderSummary]:
    """Newest first, keyset on (created_at, id): page N costs the same as page 1."""
    rows = session.execute(
        text(
            """
            SELECT o.id, o.number, o.status, o.currency, o.total_cents, o.created_at, o.paid_at,
                   (SELECT coalesce(sum(quantity), 0) FROM order_items WHERE order_id = o.id) AS item_count
              FROM orders o
             WHERE o.user_id = :uid
               AND (CAST(:after_ts AS timestamptz) IS NULL OR (o.created_at, o.id) < (:after_ts, :after_id))
             ORDER BY o.created_at DESC, o.id DESC
             LIMIT :limit
            """
        ),
        {
            "uid": user_id,
            "after_ts": after[0] if after else None,
            "after_id": after[1] if after else None,
            "limit": limit,
        },
    ).all()
    return [
        OrderSummary(
            id=r.id,
            number=r.number,
            status=r.status,
            currency=r.currency,
            total_cents=int(r.total_cents),
            item_count=int(r.item_count),
            created_at=r.created_at,
            paid_at=r.paid_at,
        )
        for r in rows
    ]


def contact(session: Session, user_id: int) -> Contact:
    row = session.execute(
        text("SELECT email::text AS email, name, stripe_customer_id FROM users WHERE id = :id"),
        {"id": user_id},
    ).one()
    return Contact(row.email, row.name, row.stripe_customer_id)


def abandoned_setup_orders(
    session: Session, *, before: datetime, limit: int, after_id: int = 0, skip_review_reason: str | None = None
) -> list[int]:
    """Pending $0 checkout orders (free trials waiting for their SetupIntent) created before
    `before`, with no payment: the card was never collected. Keyset-paged by id (`after_id`:
    the last id of the previous page), so rows a run has to skip don't hide the ones after.
    Orders already flagged order.needs_review with reason `skip_review_reason` are left out."""
    rows = session.execute(
        text(
            """
            SELECT o.id FROM orders o
             WHERE o.status = 'pending' AND o.kind = 'checkout' AND o.total_cents = 0
               AND o.created_at < :before
               AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.order_id = o.id)
               AND NOT EXISTS (
                   SELECT 1 FROM audit_log a
                    WHERE a.entity_type = 'order' AND a.entity_id = o.id
                      AND a.action = 'order.needs_review' AND a.after->>'reason' = :skip_reason
               )
               AND o.id > :after_id
             ORDER BY o.id
             LIMIT :limit
            """
        ),
        {"before": before, "limit": limit, "after_id": after_id, "skip_reason": skip_review_reason},
    ).scalars()
    return [int(r) for r in rows]


def flagged_for_review(session: Session, order_id: int, *, reason: str) -> bool:
    """Whether the order already has an order.needs_review audit row with this reason."""
    return bool(
        session.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM audit_log WHERE entity_type = 'order' AND entity_id = :id"
                " AND action = 'order.needs_review' AND after->>'reason' = :reason)"
            ),
            {"id": order_id, "reason": reason},
        ).scalar_one()
    )


def set_setup_intent(session: Session, order_id: int, setup_intent_id: str) -> None:
    """Remember a free-trial checkout's SetupIntent (so expiring the order can cancel it)."""
    session.execute(
        text("UPDATE orders SET setup_intent_id = :sid WHERE id = :id AND setup_intent_id IS NULL"),
        {"sid": setup_intent_id, "id": order_id},
    )


def setup_intent_id(session: Session, order_id: int) -> str | None:
    value = session.execute(text("SELECT setup_intent_id FROM orders WHERE id = :id"), {"id": order_id}).scalar()
    return str(value) if value is not None else None


# --- usage invoice collection ----------------------------------------------------------------
# The retry schedule of an open usage invoice lives on the invoice (columns from migration
# 0011). Invoices are the usage track's aggregate; these are the collection columns only, read
# and written by app/services/invoicing.py's charge path.


@dataclass(frozen=True)
class InvoiceCollection:
    invoice_id: int
    status: str
    retry_count: int
    next_retry_at: datetime | None
    first_failed_at: datetime | None


def lock_invoice_collection(session: Session, invoice_id: int) -> InvoiceCollection | None:
    row = session.execute(
        text("SELECT id, status, retry_count, next_retry_at, first_failed_at FROM invoices WHERE id = :id FOR UPDATE"),
        {"id": invoice_id},
    ).one_or_none()
    if row is None:
        return None
    return _collection(row)


def _utc(value: datetime | None) -> datetime | None:
    # Retry dates are whole days after the first failure, in UTC: not the connection's zone,
    # where adding days across a DST change would move the hour.
    return value.astimezone(UTC) if value is not None else None


def _collection(r: Row[Any]) -> InvoiceCollection:
    return InvoiceCollection(int(r.id), r.status, int(r.retry_count), _utc(r.next_retry_at), _utc(r.first_failed_at))


def invoice_collections(session: Session, invoice_ids: list[int]) -> dict[int, InvoiceCollection]:
    if not invoice_ids:
        return {}
    rows = session.execute(
        text("SELECT id, status, retry_count, next_retry_at, first_failed_at FROM invoices WHERE id = ANY(:ids)"),
        {"ids": invoice_ids},
    ).all()
    return {int(r.id): _collection(r) for r in rows}


def set_invoice_retry(
    session: Session,
    invoice_id: int,
    *,
    retry_count: int,
    next_retry_at: datetime | None,
    first_failed_at: datetime | None,
) -> None:
    session.execute(
        text(
            "UPDATE invoices SET retry_count = :count, next_retry_at = :next, first_failed_at = :first WHERE id = :id"
        ),
        {"id": invoice_id, "count": retry_count, "next": next_retry_at, "first": first_failed_at},
    )


def mark_invoice_uncollectible(session: Session, invoice_id: int) -> bool:
    return (
        execute_count(
            session,
            text(
                "UPDATE invoices SET status = 'uncollectible', next_retry_at = NULL WHERE id = :id AND status = 'open'"
            ),
            {"id": invoice_id},
        )
        == 1
    )


def clear_invoice_retry(session: Session, invoice_id: int) -> None:
    session.execute(text("UPDATE invoices SET next_retry_at = NULL WHERE id = :id"), {"id": invoice_id})


@dataclass(frozen=True)
class DueInvoice:
    invoice_id: int
    retry_count: int
    next_retry_at: datetime


def invoices_due_for_retry(
    session: Session, *, now: datetime, limit: int, skip_review_reason: str | None = None
) -> list[DueInvoice]:
    """Open invoices whose next automatic retry is due (index invoices_retry_idx). A retry
    already flagged invoice.needs_review with reason `skip_review_reason` (for this same
    retry_count and next_retry_at) is left out, so it doesn't take a batch slot for good."""
    rows = session.execute(
        text(
            """
            SELECT i.id, i.retry_count, i.next_retry_at FROM invoices i
             WHERE i.status = 'open' AND i.next_retry_at <= :now
               AND NOT EXISTS (
                   SELECT 1 FROM audit_log a
                    WHERE a.entity_type = 'invoice' AND a.entity_id = i.id
                      AND a.action = 'invoice.needs_review' AND a.after->>'reason' = :skip_reason
                      AND (a.after->>'retry_count')::int = i.retry_count
                      AND (a.after->>'next_retry_at')::timestamptz = i.next_retry_at
               )
             ORDER BY i.next_retry_at, i.id LIMIT :limit
            """
        ),
        {"now": now, "limit": limit, "skip_reason": skip_review_reason},
    ).all()
    return [DueInvoice(int(r.id), int(r.retry_count), r.next_retry_at.astimezone(UTC)) for r in rows]
