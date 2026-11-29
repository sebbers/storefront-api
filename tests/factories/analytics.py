"""Factories for analytics tests: experiments, assignments, events, and the minimal orders,
refunds and subscriptions the dashboard metrics read. Rows are inserted directly; the commerce
and subscription flows that normally write them are other tracks' code."""

import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import ratelimit
from tests.factories import make_product


@pytest.fixture(autouse=False)
def fresh_rate_limits() -> Iterator[None]:
    ratelimit.reset()
    yield
    ratelimit.reset()


def mount_admin_routers(client: TestClient) -> None:
    """Mount the admin analytics routers if discovery didn't.

    Router discovery (pkgutil.walk_packages) only descends into regular packages, and
    app/api/admin/ has no __init__.py on main yet (it's outside this track's paths). Once it
    exists the probe below finds the routes already mounted and this does nothing."""
    probe = client.get("/api/v1/admin/metrics")
    if probe.status_code != 404:
        return
    from app.api.admin import experiments, metrics

    app: FastAPI = client.app  # type: ignore[assignment]
    app.include_router(experiments.router, prefix="/api/v1")
    app.include_router(metrics.router, prefix="/api/v1")
    app.openapi_schema = None


def make_experiment(
    db: Session,
    *,
    key: str = "exp",
    variants: list[dict[str, Any]] | None = None,
    status: str = "draft",
    started_at: datetime | None = None,
    stopped_at: datetime | None = None,
) -> int:
    variants = variants or [{"key": "control", "weight": 50}, {"key": "treatment", "weight": 50}]
    return int(
        db.execute(
            text(
                "INSERT INTO experiments (key, variants, status, started_at, stopped_at)"
                " VALUES (:key, CAST(:v AS jsonb), :status, :started, :stopped) RETURNING id"
            ),
            {"key": key, "v": json.dumps(variants), "status": status, "started": started_at, "stopped": stopped_at},
        ).scalar_one()
    )


def make_assignment(
    db: Session, experiment_id: int, visitor_id: str, variant: str, *, at: datetime, user_id: int | None = None
) -> None:
    db.execute(
        text(
            "INSERT INTO experiment_assignments (experiment_id, visitor_id, user_id, variant, assigned_at)"
            " VALUES (:e, :v, :u, :var, :at)"
        ),
        {"e": experiment_id, "v": visitor_id, "u": user_id, "var": variant, "at": at},
    )


def make_event(
    db: Session,
    visitor_id: str,
    name: str,
    *,
    at: datetime,
    user_id: int | None = None,
    properties: dict[str, Any] | None = None,
) -> int:
    return int(
        db.execute(
            text(
                "INSERT INTO events (visitor_id, user_id, name, properties, occurred_at)"
                " VALUES (:v, :u, :n, CAST(:p AS jsonb), :at) RETURNING id"
            ),
            {"v": visitor_id, "u": user_id, "n": name, "p": json.dumps(properties or {}), "at": at},
        ).scalar_one()
    )


def make_paid_order(
    db: Session,
    user_id: int,
    *,
    total_cents: int,
    paid_at: datetime | None,
    product_id: int | None = None,
    quantity: int = 1,
    status: str | None = None,
) -> int:
    """An order with one line for `total_cents` (no discount, no tax) and, when paid, a
    succeeded payment. paid_at=None makes a pending order."""
    if product_id is None:
        product_id, _ = make_product(db)
    status = status or ("paid" if paid_at else "pending")
    order_id = int(
        db.execute(
            text(
                "INSERT INTO orders (user_id, kind, status, subtotal_cents, total_cents, paid_at)"
                " VALUES (:u, 'checkout', :s, :t, :t, :p) RETURNING id"
            ),
            {"u": user_id, "s": status, "t": total_cents, "p": paid_at},
        ).scalar_one()
    )
    unit, rem = divmod(total_cents, quantity)
    assert rem == 0, "total must divide by quantity"
    db.execute(
        text(
            "INSERT INTO order_items (order_id, product_id, product_name, price_kind, unit_amount_cents, quantity,"
            " line_total_cents) VALUES (:o, :p, 'snapshot', 'one_time', :unit, :q, :t)"
        ),
        {"o": order_id, "p": product_id, "unit": unit, "q": quantity, "t": total_cents},
    )
    if paid_at is not None and total_cents > 0:
        db.execute(
            text(
                "INSERT INTO payments (order_id, provider, provider_payment_id, amount_cents, status)"
                " VALUES (:o, 'fake', :pid, :t, 'succeeded')"
            ),
            {"o": order_id, "pid": f"pi_{order_id}", "t": total_cents},
        )
    return order_id


def make_refund(db: Session, order_id: int, amount_cents: int, *, at: datetime, status: str = "succeeded") -> int:
    payment_id = db.execute(text("SELECT id FROM payments WHERE order_id = :o"), {"o": order_id}).scalar_one()
    return int(
        db.execute(
            text(
                "INSERT INTO refunds (payment_id, amount_cents, status, created_at)"
                " VALUES (:p, :a, :s, :at) RETURNING id"
            ),
            {"p": payment_id, "a": amount_cents, "s": status, "at": at},
        ).scalar_one()
    )


def make_subscription(
    db: Session,
    user_id: int,
    *,
    amount_cents: int,
    interval: str = "month",
    interval_count: int = 1,
    quantity: int = 1,
    history: list[tuple[str, datetime]],
) -> int:
    """A subscription whose status history is `history` [(to_status, at), ...]; its current
    status is the last entry. Writes the subscription_events the metrics read."""
    product_id, _ = make_product(db)
    price_id = int(
        db.execute(
            text(
                "INSERT INTO prices (product_id, amount_cents, kind, interval, interval_count)"
                " VALUES (:p, :a, 'recurring', :i, :ic) RETURNING id"
            ),
            {"p": product_id, "a": amount_cents, "i": interval, "ic": interval_count},
        ).scalar_one()
    )
    status, last_at = history[-1]
    start = history[0][1]
    sub_id = int(
        db.execute(
            text(
                "INSERT INTO subscriptions (user_id, product_id, price_id, quantity, status, current_period_start,"
                " current_period_end, anchor_day, ended_at, canceled_at)"
                " VALUES (:u, :p, :pr, :q, :s, :start, :end, :day, :ended, :ended) RETURNING id"
            ),
            {
                "u": user_id,
                "p": product_id,
                "pr": price_id,
                "q": quantity,
                "s": status,
                "start": start,
                "end": start + timedelta(days=30),
                "day": start.day,
                "ended": last_at if status == "canceled" else None,
            },
        ).scalar_one()
    )
    previous: str | None = None
    for to_status, at in history:
        db.execute(
            text(
                "INSERT INTO subscription_events (subscription_id, from_status, to_status, reason, created_at)"
                " VALUES (:s, :f, :t, 'test', :at)"
            ),
            {"s": sub_id, "f": previous, "t": to_status, "at": at},
        )
        previous = to_status
    return sub_id
