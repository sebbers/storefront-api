"""Usage-billing test helpers: meters, raw usage events, saved cards, billing addresses."""

import json
import uuid
from datetime import datetime
from itertools import count
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

from tests.factories import make_product

_seq = count(1)

# 1,000 free, then 2c each up to 10,000, then 1c each.
STANDARD_TIERS: list[dict[str, Any]] = [
    {"up_to": 1000, "unit_cents": 0},
    {"up_to": 10_000, "unit_cents": 2},
    {"up_to": None, "unit_cents": 1},
]
FLAT_10C: list[dict[str, Any]] = [{"up_to": None, "unit_cents": 10}]


def make_meter(
    db: Session,
    *,
    key: str | None = None,
    name: str = "API calls",
    unit: str = "call",
    aggregation: str = "sum",
    tiers: list[dict[str, Any]] | None = None,
    active: bool = True,
    product_id: int | None = None,
    product_name: str | None = None,
) -> int:
    if product_id is None:
        product_id, _ = make_product(
            db, name=product_name or f"Metered API {next(_seq)}", kind="recurring", interval="month"
        )
    return int(
        db.execute(
            text(
                "INSERT INTO meters (product_id, key, name, unit, aggregation, tiers, active)"
                " VALUES (:p, :k, :n, :u, :a, CAST(:t AS jsonb), :active) RETURNING id"
            ),
            {
                "p": product_id,
                "k": key or f"meter.n{next(_seq)}",
                "n": name,
                "u": unit,
                "a": aggregation,
                "t": json.dumps(tiers if tiers is not None else FLAT_10C),
                "active": active,
            },
        ).scalar_one()
    )


def add_event(
    db: Session, user_id: int, meter_id: int, quantity: int, occurred_at: datetime, key: str | None = None
) -> int:
    """Insert a usage event directly (bypassing the ingestion window checks)."""
    return int(
        db.execute(
            text(
                "INSERT INTO usage_events (meter_id, user_id, quantity, occurred_at, idempotency_key)"
                " VALUES (:m, :u, :q, :t, :k) RETURNING id"
            ),
            {"m": meter_id, "u": user_id, "q": quantity, "t": occurred_at, "k": key or f"evt-{uuid.uuid4().hex}"},
        ).scalar_one()
    )


def add_card(  # provider_payment_method_id is UNIQUE: one user per FakeProvider card id per test
    db: Session, user_id: int, pm: str = "pm_card_visa", *, default: bool = True, provider: str = "fake"
) -> int:
    return int(
        db.execute(
            text(
                "INSERT INTO payment_methods (user_id, provider, provider_payment_method_id, brand, last4, is_default)"
                " VALUES (:u, :prov, :pm, 'visa', '4242', :d) RETURNING id"
            ),
            {"u": user_id, "prov": provider, "pm": pm, "d": default},
        ).scalar_one()
    )


def invoices_of(db: Session, user_id: int) -> list[Any]:
    return list(db.execute(text("SELECT * FROM invoices WHERE user_id = :u ORDER BY id"), {"u": user_id}).all())


def lines_of(db: Session, invoice_id: int) -> list[Any]:
    return list(
        db.execute(text("SELECT * FROM invoice_lines WHERE invoice_id = :i ORDER BY id"), {"i": invoice_id}).all()
    )


def order_of(db: Session, order_id: int) -> Any:
    return db.execute(text("SELECT * FROM orders WHERE id = :o"), {"o": order_id}).one()


def items_of(db: Session, order_id: int) -> list[Any]:
    return list(db.execute(text("SELECT * FROM order_items WHERE order_id = :o ORDER BY id"), {"o": order_id}).all())


def payments_of(db: Session, order_id: int) -> list[Any]:
    return list(db.execute(text("SELECT * FROM payments WHERE order_id = :o ORDER BY id"), {"o": order_id}).all())
