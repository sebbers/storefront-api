"""Admin-ops factories: orders with chosen numbers/totals/times, payments, refunds, webhook
events and jobs, inserted directly so tests control every column."""

import json
import uuid
from datetime import UTC, datetime
from itertools import count
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from tests.factories import login, make_product, make_user

_seq = count(1)
T0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
PAID = ("paid", "partially_refunded", "refunded")


def make_order(
    db: Session,
    user_id: int,
    *,
    number: str | None = None,
    status: str = "paid",
    kind: str = "checkout",
    total_cents: int = 1000,
    created_at: datetime | None = None,
    product: tuple[int, int] | None = None,
    quantity: int = 1,
) -> int:
    """An order with one item of `total_cents` (no discount or tax). Returns its id."""
    created = created_at or T0
    order_id = int(
        db.execute(
            text(
                """
                INSERT INTO orders (number, user_id, kind, status, subtotal_cents, total_cents, paid_at, created_at)
                VALUES (coalesce(:number, 'SF-' || nextval('order_number_seq')), :uid, :kind, :status,
                        :total, :total, :paid_at, :created)
                RETURNING id
                """
            ),
            {
                "number": number,
                "uid": user_id,
                "kind": kind,
                "status": status,
                "total": total_cents,
                "paid_at": created if status in PAID else None,
                "created": created,
            },
        ).scalar_one()
    )
    product_id, price_id = product or make_product(db, amount_cents=total_cents)
    unit, rem = divmod(total_cents, quantity)
    assert rem == 0
    db.execute(
        text(
            """
            INSERT INTO order_items (order_id, product_id, price_id, product_name, price_kind,
                                     unit_amount_cents, quantity, line_total_cents)
            VALUES (:oid, :pid, :price, 'Snapshot name', 'one_time', :unit, :qty, :total)
            """
        ),
        {"oid": order_id, "pid": product_id, "price": price_id, "unit": unit, "qty": quantity, "total": total_cents},
    )
    return order_id


def order_number(db: Session, order_id: int) -> str:
    return str(db.execute(text("SELECT number FROM orders WHERE id = :id"), {"id": order_id}).scalar_one())


def make_payment(
    db: Session,
    order_id: int,
    *,
    amount_cents: int = 1000,
    status: str = "succeeded",
    intent_id: str | None = None,
    created_at: datetime | None = None,
) -> tuple[int, str]:
    """Returns (payment_id, provider_payment_id)."""
    pid = intent_id or f"pi_{uuid.uuid4().hex[:16]}"
    payment_id = int(
        db.execute(
            text(
                "INSERT INTO payments (order_id, provider, provider_payment_id, amount_cents, status, created_at)"
                " VALUES (:oid, 'fake', :pid, :amt, :status, :created) RETURNING id"
            ),
            {"oid": order_id, "pid": pid, "amt": amount_cents, "status": status, "created": created_at or T0},
        ).scalar_one()
    )
    return payment_id, pid


def make_refund(
    db: Session,
    payment_id: int,
    *,
    amount_cents: int,
    status: str = "succeeded",
    created_at: datetime | None = None,
    provider_refund_id: str | None = None,
) -> int:
    return int(
        db.execute(
            text(
                "INSERT INTO refunds (payment_id, amount_cents, status, reason, created_at, provider_refund_id)"
                " VALUES (:pid, :amt, :status, 'requested_by_customer', :created, :prid) RETURNING id"
            ),
            {
                "pid": payment_id,
                "amt": amount_cents,
                "status": status,
                "created": created_at or T0,
                "prid": provider_refund_id,
            },
        ).scalar_one()
    )


def make_webhook_event(
    db: Session,
    *,
    type: str = "payment_intent.succeeded",
    object_id: str | None = None,
    provider: str = "stripe",
    processed_at: datetime | None = None,
    last_error: str | None = None,
    received_at: datetime | None = None,
    payload: dict[str, Any] | None = None,
) -> int:
    event_id = f"evt_{uuid.uuid4().hex[:16]}"
    body = payload or {"id": event_id, "type": type, "data": {"object": {"id": object_id or f"pi_{next(_seq)}"}}}
    return int(
        db.execute(
            text(
                """
                INSERT INTO webhook_events (provider, event_id, type, payload, received_at, processed_at, last_error)
                VALUES (:provider, :eid, :type, CAST(:payload AS jsonb), :received, :processed, :err)
                RETURNING id
                """
            ),
            {
                "provider": provider,
                "eid": event_id,
                "type": type,
                "payload": json.dumps(body),
                "received": received_at or T0,
                "processed": processed_at,
                "err": last_error,
            },
        ).scalar_one()
    )


def make_job(
    db: Session,
    *,
    kind: str = "send_email",
    status: str = "queued",
    run_at: datetime | None = None,
    attempts: int = 0,
    last_error: str | None = None,
    payload: dict[str, Any] | None = None,
) -> int:
    running = status == "running"
    return int(
        db.execute(
            text(
                """
                INSERT INTO jobs (kind, payload, status, run_at, attempts, last_error, locked_by, locked_until)
                VALUES (:kind, CAST(:payload AS jsonb), :status, :run_at, :attempts, :err,
                        CASE WHEN :running THEN 'w1' END,
                        CASE WHEN :running THEN CAST(:run_at AS timestamptz) + interval '1 minute' END)
                RETURNING id
                """
            ),
            {
                "kind": kind,
                "payload": json.dumps(payload or {}),
                "status": status,
                "run_at": run_at or T0,
                "attempts": attempts,
                "err": last_error,
                "running": running,
            },
        ).scalar_one()
    )


def audit_rows(db: Session, action: str) -> list[Any]:
    return list(db.execute(text("SELECT * FROM audit_log WHERE action = :a ORDER BY id"), {"a": action}).all())


def login_admin(client: TestClient, db: Session) -> int:
    """Log the test client in as a new admin; returns the admin's user id."""
    user_id = make_user(db, role="admin", email=f"admin{next(_seq)}@ops.example.com", name="Ada Admin")
    login(client, db, user_id)
    return user_id
