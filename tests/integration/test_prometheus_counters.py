"""Job queue collector (SQL at scrape time) and the business counters fed by domain events,
which only move once the transaction that caused them commits."""

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from prometheus_client import CollectorRegistry
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import prometheus
from app.clock import FrozenClock
from app.events import emit
from app.repositories import orders as orders_repo
from app.services import fulfilment
from tests.factories import make_product, make_user
from tests.factories.ledger import make_payment, make_refund
from tests.factories.platform import make_order

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def counter(name: str, **labels: str) -> float:
    return prometheus.REGISTRY.get_sample_value(name, labels) or 0.0


# ---------------------------------------------------------------- job queue collector


def _job(db: Session, kind: str, status: str, run_at: datetime) -> None:
    db.execute(
        text(
            """
            INSERT INTO jobs (kind, status, run_at, locked_until, locked_by)
            VALUES (:k, :s, :r, CASE WHEN :s = 'running' THEN CAST(:r AS timestamptz) + interval '1 minute' END,
                    CASE WHEN :s = 'running' THEN 'w' END)
            """
        ),
        {"k": kind, "s": status, "r": run_at},
    )


def _registry_for(db: Session, clock: FrozenClock) -> CollectorRegistry:
    @contextmanager
    def sessions() -> Iterator[Session]:
        with db.begin_nested():  # the collector's SET LOCAL and rollback stay inside this
            yield db

    registry = CollectorRegistry()
    registry.register(prometheus.JobQueueCollector(sessions, clock))
    return registry


def test_collector_counts_by_kind_and_status_and_measures_lag(db: Session) -> None:
    db.execute(text("DELETE FROM jobs"))
    _job(db, "send_email", "queued", NOW - timedelta(seconds=90))
    _job(db, "send_email", "queued", NOW - timedelta(seconds=5))
    _job(db, "send_email", "queued", NOW + timedelta(hours=1))
    _job(db, "renew_subscription", "queued", NOW - timedelta(seconds=30))
    _job(db, "renew_subscription", "running", NOW)
    _job(db, "process_webhook", "dead", NOW - timedelta(days=1))
    _job(db, "process_webhook", "succeeded", NOW - timedelta(days=1))
    reg = _registry_for(db, FrozenClock(NOW))

    def g(name: str, **labels: str) -> float | None:
        return reg.get_sample_value(name, labels)

    assert g("storefront_jobs_scrape_error") == 0
    assert g("storefront_jobs", kind="send_email", status="queued") == 3
    assert g("storefront_jobs", kind="renew_subscription", status="queued") == 1
    assert g("storefront_jobs", kind="renew_subscription", status="running") == 1
    assert g("storefront_jobs", kind="process_webhook", status="dead") == 1
    assert g("storefront_jobs", kind="process_webhook", status="succeeded") is None
    assert g("storefront_jobs_oldest_queued_age_seconds", kind="send_email") == pytest.approx(90)
    assert g("storefront_jobs_oldest_queued_age_seconds", kind="renew_subscription") == pytest.approx(30)
    assert g("storefront_jobs_oldest_queued_age_seconds", kind="process_webhook") is None


def test_collector_with_empty_queue(db: Session) -> None:
    db.execute(text("DELETE FROM jobs"))
    reg = _registry_for(db, FrozenClock(NOW))
    assert reg.get_sample_value("storefront_jobs_scrape_error") == 0
    assert reg.get_sample_value("storefront_jobs", {"kind": "send_email", "status": "queued"}) is None


def test_collector_failure_never_fails_the_scrape() -> None:
    @contextmanager
    def broken() -> Iterator[Session]:
        raise ConnectionError("database down")
        yield  # pragma: no cover

    registry = CollectorRegistry()
    registry.register(prometheus.JobQueueCollector(broken, FrozenClock(NOW)))
    assert registry.get_sample_value("storefront_jobs_scrape_error") == 1
    assert b"storefront_jobs_scrape_error 1.0" in prometheus.render(registry)


# ---------------------------------------------------------------- business counters


def _order(db: Session, *, total: int = 4200, kind: str = "checkout", status: str = "pending") -> int:
    uid = make_user(db)
    pid, _ = make_product(db)
    order_id, _ = make_order(db, uid, [(pid, "Thing", total, 1)], kind=kind, status=status)
    return order_id


def test_order_paid_counts_after_commit(db: Session) -> None:
    order_id = _order(db, total=4200, kind="renewal")
    paid, revenue = (
        counter("storefront_orders_paid_total", kind="renewal"),
        counter("storefront_revenue_cents_total", currency="USD", kind="renewal"),
    )
    emit(db, "order.paid", order_id=order_id, user_id=0)
    # Not yet: the transaction could still roll back.
    assert counter("storefront_orders_paid_total", kind="renewal") == paid
    db.commit()
    assert counter("storefront_orders_paid_total", kind="renewal") == paid + 1
    assert counter("storefront_revenue_cents_total", currency="USD", kind="renewal") == revenue + 4200


def test_order_paid_rolled_back_is_not_counted(db: Session) -> None:
    order_id = _order(db, kind="invoice")
    db.commit()
    before = counter("storefront_orders_paid_total", kind="invoice")
    emit(db, "order.paid", order_id=order_id, user_id=0)
    db.rollback()
    db.commit()  # a later, unrelated commit must not resurrect it
    assert counter("storefront_orders_paid_total", kind="invoice") == before


def test_savepoint_release_does_not_apply_early(db: Session) -> None:
    order_id = _order(db, kind="redemption", total=0)
    before = counter("storefront_orders_paid_total", kind="redemption")
    emit(db, "order.paid", order_id=order_id, user_id=0)
    with db.begin_nested():
        pass
    assert counter("storefront_orders_paid_total", kind="redemption") == before
    db.commit()
    assert counter("storefront_orders_paid_total", kind="redemption") == before + 1


def test_paying_twice_counts_once(db: Session) -> None:
    """mark_order_paid emits order.paid only on the transition, so a redelivered webhook or a
    rerun job never double-counts revenue."""
    order_id = _order(db, total=1500)
    before = counter("storefront_revenue_cents_total", currency="USD", kind="checkout")
    for _ in range(2):
        order = orders_repo.lock(db, order_id)
        assert order is not None
        fulfilment.mark_order_paid(db, order, now=NOW, payment_id=None)
        db.commit()
    assert counter("storefront_revenue_cents_total", currency="USD", kind="checkout") == before + 1500


def test_refund_counters(db: Session) -> None:
    order_id = _order(db, total=5000, status="paid")
    n, cents = (
        counter("storefront_refunds_total", currency="USD"),
        counter("storefront_refunded_cents_total", currency="USD"),
    )
    full = counter("storefront_orders_refunded_total", fully="false")
    # Real payment and refund rows: the ledger track's refund.succeeded subscriber posts the
    # refund in this transaction and raises (rolling the emitter back) if the row is missing.
    payment_id = make_payment(db, order_id, 5000)
    refund_id = make_refund(db, payment_id, 1250)
    emit(db, "refund.succeeded", refund_id=refund_id, payment_id=payment_id, order_id=order_id, amount_cents=1250)
    emit(db, "order.refunded", order_id=order_id, fully=False)
    db.commit()
    assert counter("storefront_refunds_total", currency="USD") == n + 1
    assert counter("storefront_refunded_cents_total", currency="USD") == cents + 1250
    assert counter("storefront_orders_refunded_total", fully="false") == full + 1


def test_unknown_order_is_ignored(db: Session) -> None:
    before = counter("storefront_orders_paid_total", kind="checkout")
    emit(db, "order.paid", order_id=-1, user_id=0)
    db.commit()
    assert counter("storefront_orders_paid_total", kind="checkout") == before


def test_subscribers_are_registered() -> None:
    from app.events import subscribers
    from app.handlers import metrics as handlers

    assert handlers.count_order_paid in subscribers("order.paid")
    assert handlers.count_refund in subscribers("refund.succeeded")
    assert handlers.count_order_refunded in subscribers("order.refunded")
