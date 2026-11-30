"""Subscriptions, their event history, and the renewal orders they create. SQL only.

Timestamps are normalised to UTC on the way out: period math (app.domain.billing_periods)
works on calendar days, and "the 31st" must not depend on the connection's time zone.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Row, text
from sqlalchemy.orm import Session

from app.db import execute_count
from app.domain.pricing import LineTotal, OrderTotals


def _utc(value: datetime | None) -> datetime | None:
    return value.astimezone(UTC) if value is not None else None


def _utc_req(value: datetime) -> datetime:
    return value.astimezone(UTC)


@dataclass(frozen=True)
class Subscription:
    id: int
    user_id: int
    product_id: int
    price_id: int
    quantity: int
    status: str
    current_period_start: datetime
    current_period_end: datetime
    anchor_day: int
    cancel_at_period_end: bool
    canceled_at: datetime | None
    ended_at: datetime | None
    payment_method_id: int | None
    discount_id: int | None
    discount_periods_remaining: int | None
    retry_count: int
    next_retry_at: datetime | None
    created_at: datetime
    updated_at: datetime


_COLUMNS = """
    s.id, s.user_id, s.product_id, s.price_id, s.quantity, s.status, s.current_period_start,
    s.current_period_end, s.anchor_day, s.cancel_at_period_end, s.canceled_at, s.ended_at,
    s.payment_method_id, s.discount_id, s.discount_periods_remaining, s.retry_count,
    s.next_retry_at, s.created_at, s.updated_at
"""


def _subscription(r: Row[Any]) -> Subscription:
    return Subscription(
        id=r.id,
        user_id=r.user_id,
        product_id=r.product_id,
        price_id=r.price_id,
        quantity=r.quantity,
        status=r.status,
        current_period_start=_utc_req(r.current_period_start),
        current_period_end=_utc_req(r.current_period_end),
        anchor_day=r.anchor_day,
        cancel_at_period_end=bool(r.cancel_at_period_end),
        canceled_at=_utc(r.canceled_at),
        ended_at=_utc(r.ended_at),
        payment_method_id=r.payment_method_id,
        discount_id=r.discount_id,
        discount_periods_remaining=r.discount_periods_remaining,
        retry_count=r.retry_count,
        next_retry_at=_utc(r.next_retry_at),
        created_at=_utc_req(r.created_at),
        updated_at=_utc_req(r.updated_at),
    )


def get(session: Session, subscription_id: int) -> Subscription | None:
    row = session.execute(
        text(f"SELECT {_COLUMNS} FROM subscriptions s WHERE s.id = :id"), {"id": subscription_id}
    ).one_or_none()
    return _subscription(row) if row is not None else None


def lock(session: Session, subscription_id: int) -> Subscription | None:
    row = session.execute(
        text(f"SELECT {_COLUMNS} FROM subscriptions s WHERE s.id = :id FOR UPDATE"), {"id": subscription_id}
    ).one_or_none()
    return _subscription(row) if row is not None else None


def live_for_product(session: Session, user_id: int, product_id: int) -> Subscription | None:
    row = session.execute(
        text(
            f"SELECT {_COLUMNS} FROM subscriptions s WHERE s.user_id = :uid AND s.product_id = :pid"
            " AND s.status IN ('trialing', 'active', 'past_due')"
        ),
        {"uid": user_id, "pid": product_id},
    ).one_or_none()
    return _subscription(row) if row is not None else None


def insert_live(
    session: Session,
    *,
    user_id: int,
    product_id: int,
    price_id: int,
    quantity: int,
    status: str,
    period_start: datetime,
    period_end: datetime,
    anchor_day: int,
    payment_method_id: int | None,
    discount_id: int | None,
    discount_periods_remaining: int | None,
    now: datetime,
) -> int | None:
    """Insert a live subscription. Returns None if the user already has a live subscription to
    this product (the partial unique index `subscriptions_one_live` decides, race-free)."""
    row = session.execute(
        text(
            """
            INSERT INTO subscriptions (user_id, product_id, price_id, quantity, status,
                                       current_period_start, current_period_end, anchor_day,
                                       payment_method_id, discount_id, discount_periods_remaining,
                                       created_at, updated_at)
            VALUES (:uid, :pid, :price, :qty, :status, :start, :end, :anchor, :pm, :discount,
                    :remaining, :now, :now)
            ON CONFLICT (user_id, product_id) WHERE status IN ('trialing', 'active', 'past_due') DO NOTHING
            RETURNING id
            """
        ),
        {
            "uid": user_id,
            "pid": product_id,
            "price": price_id,
            "qty": quantity,
            "status": status,
            "start": period_start,
            "end": period_end,
            "anchor": anchor_day,
            "pm": payment_method_id,
            "discount": discount_id,
            "remaining": discount_periods_remaining,
            "now": now,
        },
    ).scalar()
    return int(row) if row is not None else None


def advance_period(
    session: Session,
    subscription_id: int,
    *,
    status: str,
    period_start: datetime,
    period_end: datetime,
    discount_periods_remaining: int | None,
    now: datetime,
) -> None:
    """A paid period: move the window forward and clear the dunning state."""
    session.execute(
        text(
            """
            UPDATE subscriptions
               SET status = :status, current_period_start = :start, current_period_end = :end,
                   retry_count = 0, next_retry_at = NULL,
                   discount_periods_remaining = :remaining, updated_at = :now
             WHERE id = :id
            """
        ),
        {
            "id": subscription_id,
            "status": status,
            "start": period_start,
            "end": period_end,
            "remaining": discount_periods_remaining,
            "now": now,
        },
    )


def set_past_due(
    session: Session, subscription_id: int, *, retry_count: int, next_retry_at: datetime, now: datetime
) -> None:
    session.execute(
        text(
            "UPDATE subscriptions SET status = 'past_due', retry_count = :count, next_retry_at = :next,"
            " updated_at = :now WHERE id = :id"
        ),
        {"id": subscription_id, "count": retry_count, "next": next_retry_at, "now": now},
    )


def end(session: Session, subscription_id: int, *, ended_at: datetime, canceled_at: datetime, now: datetime) -> None:
    """status canceled; the CHECK ties ended_at to it."""
    session.execute(
        text(
            "UPDATE subscriptions SET status = 'canceled', ended_at = :ended, canceled_at = :canceled,"
            " next_retry_at = NULL, updated_at = :now WHERE id = :id"
        ),
        {"id": subscription_id, "ended": ended_at, "canceled": canceled_at, "now": now},
    )


def set_cancel_at_period_end(
    session: Session, subscription_id: int, *, cancel: bool, canceled_at: datetime | None, now: datetime
) -> None:
    session.execute(
        text(
            "UPDATE subscriptions SET cancel_at_period_end = :cancel, canceled_at = :canceled, updated_at = :now"
            " WHERE id = :id"
        ),
        {"id": subscription_id, "cancel": cancel, "canceled": canceled_at, "now": now},
    )


def set_payment_method(session: Session, subscription_id: int, payment_method_id: int | None, *, now: datetime) -> None:
    session.execute(
        text("UPDATE subscriptions SET payment_method_id = :pm, updated_at = :now WHERE id = :id"),
        {"id": subscription_id, "pm": payment_method_id, "now": now},
    )


def live_using_payment_method(session: Session, payment_method_id: int) -> list[int]:
    return [
        int(i)
        for i in session.execute(
            text(
                "SELECT id FROM subscriptions WHERE payment_method_id = :pm"
                " AND status IN ('trialing', 'active', 'past_due') ORDER BY id FOR UPDATE"
            ),
            {"pm": payment_method_id},
        ).scalars()
    ]


def move_payment_method(session: Session, from_id: int, to_id: int, *, now: datetime) -> int:
    return execute_count(
        session,
        text(
            "UPDATE subscriptions SET payment_method_id = :to, updated_at = :now"
            " WHERE payment_method_id = :from AND status IN ('trialing', 'active', 'past_due')"
        ),
        {"from": from_id, "to": to_id, "now": now},
    )


# --- scheduler queries ------------------------------------------------------------------


@dataclass(frozen=True)
class Due:
    id: int
    current_period_end: datetime
    retry_count: int


def due_for_renewal(session: Session, *, now: datetime, limit: int) -> list[Due]:
    """Active or trialing subscriptions whose period has ended (index subscriptions_due_idx)."""
    rows = session.execute(
        text(
            """
            SELECT id, current_period_end, retry_count FROM subscriptions
             WHERE status IN ('trialing', 'active') AND current_period_end <= :now
             ORDER BY current_period_end, id LIMIT :limit
            """
        ),
        {"now": now, "limit": limit},
    ).all()
    return [Due(r.id, _utc_req(r.current_period_end), r.retry_count) for r in rows]


def due_for_retry(session: Session, *, now: datetime, limit: int) -> list[Due]:
    """Past-due subscriptions whose next dunning retry is due (index subscriptions_retry_idx)."""
    rows = session.execute(
        text(
            """
            SELECT id, current_period_end, retry_count FROM subscriptions
             WHERE status = 'past_due' AND next_retry_at <= :now
             ORDER BY next_retry_at, id LIMIT :limit
            """
        ),
        {"now": now, "limit": limit},
    ).all()
    return [Due(r.id, _utc_req(r.current_period_end), r.retry_count) for r in rows]


def trials_ending(session: Session, *, now: datetime, until: datetime, limit: int) -> list[Due]:
    """Trials ending in (now, until] that will convert (not set to cancel)."""
    rows = session.execute(
        text(
            """
            SELECT id, current_period_end, retry_count FROM subscriptions
             WHERE status = 'trialing' AND NOT cancel_at_period_end
               AND current_period_end > :now AND current_period_end <= :until
             ORDER BY current_period_end, id LIMIT :limit
            """
        ),
        {"now": now, "until": until, "limit": limit},
    ).all()
    return [Due(r.id, _utc_req(r.current_period_end), r.retry_count) for r in rows]


@dataclass(frozen=True)
class FailedProcessing:
    subscription_id: int
    payment_id: int


def failed_processing_charges(session: Session, *, now: datetime, limit: int) -> list[FailedProcessing]:
    """Renewal charges that came back `processing` (a `payment_processing:<payment id>:<n>`
    event) and were later failed by webhook, on the subscription's current-period order, not
    yet settled. Such a subscription is always overdue (active past its period end, or past
    due past its retry time), so the scan starts from the due indexes, not the event table."""
    rows = session.execute(
        text(
            """
            SELECT s.id AS subscription_id, p.id AS payment_id
              FROM subscriptions s
              JOIN orders o ON o.kind = 'renewal' AND o.subscription_id = s.id
                           AND o.period_start = s.current_period_end
              JOIN subscription_events e ON e.subscription_id = s.id AND e.order_id = o.id
                                        AND e.reason LIKE 'payment_processing:%'
              JOIN payments p ON p.order_id = o.id AND p.id::text = split_part(e.reason, ':', 2)
             WHERE ((s.status IN ('trialing', 'active') AND s.current_period_end <= :now)
                    OR (s.status = 'past_due' AND s.next_retry_at <= :now))
               AND p.status = 'failed'
               AND o.status NOT IN ('paid', 'partially_refunded', 'refunded')
               AND NOT EXISTS (
                     SELECT 1 FROM subscription_events d
                      WHERE d.subscription_id = s.id AND d.order_id = o.id
                        AND d.reason = 'processing_settled:' || p.id::text)
             ORDER BY e.id
             LIMIT :limit
            """
        ),
        {"now": now, "limit": limit},
    ).all()
    return [FailedProcessing(r.subscription_id, r.payment_id) for r in rows]


def other_succeeded_payment(session: Session, *, order_id: int, payment_id: int) -> bool:
    return bool(
        session.execute(
            text("SELECT EXISTS (SELECT 1 FROM payments WHERE order_id = :o AND id <> :p AND status = 'succeeded')"),
            {"o": order_id, "p": payment_id},
        ).scalar_one()
    )


@dataclass(frozen=True)
class ProcessingAttempt:
    order_id: int
    provider: str
    provider_payment_id: str
    attempt: int


def processing_attempt(session: Session, subscription_id: int, payment_id: int) -> ProcessingAttempt | None:
    """The renewal attempt a `processing` charge was made for (from its event)."""
    row = session.execute(
        text(
            """
            SELECT p.order_id, p.provider, p.provider_payment_id,
                   split_part(e.reason, ':', 3)::int AS attempt
              FROM subscription_events e
              JOIN payments p ON p.order_id = e.order_id AND p.id::text = split_part(e.reason, ':', 2)
             WHERE e.subscription_id = :sid AND p.id = :pid AND e.reason LIKE 'payment_processing:%'
             ORDER BY e.id LIMIT 1
            """
        ),
        {"sid": subscription_id, "pid": payment_id},
    ).one_or_none()
    if row is None:
        return None
    return ProcessingAttempt(row.order_id, row.provider, row.provider_payment_id, int(row.attempt))


# --- events -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Event:
    id: int
    subscription_id: int
    from_status: str | None
    to_status: str
    reason: str
    order_id: int | None
    created_at: datetime


def insert_event(
    session: Session,
    subscription_id: int,
    *,
    from_status: str | None,
    to_status: str,
    reason: str,
    order_id: int | None,
    now: datetime,
) -> None:
    session.execute(
        text(
            "INSERT INTO subscription_events (subscription_id, from_status, to_status, reason, order_id, created_at)"
            " VALUES (:sid, :from, :to, :reason, :order, :now)"
        ),
        {"sid": subscription_id, "from": from_status, "to": to_status, "reason": reason, "order": order_id, "now": now},
    )


def events(session: Session, subscription_id: int) -> list[Event]:
    rows = session.execute(
        text(
            "SELECT id, subscription_id, from_status, to_status, reason, order_id, created_at"
            " FROM subscription_events WHERE subscription_id = :sid ORDER BY created_at, id"
        ),
        {"sid": subscription_id},
    ).all()
    return [
        Event(r.id, r.subscription_id, r.from_status, r.to_status, r.reason, r.order_id, _utc_req(r.created_at))
        for r in rows
    ]


def has_event(session: Session, subscription_id: int, *, order_id: int, reason: str) -> bool:
    return bool(
        session.execute(
            text(
                "SELECT EXISTS (SELECT 1 FROM subscription_events WHERE subscription_id = :sid"
                " AND order_id = :order AND reason = :reason)"
            ),
            {"sid": subscription_id, "order": order_id, "reason": reason},
        ).scalar_one()
    )


def is_comp(session: Session, subscription_id: int) -> bool:
    """Started by a `redemption` order (a redeem code or an admin grant: no card collected)
    and never renewed by a charge since: a comp subscription
    (docs/decisions/0008-comp-subscriptions.md)."""
    return bool(
        session.execute(
            text(
                """
                SELECT EXISTS (
                         SELECT 1 FROM subscription_events e JOIN orders o ON o.id = e.order_id
                          WHERE e.subscription_id = :sid AND e.reason = 'started' AND o.kind = 'redemption')
                   AND NOT EXISTS (
                         SELECT 1 FROM orders r
                          WHERE r.kind = 'renewal' AND r.subscription_id = :sid AND r.total_cents > 0
                            AND r.status IN ('paid', 'partially_refunded', 'refunded'))
                """
            ),
            {"sid": subscription_id},
        ).scalar_one()
    )


def payment_method_chosen(session: Session, subscription_id: int, payment_method_id: int) -> bool:
    """Whether the customer picked this card for this subscription (change_payment_method's
    audit row), as opposed to the subscription inheriting their default when it started."""
    return bool(
        session.execute(
            text(
                """
                SELECT EXISTS (
                         SELECT 1 FROM audit_log
                          WHERE action = 'subscription.payment_method_changed'
                            AND entity_type = 'subscription' AND entity_id = :sid
                            AND (after ->> 'payment_method_id')::bigint = :pm)
                """
            ),
            {"sid": subscription_id, "pm": payment_method_id},
        ).scalar_one()
    )


def current_renewal_orders(session: Session, subscription_ids: list[int]) -> dict[int, int]:
    """subscription id -> the id of its renewal order for the current period, if one exists."""
    if not subscription_ids:
        return {}
    rows = session.execute(
        text(
            """
            SELECT s.id AS sid, o.id AS oid
              FROM subscriptions s
              JOIN orders o ON o.kind = 'renewal' AND o.subscription_id = s.id
                           AND o.period_start = s.current_period_end
             WHERE s.id = ANY(:ids)
            """
        ),
        {"ids": subscription_ids},
    ).all()
    return {int(r.sid): int(r.oid) for r in rows}


def started_from_order(session: Session, *, order_id: int, product_id: int) -> int | None:
    """The subscription this order already started for this product, if any (idempotency of
    the order.paid subscriber)."""
    value = session.execute(
        text(
            """
            SELECT s.id FROM subscription_events e JOIN subscriptions s ON s.id = e.subscription_id
             WHERE e.order_id = :order AND e.reason = 'started' AND s.product_id = :pid
             LIMIT 1
            """
        ),
        {"order": order_id, "pid": product_id},
    ).scalar()
    return int(value) if value is not None else None


# --- views for the API ------------------------------------------------------------------


@dataclass(frozen=True)
class SubscriptionView:
    sub: Subscription
    user_email: str
    product_name: str
    unit_amount_cents: int
    currency: str
    interval: str
    interval_count: int
    trial_days: int
    payment_method_brand: str | None
    payment_method_last4: str | None
    discount_kind: str | None
    discount_percent_off: int | None
    discount_amount_off_cents: int | None


_VIEW_SELECT = f"""
    SELECT {_COLUMNS}, u.email::text AS user_email, p.name AS product_name,
           pr.amount_cents AS unit_amount_cents, pr.currency, pr.interval, pr.interval_count, pr.trial_days,
           pm.brand AS pm_brand, pm.last4 AS pm_last4,
           d.kind AS d_kind, d.percent_off AS d_percent, d.amount_off_cents AS d_amount
      FROM subscriptions s
      JOIN users u ON u.id = s.user_id
      JOIN products p ON p.id = s.product_id
      JOIN prices pr ON pr.id = s.price_id
      LEFT JOIN payment_methods pm ON pm.id = s.payment_method_id AND pm.detached_at IS NULL
      LEFT JOIN discounts d ON d.id = s.discount_id
"""


def _view(r: Row[Any]) -> SubscriptionView:
    return SubscriptionView(
        sub=_subscription(r),
        user_email=r.user_email,
        product_name=r.product_name,
        unit_amount_cents=int(r.unit_amount_cents),
        currency=r.currency,
        interval=r.interval,
        interval_count=r.interval_count,
        trial_days=r.trial_days,
        payment_method_brand=r.pm_brand,
        payment_method_last4=r.pm_last4.strip() if r.pm_last4 else None,
        discount_kind=r.d_kind,
        discount_percent_off=r.d_percent,
        discount_amount_off_cents=int(r.d_amount) if r.d_amount is not None else None,
    )


def view(session: Session, subscription_id: int) -> SubscriptionView | None:
    row = session.execute(text(f"{_VIEW_SELECT} WHERE s.id = :id"), {"id": subscription_id}).one_or_none()
    return _view(row) if row is not None else None


def list_for_user(session: Session, user_id: int) -> list[SubscriptionView]:
    """Live subscriptions first, then ended ones; newest first within each."""
    rows = session.execute(
        text(
            f"""{_VIEW_SELECT}
             WHERE s.user_id = :uid
             ORDER BY (s.status IN ('trialing', 'active', 'past_due')) DESC, s.created_at DESC, s.id DESC
             LIMIT 200
            """
        ),
        {"uid": user_id},
    ).all()
    return [_view(r) for r in rows]


def list_admin(session: Session, *, status: str | None, after_id: int | None, limit: int) -> list[SubscriptionView]:
    """Newest first, keyset on id."""
    rows = session.execute(
        text(
            f"""{_VIEW_SELECT}
             WHERE (CAST(:status AS text) IS NULL OR s.status = :status)
               AND (CAST(:after AS bigint) IS NULL OR s.id < :after)
             ORDER BY s.id DESC
             LIMIT :limit
            """
        ),
        {"status": status, "after": after_id, "limit": limit},
    ).all()
    return [_view(r) for r in rows]


# --- catalog and discount reads the engine needs ----------------------------------------


@dataclass(frozen=True)
class PriceTerms:
    id: int
    product_id: int
    product_name: str
    amount_cents: int
    currency: str
    kind: str
    interval: str | None
    interval_count: int
    trial_days: int
    download_url: str | None


def price_terms(session: Session, price_id: int) -> PriceTerms | None:
    row = session.execute(
        text(
            """
            SELECT pr.id, pr.product_id, p.name AS product_name, pr.amount_cents, pr.currency, pr.kind,
                   pr.interval, pr.interval_count, pr.trial_days, p.download_url
              FROM prices pr JOIN products p ON p.id = pr.product_id
             WHERE pr.id = :id
            """
        ),
        {"id": price_id},
    ).one_or_none()
    if row is None:
        return None
    return PriceTerms(
        id=row.id,
        product_id=row.product_id,
        product_name=row.product_name,
        amount_cents=int(row.amount_cents),
        currency=row.currency,
        kind=row.kind,
        interval=row.interval,
        interval_count=row.interval_count,
        trial_days=row.trial_days,
        download_url=row.download_url,
    )


@dataclass(frozen=True)
class DiscountTerms:
    id: int
    code: str
    kind: str
    percent_off: int | None
    amount_off_cents: int | None
    duration: str
    duration_periods: int | None


def discount_terms(session: Session, discount_id: int) -> DiscountTerms | None:
    row = session.execute(
        text(
            "SELECT id, code::text AS code, kind, percent_off, amount_off_cents, duration, duration_periods"
            " FROM discounts WHERE id = :id"
        ),
        {"id": discount_id},
    ).one_or_none()
    if row is None:
        return None
    return DiscountTerms(
        id=row.id,
        code=row.code,
        kind=row.kind,
        percent_off=row.percent_off,
        amount_off_cents=int(row.amount_off_cents) if row.amount_off_cents is not None else None,
        duration=row.duration,
        duration_periods=row.duration_periods,
    )


# --- orders seen from subscriptions -----------------------------------------------------


@dataclass(frozen=True)
class OrderRef:
    id: int
    number: str
    user_id: int
    kind: str
    status: str
    currency: str
    total_cents: int
    discount_cents: int
    discount_id: int | None
    subscription_id: int | None
    period_start: datetime | None
    paid_at: datetime | None
    created_at: datetime


_ORDER_REF = """
    id, number, user_id, kind, status, currency, total_cents, discount_cents, discount_id,
    subscription_id, period_start, paid_at, created_at
"""


def _order_ref(r: Row[Any]) -> OrderRef:
    return OrderRef(
        id=r.id,
        number=r.number,
        user_id=r.user_id,
        kind=r.kind,
        status=r.status,
        currency=r.currency,
        total_cents=int(r.total_cents),
        discount_cents=int(r.discount_cents),
        discount_id=r.discount_id,
        subscription_id=r.subscription_id,
        period_start=_utc(r.period_start),
        paid_at=_utc(r.paid_at),
        created_at=_utc_req(r.created_at),
    )


def order_ref(session: Session, order_id: int) -> OrderRef | None:
    row = session.execute(text(f"SELECT {_ORDER_REF} FROM orders WHERE id = :id"), {"id": order_id}).one_or_none()
    return _order_ref(row) if row is not None else None


def renewal_order(session: Session, subscription_id: int, period_start: datetime) -> OrderRef | None:
    row = session.execute(
        text(
            f"SELECT {_ORDER_REF} FROM orders WHERE kind = 'renewal' AND subscription_id = :sid"
            " AND period_start = :start"
        ),
        {"sid": subscription_id, "start": period_start},
    ).one_or_none()
    return _order_ref(row) if row is not None else None


def renewal_orders(session: Session, subscription_id: int) -> list[OrderRef]:
    rows = session.execute(
        text(
            f"SELECT {_ORDER_REF} FROM orders WHERE kind = 'renewal' AND subscription_id = :sid"
            " ORDER BY period_start DESC, id DESC LIMIT 100"
        ),
        {"sid": subscription_id},
    ).all()
    return [_order_ref(r) for r in rows]


@dataclass(frozen=True)
class RecurringItem:
    product_id: int
    price_id: int
    quantity: int
    discount_cents: int


def recurring_items(session: Session, order_id: int) -> list[RecurringItem]:
    """The order's recurring lines, one per (product, price). Checkout splits license-key
    products into quantity-1 items, so seats are summed back up here."""
    rows = session.execute(
        text(
            """
            SELECT product_id, price_id, sum(quantity) AS quantity, sum(discount_cents) AS discount_cents
              FROM order_items
             WHERE order_id = :id AND price_kind = 'recurring' AND price_id IS NOT NULL
             GROUP BY product_id, price_id
             ORDER BY min(id)
            """
        ),
        {"id": order_id},
    ).all()
    return [RecurringItem(r.product_id, r.price_id, int(r.quantity), int(r.discount_cents)) for r in rows]


def insert_renewal_order(
    session: Session,
    *,
    user_id: int,
    subscription_id: int,
    period_start: datetime,
    totals: OrderTotals,
    billing_address: dict[str, Any] | None,
    tax_detail: dict[str, Any] | None,
    now: datetime,
) -> int | None:
    """One renewal order per subscription per period (unique index
    orders_one_renewal_per_period). Returns None if it already exists."""
    row = session.execute(
        text(
            """
            INSERT INTO orders (user_id, kind, currency, subtotal_cents, discount_cents, tax_cents, total_cents,
                                subscription_id, period_start, billing_address, tax_detail, created_at, updated_at)
            VALUES (:uid, 'renewal', :currency, :subtotal, :discount, :tax, :total, :sid, :start,
                    CAST(:address AS jsonb), CAST(:tax_detail AS jsonb), :now, :now)
            ON CONFLICT (subscription_id, period_start) WHERE kind = 'renewal' DO NOTHING
            RETURNING id
            """
        ),
        {
            "uid": user_id,
            "currency": totals.currency,
            "subtotal": totals.subtotal_cents,
            "discount": totals.discount_cents,
            "tax": totals.tax_cents,
            "total": totals.total_cents,
            "sid": subscription_id,
            "start": period_start,
            "address": json.dumps(billing_address) if billing_address is not None else None,
            "tax_detail": json.dumps(tax_detail, default=str) if tax_detail is not None else None,
            "now": now,
        },
    ).scalar()
    return int(row) if row is not None else None


def insert_renewal_item(
    session: Session, order_id: int, line: LineTotal, *, tax_jurisdiction: str | None, download_url: str | None
) -> int:
    """Snapshot of the period's line (C9). A renewal extends the license the customer already
    has, so it never asks fulfilment for new license keys (delivers_license_key false)."""
    return int(
        session.execute(
            text(
                """
                INSERT INTO order_items (order_id, product_id, price_id, product_name, price_kind,
                                         unit_amount_cents, quantity, discount_cents, tax_cents,
                                         tax_rate_bps, tax_jurisdiction, line_total_cents,
                                         delivers_license_key, download_url)
                VALUES (:order_id, :product_id, :price_id, :name, 'recurring', :unit, :qty, :discount, :tax,
                        :rate, :jurisdiction, :line_total, false, :download_url)
                RETURNING id
                """
            ),
            {
                "order_id": order_id,
                "product_id": line.product_id,
                "price_id": line.price_id,
                "name": line.product_name,
                "unit": line.unit_amount_cents,
                "qty": line.quantity,
                "discount": line.discount_cents,
                "tax": line.tax_cents,
                "rate": line.tax_rate_bps,
                "jurisdiction": tax_jurisdiction,
                "line_total": line.line_total_cents,
                "download_url": download_url,
            },
        ).scalar_one()
    )


def latest_billing_address(session: Session, user_id: int) -> dict[str, Any] | None:
    """The billing address on the user's most recent order that has one (renewal tax)."""
    value = session.execute(
        text(
            "SELECT billing_address FROM orders WHERE user_id = :uid AND billing_address IS NOT NULL"
            " ORDER BY created_at DESC, id DESC LIMIT 1"
        ),
        {"uid": user_id},
    ).scalar()
    return dict(value) if value is not None else None


def user_contact(session: Session, user_id: int) -> tuple[str, str]:
    row = session.execute(text("SELECT email::text AS email, name FROM users WHERE id = :id"), {"id": user_id}).one()
    return row.email, row.name
