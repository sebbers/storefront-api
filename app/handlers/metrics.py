"""Business counters for Prometheus (app/prometheus.py), fed by domain events.

Subscribers run inside the emitter's transaction, which may still roll back (a later step
fails, the job retries). So a subscriber never touches a counter directly: it reads what it
needs, queues the increment on the Session, and the increment is applied only after that
Session commits. A rollback discards it. A paid order is counted once per commit that paid
it: the order.paid event fires only on the transition, never on a redelivered webhook.
"""

from collections.abc import Callable
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session

from app import prometheus
from app.events import on
from app.repositories import orders as orders_repo

_PENDING = "metrics.pending"

Increment = Callable[[], None]


def defer(session: Session, increment: Increment) -> None:
    """Apply `increment` once `session` commits; drop it if the session rolls back."""
    session.info.setdefault(_PENDING, []).append(increment)


# Releasing or rolling back a SAVEPOINT (begin_nested) fires these events too; only the
# outermost transaction decides. (An increment queued inside a savepoint that rolls back
# while the outer transaction commits is still counted; emitters don't emit in savepoints.)


@event.listens_for(Session, "after_commit")
def _apply_pending(session: Session) -> None:
    if session.in_nested_transaction():
        return
    for increment in session.info.pop(_PENDING, []):
        increment()


@event.listens_for(Session, "after_rollback")
def _drop_pending(session: Session) -> None:
    if session.in_nested_transaction():
        return
    session.info.pop(_PENDING, None)


def _order_facts(session: Session, order_id: int) -> tuple[str, str, int] | None:
    order = orders_repo.get(session, order_id)
    if order is None:
        return None
    return order.currency.strip(), order.kind, order.total_cents


@on("order.paid")
def count_order_paid(session: Session, *, order_id: int, **_: Any) -> None:
    found = _order_facts(session, order_id)
    if found is None:
        return
    currency, kind, total_cents = found

    def increment() -> None:
        prometheus.ORDERS_PAID.labels(kind).inc()
        prometheus.REVENUE_CENTS.labels(currency, kind).inc(total_cents)

    defer(session, increment)


@on("refund.succeeded")
def count_refund(session: Session, *, order_id: int, amount_cents: int, **_: Any) -> None:
    found = _order_facts(session, order_id)
    currency = found[0] if found is not None else "USD"
    amount = int(amount_cents)

    def increment() -> None:
        prometheus.REFUNDS.labels(currency).inc()
        prometheus.REFUNDED_CENTS.labels(currency).inc(amount)

    defer(session, increment)


@on("order.refunded")
def count_order_refunded(session: Session, *, fully: bool, **_: Any) -> None:
    label = "true" if fully else "false"
    defer(session, lambda: prometheus.ORDERS_REFUNDED.labels(label).inc())
