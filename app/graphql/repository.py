"""Batched reads the GraphQL layer needs that the REST repositories only offer one at a time.
SQL only, bound parameters only.

Each function takes many parent ids and returns one dict keyed by parent id, which is what a
DataLoader wants: listing 50 orders with their items is 2 queries, not 51.

These belong in app/repositories/orders.py and subscriptions.py; they live here because
those modules are owned by other tracks (see the platform report's open questions).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import text
from sqlalchemy.orm import Session


@dataclass(frozen=True)
class ItemRow:
    id: int
    order_id: int
    product_id: int
    product_name: str
    price_kind: str
    unit_amount_cents: int
    quantity: int
    discount_cents: int
    tax_cents: int
    line_total_cents: int


def items_for_orders(session: Session, order_ids: Sequence[int]) -> dict[int, list[ItemRow]]:
    """Order item snapshots (C9: names and amounts as charged), grouped by order."""
    grouped: dict[int, list[ItemRow]] = {oid: [] for oid in order_ids}
    if not order_ids:
        return grouped
    rows = session.execute(
        text(
            """
            SELECT id, order_id, product_id, product_name, price_kind, unit_amount_cents, quantity,
                   discount_cents, tax_cents, line_total_cents
              FROM order_items
             WHERE order_id = ANY(:ids)
             ORDER BY order_id, id
            """
        ),
        {"ids": list(order_ids)},
    ).all()
    for r in rows:
        grouped[r.order_id].append(
            ItemRow(
                id=r.id,
                order_id=r.order_id,
                product_id=r.product_id,
                product_name=r.product_name,
                price_kind=r.price_kind,
                unit_amount_cents=int(r.unit_amount_cents),
                quantity=r.quantity,
                discount_cents=int(r.discount_cents),
                tax_cents=int(r.tax_cents),
                line_total_cents=int(r.line_total_cents),
            )
        )
    return grouped


@dataclass(frozen=True)
class SubscriptionRow:
    id: int
    status: str
    product_id: int
    product_name: str
    quantity: int
    amount_cents: int
    currency: str
    interval: str
    interval_count: int
    current_period_start: datetime
    current_period_end: datetime
    cancel_at_period_end: bool
    canceled_at: datetime | None
    ended_at: datetime | None
    created_at: datetime


# Live subscriptions first, then past ones, newest first. A customer has a handful, so the
# list is capped rather than paginated.
MAX_SUBSCRIPTIONS = 100


def subscriptions_for_user(session: Session, user_id: int) -> list[SubscriptionRow]:
    rows = session.execute(
        text(
            """
            SELECT s.id, s.status, s.product_id, pr.name AS product_name, s.quantity,
                   p.amount_cents, p.currency, p.interval, p.interval_count,
                   s.current_period_start, s.current_period_end, s.cancel_at_period_end,
                   s.canceled_at, s.ended_at, s.created_at
              FROM subscriptions s
              JOIN prices p    ON p.id = s.price_id
              JOIN products pr ON pr.id = s.product_id
             WHERE s.user_id = :uid
             ORDER BY (s.status IN ('trialing', 'active', 'past_due')) DESC, s.created_at DESC, s.id DESC
             LIMIT :limit
            """
        ),
        {"uid": user_id, "limit": MAX_SUBSCRIPTIONS},
    ).all()
    return [
        SubscriptionRow(
            id=r.id,
            status=r.status,
            product_id=r.product_id,
            product_name=r.product_name,
            quantity=r.quantity,
            amount_cents=int(r.amount_cents),
            currency=r.currency.strip(),
            interval=r.interval,
            interval_count=r.interval_count,
            current_period_start=r.current_period_start,
            current_period_end=r.current_period_end,
            cancel_at_period_end=r.cancel_at_period_end,
            canceled_at=r.canceled_at,
            ended_at=r.ended_at,
            created_at=r.created_at,
        )
        for r in rows
    ]
