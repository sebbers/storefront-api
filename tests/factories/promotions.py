"""Promotions test helpers: discounts, product scopes, redeem codes, admin login."""

import threading
import time
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from itertools import count
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import Connection, text
from sqlalchemy.orm import Session

from app import events
from app.db import get_engine, new_session
from tests.factories import login, make_user

_seq = count(1)


def make_discount(
    db: Session,
    *,
    code: str | None = None,
    kind: str = "percent",
    percent_off: int | None = None,
    amount_off_cents: int | None = None,
    product_ids: list[int] | None = None,
    **fields: Any,
) -> int:
    """Insert a discount directly. Defaults to 10% off everything, active, unlimited."""
    if kind == "percent" and percent_off is None:
        percent_off = 10
    if kind == "amount" and amount_off_cents is None:
        amount_off_cents = 500
    values: dict[str, Any] = {
        "code": code or f"CODE{next(_seq)}",
        "kind": kind,
        "percent_off": percent_off,
        "amount_off_cents": amount_off_cents,
        **fields,
    }
    columns = ", ".join(values)
    params = ", ".join(f":{k}" for k in values)
    discount_id = int(
        db.execute(text(f"INSERT INTO discounts ({columns}) VALUES ({params}) RETURNING id"), values).scalar_one()
    )
    for pid in product_ids or []:
        db.execute(
            text("INSERT INTO discount_products (discount_id, product_id) VALUES (:d, :p)"),
            {"d": discount_id, "p": pid},
        )
    return discount_id


def discount_row(db: Session, discount_id: int) -> Any:
    return db.execute(text("SELECT * FROM discounts WHERE id = :id"), {"id": discount_id}).one()


def make_order(db: Session, user_id: int, *, discount_id: int | None = None, total_cents: int = 1000) -> int:
    """A bare pending checkout order (no items), for redemption bookkeeping tests."""
    return int(
        db.execute(
            text(
                "INSERT INTO orders (user_id, kind, subtotal_cents, total_cents, discount_id)"
                " VALUES (:u, 'checkout', :t, :t, :d) RETURNING id"
            ),
            {"u": user_id, "t": total_cents, "d": discount_id},
        ).scalar_one()
    )


def make_redeem_code(db: Session, price_id: int, *, code: str | None = None, batch: str = "test-batch") -> str:
    from app.services.redemptions import generate_code

    code = code or generate_code()
    db.execute(
        text("INSERT INTO redeem_codes (code, price_id, batch) VALUES (:c, :p, :b)"),
        {"c": code, "p": price_id, "b": batch},
    )
    return code


def login_admin(client: TestClient, db: Session) -> int:
    admin = make_user(db, role="admin")
    login(client, db, admin)
    return admin


def audit_rows(db: Session, action: str) -> list[Any]:
    return list(db.execute(text("SELECT * FROM audit_log WHERE action = :a ORDER BY id"), {"a": action}).all())


def idem_key() -> str:
    return f"redeem-{uuid.uuid4().hex}"


NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def _start_subscription(session: Session, *, order_id: int, user_id: int) -> None:
    """Stand-in for the subscriptions track's order.paid subscriber: a paid order for a
    recurring price starts a live subscription, unless this transaction can already see one
    (a plain check, like any subscriber would make; the unique index is the real guard)."""
    session.execute(
        text(
            """
            INSERT INTO subscriptions (user_id, product_id, price_id, status, current_period_start,
                                       current_period_end, anchor_day)
            SELECT o.user_id, i.product_id, i.price_id, 'active', o.paid_at, o.paid_at + interval '1 month',
                   extract(day FROM o.paid_at)::int
              FROM orders o JOIN order_items i ON i.order_id = o.id
             WHERE o.id = :o AND i.price_kind = 'recurring'
               AND NOT EXISTS (SELECT 1 FROM subscriptions s WHERE s.user_id = o.user_id
                                 AND s.product_id = i.product_id AND s.status IN ('trialing', 'active', 'past_due'))
            """
        ),
        {"o": order_id},
    )


@contextmanager
def subscription_subscriber() -> Iterator[None]:
    """Register _start_subscription on order.paid for the duration of a test."""
    events.on("order.paid")(_start_subscription)
    try:
        yield
    finally:
        events._subscribers["order.paid"].remove(_start_subscription)


# ---------------------------------------------------------------- concurrency


def _blocked_sessions(conn: Connection) -> int:
    return int(
        conn.execute(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                " AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
            )
        ).scalar_one()
    )


def race(work: list[Callable[[Session], object]]) -> tuple[list[object], list[BaseException]]:
    """Run each function in its own thread and transaction, all starting together. A worker
    commits only once every other worker has either finished its work too or is blocked on a
    row lock (seen in pg_stat_activity), so the transactions provably overlap: the losers are
    waiting on the winner's lock, not running after it. (A plain "everyone finished" barrier
    would deadlock here, since the losers can't finish while the winner holds the lock.)"""
    n = len(work)
    start = threading.Barrier(n, timeout=30)
    done = [0]
    guard = threading.Lock()
    results: list[object] = []
    errors: list[BaseException] = []

    def wait_for_overlap() -> None:
        deadline = time.monotonic() + 30
        with get_engine().connect() as conn:
            while time.monotonic() < deadline:
                with guard:
                    pending = n - done[0]
                if pending == 0 or _blocked_sessions(conn) >= pending:
                    return
                conn.rollback()
                time.sleep(0.01)
        raise TimeoutError("the other transactions neither finished nor blocked")

    def worker(fn: Callable[[Session], object]) -> None:
        try:
            with new_session() as s:
                start.wait()
                try:
                    out = fn(s)
                finally:
                    with guard:
                        done[0] += 1
                wait_for_overlap()
                s.commit()
                results.append(out)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(fn,)) for fn in work]
    for t in threads:
        t.start()
    for t in threads:
        t.join(90)
    return results, errors
