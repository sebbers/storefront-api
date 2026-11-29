"""Ledger test helpers: orders with tax and chosen line kinds, payments and refunds at chosen
times, paying/refunding through the real domain events, and reading postings back."""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.orm import Session

import app.handlers.ledger  # noqa: F401  (registers the ledger subscribers)
from app.events import emit
from tests.factories import make_product

DAY = datetime(2026, 3, 10, 12, 0, tzinfo=UTC)


def make_order(
    db: Session,
    user_id: int,
    *,
    net_cents: int,
    tax_cents: int = 0,
    kind: str = "checkout",
    price_kinds: list[str] | None = None,
    status: str = "paid",
) -> int:
    """An order whose total is net + tax, with one line per entry of `price_kinds`; the first
    line carries the whole amount (the others are free), which is all the ledger reads."""
    kinds = price_kinds or ["one_time"]
    paid_at = DAY if status in ("paid", "partially_refunded", "refunded") else None
    order_id = int(
        db.execute(
            text(
                "INSERT INTO orders (user_id, kind, status, subtotal_cents, tax_cents, total_cents, paid_at)"
                " VALUES (:u, :k, :s, :net, :tax, :total, :paid_at) RETURNING id"
            ),
            {
                "u": user_id,
                "k": kind,
                "s": status,
                "net": net_cents,
                "tax": tax_cents,
                "total": net_cents + tax_cents,
                "paid_at": paid_at,
            },
        ).scalar_one()
    )
    product_id, _ = make_product(db)
    for i, price_kind in enumerate(kinds):
        unit = net_cents if i == 0 else 0
        tax = tax_cents if i == 0 else 0
        db.execute(
            text(
                "INSERT INTO order_items (order_id, product_id, product_name, price_kind, unit_amount_cents,"
                " quantity, tax_cents, line_total_cents) VALUES (:o, :p, 'Line', :pk, :unit, 1, :tax, :total)"
            ),
            {"o": order_id, "p": product_id, "pk": price_kind, "unit": unit, "tax": tax, "total": unit + tax},
        )
    return order_id


def make_payment(
    db: Session,
    order_id: int,
    amount_cents: int,
    *,
    at: datetime = DAY,
    provider: str = "fake",
    status: str = "succeeded",
) -> int:
    """A payments row, inserted directly (no event, so nothing is posted)."""
    return int(
        db.execute(
            text(
                "INSERT INTO payments (order_id, provider, provider_payment_id, amount_cents, status,"
                " created_at, updated_at) VALUES (:o, :prov, :pid, :amt, :s, :at, :at) RETURNING id"
            ),
            {
                "o": order_id,
                "prov": provider,
                "pid": f"pi_{uuid.uuid4().hex[:16]}",
                "amt": amount_cents,
                "s": status,
                "at": at,
            },
        ).scalar_one()
    )


def make_refund(
    db: Session, payment_id: int, amount_cents: int, *, at: datetime = DAY, status: str = "succeeded"
) -> int:
    return int(
        db.execute(
            text(
                "INSERT INTO refunds (payment_id, amount_cents, status, provider_refund_id, created_at, updated_at)"
                " VALUES (:p, :a, :s, :rid, :at, :at) RETURNING id"
            ),
            {"p": payment_id, "a": amount_cents, "s": status, "rid": f"re_{uuid.uuid4().hex[:16]}", "at": at},
        ).scalar_one()
    )


def pay(db: Session, order_id: int, amount_cents: int, **kw: Any) -> int:
    """Insert a succeeded payment and emit payment.succeeded, as a webhook or renewal does."""
    payment_id = make_payment(db, order_id, amount_cents, **kw)
    emit(db, "payment.succeeded", payment_id=payment_id, order_id=order_id)
    return payment_id


def refund(db: Session, payment_id: int, amount_cents: int, *, reported_cents: int | None = None, **kw: Any) -> int:
    refund_id = make_refund(db, payment_id, amount_cents, **kw)
    order_id = db.execute(text("SELECT order_id FROM payments WHERE id = :id"), {"id": payment_id}).scalar_one()
    emit(
        db,
        "refund.succeeded",
        refund_id=refund_id,
        payment_id=payment_id,
        order_id=order_id,
        amount_cents=amount_cents if reported_cents is None else reported_cents,
    )
    return refund_id


def entries(db: Session, source_type: str, source_id: int) -> dict[str, int]:
    """account code -> signed amount for the source's transaction."""
    rows = db.execute(
        text(
            """
            SELECT a.code, e.amount_cents FROM ledger_entries e
              JOIN ledger_transactions t ON t.id = e.transaction_id
              JOIN ledger_accounts a ON a.id = e.account_id
             WHERE t.source_type = :t AND t.source_id = :id
            """
        ),
        {"t": source_type, "id": source_id},
    ).all()
    out: dict[str, int] = {}
    for r in rows:
        out[r.code] = out.get(r.code, 0) + int(r.amount_cents)
    return out


def transaction_count(db: Session, source_type: str | None = None) -> int:
    return int(
        db.execute(
            text("SELECT count(*) FROM ledger_transactions WHERE CAST(:t AS text) IS NULL OR source_type = :t"),
            {"t": source_type},
        ).scalar_one()
    )


def check_balances_now(db: Session) -> None:
    """Fire the deferred balance trigger now. The rollback-per-test fixture never really
    commits, so without this the commit-time check would never run in integration tests."""
    db.execute(text("SET CONSTRAINTS ledger_entries_balance IMMEDIATE"))
    db.execute(text("SET CONSTRAINTS ledger_entries_balance DEFERRED"))


def audits(db: Session, action: str) -> list[Any]:
    return list(db.execute(text("SELECT * FROM audit_log WHERE action = :a ORDER BY id"), {"a": action}).all())
