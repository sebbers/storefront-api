"""Meters, usage events, invoices and invoice lines (migration 0008). SQL only.

Also the few reads invoicing needs from other aggregates that have no repository function
for them (a user's default saved card, their latest billing address), so the SQL stays here
rather than in the service.
"""

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Connection, Row, text
from sqlalchemy.orm import Session

from app.db import execute_count
from app.domain.tiers import Period, UsageTotals, parse_period, period_containing

# ---------------------------------------------------------------- meters


@dataclass(frozen=True)
class Meter:
    id: int
    product_id: int
    product_name: str
    key: str
    name: str
    unit: str
    aggregation: str
    tiers: list[dict[str, Any]]
    active: bool
    created_at: datetime


_METER_SELECT = """
    SELECT m.id, m.product_id, p.name AS product_name, m.key, m.name, m.unit, m.aggregation,
           m.tiers, m.active, m.created_at
      FROM meters m JOIN products p ON p.id = m.product_id
"""


def _meter(r: Row[Any]) -> Meter:
    return Meter(
        id=r.id,
        product_id=r.product_id,
        product_name=r.product_name,
        key=r.key,
        name=r.name,
        unit=r.unit,
        aggregation=r.aggregation,
        tiers=list(r.tiers),
        active=bool(r.active),
        created_at=r.created_at,
    )


@dataclass(frozen=True)
class ProductDelivery:
    """What paying for the product delivers, read from products (fulfilment reads the same
    columns when an order is paid)."""

    delivers_license_key: bool
    download_url: str | None


def product_delivery(session: Session, product_id: int) -> ProductDelivery | None:
    """None if the product doesn't exist."""
    row = session.execute(
        text("SELECT delivers_license_key, download_url FROM products WHERE id = :id"), {"id": product_id}
    ).one_or_none()
    if row is None:
        return None
    return ProductDelivery(bool(row.delivers_license_key), row.download_url)


def insert_meter(
    session: Session,
    *,
    product_id: int,
    key: str,
    name: str,
    unit: str,
    aggregation: str,
    tiers: list[dict[str, Any]],
    active: bool,
) -> int | None:
    """New meter id, or None if the key is taken."""
    value = session.execute(
        text(
            """
            INSERT INTO meters (product_id, key, name, unit, aggregation, tiers, active)
            VALUES (:product_id, :key, :name, :unit, :aggregation, CAST(:tiers AS jsonb), :active)
            ON CONFLICT (key) DO NOTHING
            RETURNING id
            """
        ),
        {
            "product_id": product_id,
            "key": key,
            "name": name,
            "unit": unit,
            "aggregation": aggregation,
            "tiers": json.dumps(tiers),
            "active": active,
        },
    ).scalar()
    return int(value) if value is not None else None


def get_meter(session: Session, meter_id: int, *, for_update: bool = False) -> Meter | None:
    sql = _METER_SELECT + " WHERE m.id = :id" + (" FOR UPDATE OF m" if for_update else "")
    row = session.execute(text(sql), {"id": meter_id}).one_or_none()
    return _meter(row) if row is not None else None


def meters_by_key(session: Session, keys: list[str]) -> dict[str, Meter]:
    rows = session.execute(text(_METER_SELECT + " WHERE m.key = ANY(:keys)"), {"keys": keys}).all()
    return {r.key: _meter(r) for r in rows}


def list_meters(session: Session, *, active: bool | None, after_id: int | None, limit: int) -> list[Meter]:
    """Oldest first by id (keyset)."""
    rows = session.execute(
        text(
            _METER_SELECT
            + """
             WHERE (CAST(:active AS boolean) IS NULL OR m.active = :active)
               AND (CAST(:after AS bigint) IS NULL OR m.id > :after)
             ORDER BY m.id
             LIMIT :limit
            """
        ),
        {"active": active, "after": after_id, "limit": limit},
    ).all()
    return [_meter(r) for r in rows]


def update_meter(
    session: Session,
    meter_id: int,
    *,
    product_id: int,
    name: str,
    unit: str,
    aggregation: str,
    tiers: list[dict[str, Any]],
    active: bool,
) -> None:
    session.execute(
        text(
            """
            UPDATE meters SET product_id = :product_id, name = :name, unit = :unit,
                   aggregation = :aggregation, tiers = CAST(:tiers AS jsonb), active = :active
             WHERE id = :id
            """
        ),
        {
            "id": meter_id,
            "product_id": product_id,
            "name": name,
            "unit": unit,
            "aggregation": aggregation,
            "tiers": json.dumps(tiers),
            "active": active,
        },
    )


def meter_in_use(session: Session, meter_id: int) -> bool:
    return (
        session.execute(
            text(
                "SELECT 1 WHERE EXISTS (SELECT 1 FROM usage_events WHERE meter_id = :id)"
                " OR EXISTS (SELECT 1 FROM invoice_lines WHERE meter_id = :id)"
            ),
            {"id": meter_id},
        ).first()
        is not None
    )


def delete_meter(session: Session, meter_id: int) -> int:
    return execute_count(session, text("DELETE FROM meters WHERE id = :id"), {"id": meter_id})


# ---------------------------------------------------------------- usage events


@dataclass(frozen=True)
class UsageEvent:
    id: int
    meter_id: int
    meter_key: str
    user_id: int
    quantity: int
    occurred_at: datetime
    idempotency_key: str
    invoice_id: int | None
    created_at: datetime


@dataclass(frozen=True)
class NewEvent:
    meter_id: int
    quantity: int
    occurred_at: datetime
    idempotency_key: str


def events_by_key(session: Session, user_id: int, keys: list[str]) -> dict[str, UsageEvent]:
    rows = session.execute(
        text(
            """
            SELECT e.id, e.meter_id, m.key AS meter_key, e.user_id, e.quantity, e.occurred_at,
                   e.idempotency_key, e.invoice_id, e.created_at
              FROM usage_events e JOIN meters m ON m.id = e.meter_id
             WHERE e.user_id = :uid AND e.idempotency_key = ANY(:keys)
            """
        ),
        {"uid": user_id, "keys": keys},
    ).all()
    return {
        r.idempotency_key: UsageEvent(
            id=r.id,
            meter_id=r.meter_id,
            meter_key=r.meter_key,
            user_id=r.user_id,
            quantity=int(r.quantity),
            occurred_at=r.occurred_at,
            idempotency_key=r.idempotency_key,
            invoice_id=r.invoice_id,
            created_at=r.created_at,
        )
        for r in rows
    }


def insert_events(session: Session, user_id: int, events: list[NewEvent]) -> set[str]:
    """Insert in one statement; a key that already exists (a concurrent duplicate that
    committed first) is skipped by UNIQUE (user_id, idempotency_key). Returns the keys this
    statement inserted."""
    if not events:
        return set()
    keys = session.execute(
        text(
            """
            INSERT INTO usage_events (meter_id, user_id, quantity, occurred_at, idempotency_key)
            SELECT u.meter_id, :uid, u.quantity, u.occurred_at, u.key
              FROM unnest(CAST(:meters AS bigint[]), CAST(:quantities AS bigint[]),
                          CAST(:times AS timestamptz[]), CAST(:keys AS text[]))
                   AS u(meter_id, quantity, occurred_at, key)
            ON CONFLICT (user_id, idempotency_key) DO NOTHING
            RETURNING idempotency_key
            """
        ),
        {
            "uid": user_id,
            "meters": [e.meter_id for e in events],
            "quantities": [e.quantity for e in events],
            "times": [e.occurred_at for e in events],
            "keys": [e.idempotency_key for e in events],
        },
    ).scalars()
    return set(keys)


@dataclass(frozen=True)
class MeterMonthUsage:
    """One meter's events in one calendar month (UTC), summarised."""

    meter_id: int
    period: Period
    totals: UsageTotals


# Postgres: the calendar month (UTC) of an event, as a timestamptz.
_MONTH = "date_trunc('month', occurred_at, 'UTC')"


def _month_usage(rows: Any) -> list[MeterMonthUsage]:
    return [
        MeterMonthUsage(r.meter_id, period_containing(r.month), UsageTotals(int(r.total), int(r.peak), int(r.events)))
        for r in rows
    ]


def unbilled_usage(session: Session, user_id: int, *, before: datetime) -> list[MeterMonthUsage]:
    """Per meter and month, the user's not-yet-invoiced events that occurred before `before`
    (the partial index usage_events_unbilled_idx)."""
    rows = session.execute(
        text(
            f"""
            SELECT meter_id, {_MONTH} AS month,
                   sum(quantity) AS total, max(quantity) AS peak, count(*) AS events
              FROM usage_events
             WHERE user_id = :uid AND invoice_id IS NULL AND occurred_at < :before
             GROUP BY meter_id, month
             ORDER BY meter_id, month
            """
        ),
        {"uid": user_id, "before": before},
    ).all()
    return _month_usage(rows)


def billed_usage(
    session: Session, user_id: int, *, meter_ids: list[int], periods: list[Period], exclude_invoice_id: int | None
) -> dict[tuple[int, Period], UsageTotals]:
    """Per (meter, month), what the user's earlier invoices already billed for that month.

    Read from the invoice lines' per-month breakdown (tier_detail), written in the same
    transaction that attached the events, rather than from usage_events: invoices are found
    through UNIQUE (user_id, period_start, period_end) and lines through UNIQUE (invoice_id,
    meter_id), so this costs a few rows per invoice instead of a scan of the user's events."""
    if not meter_ids or not periods:
        return {}
    rows = session.execute(
        text(
            """
            SELECT l.meter_id, m->>'period' AS period,
                   sum(CAST(m->>'total' AS bigint)) AS total, max(CAST(m->>'peak' AS bigint)) AS peak,
                   sum(CAST(m->>'events' AS bigint)) AS events
              FROM invoices i
              JOIN invoice_lines l ON l.invoice_id = i.id
             CROSS JOIN LATERAL jsonb_array_elements(l.tier_detail) AS m
             WHERE i.user_id = :uid
               AND (CAST(:exclude AS bigint) IS NULL OR i.id <> :exclude)
               AND l.meter_id = ANY(:meters)
               AND m->>'period' = ANY(:periods)
             GROUP BY l.meter_id, m->>'period'
            """
        ),
        {
            "uid": user_id,
            "exclude": exclude_invoice_id,
            "meters": meter_ids,
            "periods": [p.label() for p in periods],
        },
    ).all()
    return {
        (int(r.meter_id), parse_period(r.period)): UsageTotals(int(r.total), int(r.peak), int(r.events)) for r in rows
    }


def meters_by_id(session: Session, ids: list[int]) -> dict[int, Meter]:
    rows = session.execute(text(_METER_SELECT + " WHERE m.id = ANY(:ids)"), {"ids": ids}).all()
    return {r.id: _meter(r) for r in rows}


def active_meters(session: Session) -> list[Meter]:
    return [_meter(r) for r in session.execute(text(_METER_SELECT + " WHERE m.active ORDER BY m.id")).all()]


# ---------------------------------------------------------------- invoices


@dataclass(frozen=True)
class Invoice:
    id: int
    user_id: int
    period_start: datetime
    period_end: datetime
    status: str
    subtotal_cents: int
    order_id: int | None
    finalized_at: datetime | None
    created_at: datetime


_INVOICE_COLUMNS = "id, user_id, period_start, period_end, status, subtotal_cents, order_id, finalized_at, created_at"


def _invoice(r: Row[Any]) -> Invoice:
    return Invoice(
        id=r.id,
        user_id=r.user_id,
        period_start=r.period_start,
        period_end=r.period_end,
        status=r.status,
        subtotal_cents=int(r.subtotal_cents),
        order_id=r.order_id,
        finalized_at=r.finalized_at,
        created_at=r.created_at,
    )


def users_with_unbilled_events(session: Session, *, before: datetime) -> list[int]:
    return [
        int(v)
        for v in session.execute(
            text(
                "SELECT DISTINCT user_id FROM usage_events WHERE invoice_id IS NULL AND occurred_at < :before"
                " ORDER BY user_id"
            ),
            {"before": before},
        ).scalars()
    ]


def lock_or_create_invoice(
    session: Session, user_id: int, *, period_start: datetime, period_end: datetime
) -> tuple[Invoice, bool]:
    """The user's invoice for the period, locked, inserting a draft if there is none.
    UNIQUE (user_id, period_start, period_end) makes this safe against a concurrent run: the
    second INSERT waits for the first transaction and then does nothing. Returns (invoice,
    created)."""
    params = {"uid": user_id, "start": period_start, "end": period_end}
    created = session.execute(
        text(
            """
            INSERT INTO invoices (user_id, period_start, period_end, status)
            VALUES (:uid, :start, :end, 'draft')
            ON CONFLICT (user_id, period_start, period_end) DO NOTHING
            RETURNING id
            """
        ),
        params,
    ).scalar()
    row = session.execute(
        text(
            f"SELECT {_INVOICE_COLUMNS} FROM invoices"
            " WHERE user_id = :uid AND period_start = :start AND period_end = :end FOR UPDATE"
        ),
        params,
    ).one()
    return _invoice(row), created is not None


def lock_user_billing(session: Session, user_id: int) -> None:
    """Transaction-scoped advisory lock: one invoice is built for a user at a time, whatever
    the period. Pricing a late event reads what earlier invoices billed for its month, so two
    periods' runs for the same user must not price concurrently."""
    session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended('invoice-build:' || CAST(:uid AS text), 0))"),
        {"uid": user_id},
    )


def claim_events(session: Session, invoice_id: int, user_id: int, *, before: datetime) -> list[MeterMonthUsage]:
    """Attach every unbilled event of the user that occurred before `before` (the period's
    events plus late arrivals and carried-forward events from earlier months) to this invoice,
    and return them summarised per meter and calendar month (UTC).

    One statement: the UPDATE finds its rows through the partial index on unbilled events, and
    the aggregate reads only the rows it claimed, never usage_events by invoice_id (which has
    no index). `invoice_id IS NULL` means an event is attached to exactly one invoice,
    whatever runs concurrently."""
    rows = session.execute(
        text(
            f"""
            WITH claimed AS (
                UPDATE usage_events SET invoice_id = :inv
                 WHERE user_id = :uid AND invoice_id IS NULL AND occurred_at < :before
                RETURNING meter_id, quantity, occurred_at
            )
            SELECT meter_id, {_MONTH} AS month,
                   sum(quantity) AS total, max(quantity) AS peak, count(*) AS events
              FROM claimed
             GROUP BY meter_id, month
             ORDER BY meter_id, month
            """
        ),
        {"inv": invoice_id, "uid": user_id, "before": before},
    ).all()
    return _month_usage(rows)


def insert_line(
    session: Session, invoice_id: int, *, meter_id: int, quantity: int, amount_cents: int, tier_detail: Any
) -> None:
    session.execute(
        text(
            """
            INSERT INTO invoice_lines (invoice_id, meter_id, quantity, amount_cents, tier_detail)
            VALUES (:inv, :meter, :qty, :amount, CAST(:detail AS jsonb))
            ON CONFLICT (invoice_id, meter_id) DO NOTHING
            """
        ),
        {
            "inv": invoice_id,
            "meter": meter_id,
            "qty": quantity,
            "amount": amount_cents,
            "detail": json.dumps(tier_detail),
        },
    )


def finalize_invoice(
    session: Session, invoice_id: int, *, status: str, subtotal_cents: int, order_id: int | None, now: datetime
) -> None:
    session.execute(
        text(
            "UPDATE invoices SET status = :status, subtotal_cents = :subtotal, order_id = :order_id,"
            " finalized_at = :now WHERE id = :id"
        ),
        {"id": invoice_id, "status": status, "subtotal": subtotal_cents, "order_id": order_id, "now": now},
    )


def set_invoice_status(session: Session, invoice_id: int, status: str, *, only_from: tuple[str, ...]) -> bool:
    """Conditional status change; False if the invoice wasn't in one of `only_from`."""
    return (
        execute_count(
            session,
            text("UPDATE invoices SET status = :status WHERE id = :id AND status = ANY(:from_statuses)"),
            {"id": invoice_id, "status": status, "from_statuses": list(only_from)},
        )
        == 1
    )


def invoice_for_order(session: Session, order_id: int) -> Invoice | None:
    row = session.execute(
        text(f"SELECT {_INVOICE_COLUMNS} FROM invoices WHERE order_id = :oid"), {"oid": order_id}
    ).one_or_none()
    return _invoice(row) if row is not None else None


def get_invoice(session: Session, invoice_id: int) -> Invoice | None:
    row = session.execute(
        text(f"SELECT {_INVOICE_COLUMNS} FROM invoices WHERE id = :id"), {"id": invoice_id}
    ).one_or_none()
    return _invoice(row) if row is not None else None


def invoices_awaiting_charge(session: Session, *, period_start: datetime, period_end: datetime) -> list[int]:
    """Open invoices of the period whose order is unpaid and has no payment attempt yet: either
    never charged (no card at the time, or a crash before the charge) or charged by a process
    that died before recording the result. Charging these again is safe: the provider call's
    idempotency key comes from the order id."""
    return [
        int(v)
        for v in session.execute(
            text(
                """
                SELECT i.id FROM invoices i JOIN orders o ON o.id = i.order_id
                 WHERE i.period_start = :start AND i.period_end = :end
                   AND i.status = 'open' AND o.status IN ('pending', 'failed')
                   AND NOT EXISTS (SELECT 1 FROM payments p WHERE p.order_id = o.id)
                 ORDER BY i.id
                """
            ),
            {"start": period_start, "end": period_end},
        ).scalars()
    ]


# 64-bit advisory lock key for an invoice: the first 8 bytes of md5('invoice-charge:<id>').
_CHARGE_LOCK_KEY = "('x' || substr(md5('invoice-charge:' || CAST(:id AS text)), 1, 16))::bit(64)::bigint"


def try_charge_lock(conn: Connection, invoice_id: int) -> bool:
    """A session-level advisory lock meaning "this process is charging invoice N", taken on a
    connection of its own (`conn`, held for the duration). Not a row lock and no open
    transaction: it is held across the provider call without blocking anyone, and a second
    runner that can't take it skips the invoice. Released by `release_charge_lock`, or by
    Postgres when the connection goes away (a crashed process can't leave it behind)."""
    value = conn.execute(text(f"SELECT pg_try_advisory_lock({_CHARGE_LOCK_KEY})"), {"id": invoice_id}).scalar_one()
    conn.commit()
    return bool(value)


def release_charge_lock(conn: Connection, invoice_id: int) -> None:
    conn.execute(text(f"SELECT pg_advisory_unlock({_CHARGE_LOCK_KEY})"), {"id": invoice_id})
    conn.commit()


@dataclass(frozen=True)
class InvoiceSummary:
    invoice: Invoice
    user_email: str
    order_number: str | None
    order_status: str | None
    tax_cents: int
    total_cents: int
    currency: str


_SUMMARY_SELECT = """
    SELECT i.id, i.user_id, i.period_start, i.period_end, i.status, i.subtotal_cents, i.order_id,
           i.finalized_at, i.created_at, u.email::text AS user_email, o.number AS order_number,
           o.status AS order_status, coalesce(o.tax_cents, 0) AS tax_cents,
           coalesce(o.total_cents, i.subtotal_cents) AS total_cents, coalesce(o.currency, 'USD') AS currency
      FROM invoices i
      JOIN users u ON u.id = i.user_id
      LEFT JOIN orders o ON o.id = i.order_id
"""


def _summary(r: Row[Any]) -> InvoiceSummary:
    return InvoiceSummary(
        invoice=_invoice(r),
        user_email=r.user_email,
        order_number=r.order_number,
        order_status=r.order_status,
        tax_cents=int(r.tax_cents),
        total_cents=int(r.total_cents),
        currency=str(r.currency).strip(),
    )


def list_invoices(
    session: Session, *, status: str | None, user_id: int | None, after_id: int | None, limit: int
) -> list[InvoiceSummary]:
    """Newest first by id (keyset)."""
    rows = session.execute(
        text(
            _SUMMARY_SELECT
            + """
             WHERE (CAST(:status AS text) IS NULL OR i.status = :status)
               AND (CAST(:uid AS bigint) IS NULL OR i.user_id = :uid)
               AND (CAST(:after AS bigint) IS NULL OR i.id < :after)
             ORDER BY i.id DESC
             LIMIT :limit
            """
        ),
        {"status": status, "uid": user_id, "after": after_id, "limit": limit},
    ).all()
    return [_summary(r) for r in rows]


def invoice_summary(session: Session, invoice_id: int) -> InvoiceSummary | None:
    row = session.execute(text(_SUMMARY_SELECT + " WHERE i.id = :id"), {"id": invoice_id}).one_or_none()
    return _summary(row) if row is not None else None


@dataclass(frozen=True)
class InvoiceLine:
    id: int
    meter_id: int
    meter_key: str
    meter_name: str
    unit: str
    quantity: int
    amount_cents: int
    tier_detail: list[dict[str, Any]]
    events_count: int


def _events_in(tier_detail: list[dict[str, Any]]) -> int:
    return sum(int(m.get("events", 0)) for m in tier_detail)


def invoice_lines(session: Session, invoice_id: int) -> list[InvoiceLine]:
    rows = session.execute(
        text(
            """
            SELECT l.id, l.meter_id, m.key AS meter_key, m.name AS meter_name, m.unit, l.quantity,
                   l.amount_cents, l.tier_detail
              FROM invoice_lines l JOIN meters m ON m.id = l.meter_id
             WHERE l.invoice_id = :inv
             ORDER BY l.id
            """
        ),
        {"inv": invoice_id},
    ).all()
    return [
        InvoiceLine(
            id=r.id,
            meter_id=r.meter_id,
            meter_key=r.meter_key,
            meter_name=r.meter_name,
            unit=r.unit,
            quantity=int(r.quantity),
            amount_cents=int(r.amount_cents),
            tier_detail=list(r.tier_detail),
            # Stored on the line when it was built from the claimed events: no scan of
            # usage_events by invoice_id (unindexed).
            events_count=_events_in(list(r.tier_detail)),
        )
        for r in rows
    ]


# ---------------------------------------------------------------- invoice orders


def insert_usage_item(
    session: Session,
    order_id: int,
    *,
    product_id: int,
    product_name: str,
    amount_cents: int,
    tax_cents: int,
    tax_rate_bps: int | None,
    tax_jurisdiction: str | None,
) -> int:
    """One order item per invoice line: price_kind 'usage', no price row, quantity 1 at the
    line amount. It never delivers a license key or a download (snapshot columns, C9)."""
    return int(
        session.execute(
            text(
                """
                INSERT INTO order_items (order_id, product_id, price_id, product_name, price_kind,
                                         unit_amount_cents, quantity, discount_cents, tax_cents,
                                         tax_rate_bps, tax_jurisdiction, line_total_cents,
                                         delivers_license_key, download_url)
                VALUES (:order_id, :product_id, NULL, :name, 'usage', :amount, 1, 0, :tax, :rate,
                        :jurisdiction, :line_total, false, NULL)
                RETURNING id
                """
            ),
            {
                "order_id": order_id,
                "product_id": product_id,
                "name": product_name,
                "amount": amount_cents,
                "tax": tax_cents,
                "rate": tax_rate_bps,
                "jurisdiction": tax_jurisdiction,
                "line_total": amount_cents + tax_cents,
            },
        ).scalar_one()
    )


def default_payment_method(session: Session, user_id: int, *, provider: str) -> str | None:
    """The provider id of the user's default saved card (not detached), if any."""
    value = session.execute(
        text(
            """
            SELECT provider_payment_method_id FROM payment_methods
             WHERE user_id = :uid AND is_default AND detached_at IS NULL AND provider = :provider
            """
        ),
        {"uid": user_id, "provider": provider},
    ).scalar()
    return str(value) if value is not None else None


def latest_billing_address(session: Session, user_id: int) -> dict[str, Any] | None:
    """The billing address snapshot on the user's most recent order that has one."""
    value = session.execute(
        text(
            """
            SELECT billing_address FROM orders
             WHERE user_id = :uid AND billing_address IS NOT NULL
             ORDER BY created_at DESC, id DESC
             LIMIT 1
            """
        ),
        {"uid": user_id},
    ).scalar()
    return dict(value) if value is not None else None
