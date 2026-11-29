"""Dashboard metrics on a small hand-built dataset.

Range: 2026-03-01 .. 2026-03-03 (UTC). March 2 has no sales at all, so revenue_by_day must
fill it with zeros. Expected values are computed by hand in the comments."""

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy.orm import Session

from app.errors import AppError
from app.services import metrics
from tests.factories import make_product, make_user
from tests.factories.analytics import make_event, make_paid_order, make_refund, make_subscription

START, END = date(2026, 3, 1), date(2026, 3, 3)


def at(day: int, hour: int = 12, minute: int = 0, second: int = 0, month: int = 3) -> datetime:
    return datetime(2026, month, day, hour, minute, second, tzinfo=UTC)


@pytest.fixture
def dataset(db: Session) -> dict[str, int]:
    uid = make_user(db)
    p1, _ = make_product(db, name="Alpha")
    p2, _ = make_product(db, name="Beta")

    # --- Orders ---
    a = make_paid_order(db, uid, total_cents=5000, paid_at=at(1, 10), product_id=p1)
    make_paid_order(db, uid, total_cents=3000, paid_at=at(1, 23, 59, 59), product_id=p2, quantity=2)
    make_paid_order(db, uid, total_cents=9999, paid_at=None, product_id=p1)  # pending: excluded
    make_paid_order(db, uid, total_cents=2000, paid_at=at(28, 23, 59, 59, month=2), product_id=p2)  # before
    make_paid_order(db, uid, total_cents=2000, paid_at=at(3, 8), product_id=p1)
    make_paid_order(db, uid, total_cents=1000, paid_at=at(4, 0), product_id=p2)  # after (to is inclusive)
    # Refunds on order A, all on March 3: only the succeeded one counts.
    make_refund(db, a, 1500, at=at(3, 9))
    make_refund(db, a, 500, at=at(3, 9), status="failed")
    make_refund(db, a, 400, at=at(3, 9), status="pending")
    # Day 1: 2 orders, 8000 gross. Day 2: nothing. Day 3: 1 order, 2000 gross, 1500 refunded.

    # --- Subscriptions (history is what the per-day and churn numbers read) ---
    feb = at(1, month=2)
    make_subscription(db, uid, amount_cents=1000, quantity=2, history=[("active", feb)])  # S1: 2000/mo
    make_subscription(db, uid, amount_cents=9999, interval="year", history=[("active", at(15, month=2))])  # 833
    make_subscription(db, uid, amount_cents=500, history=[("active", feb), ("canceled", at(2, 12))])  # S3 churns
    make_subscription(
        db, uid, amount_cents=1500, history=[("trialing", at(20, month=2)), ("active", at(2, 10))]
    )  # S4: paying from Mar 2
    make_subscription(
        db, uid, amount_cents=700, history=[("active", feb), ("past_due", at(28, month=2))]
    )  # S5: past_due still counts
    make_subscription(
        db, uid, amount_cents=3000, interval_count=3, history=[("active", at(5))]
    )  # S6: quarterly, 1000/mo, starts after the range
    make_subscription(
        db, uid, amount_cents=800, history=[("active", at(1, 6)), ("canceled", at(3, 10))]
    )  # S7: started inside the period: not cohort churn
    # MRR = 2000 + round(9999/12 = 833.25) + 1500 + 700 + 1000 = 6033 (S3, S7 canceled)

    # --- Funnel events ---
    for name, minute in (("page_view", 0), ("add_to_cart", 1), ("checkout_started", 2), ("order_paid", 3)):
        make_event(db, "v1", name, at=at(1, 9, minute))
    make_event(db, "v2", "page_view", at=at(2, 9))
    make_event(db, "v2", "add_to_cart", at=at(2, 9, 5))
    make_event(db, "v3", "add_to_cart", at=at(2, 9))  # cart BEFORE the first page view
    make_event(db, "v3", "page_view", at=at(2, 9, 5))
    make_event(db, "v4", "page_view", at=at(3, 9))
    make_event(db, "v4", "checkout_started", at=at(3, 9, 5))  # skipped the cart
    make_event(db, "v5", "page_view", at=at(27, month=2))  # viewed before the range
    make_event(db, "v5", "add_to_cart", at=at(1, 9))
    make_event(db, "v6", "product_view", at=at(1, 9))  # not a funnel step
    return {"p1": p1, "p2": p2}


def test_revenue_by_day_fills_the_empty_day_and_nets_refunds(db: Session, dataset: dict[str, int]) -> None:
    d = metrics.dashboard(db, start=START, end=END, now=at(10))
    assert [(x.day, x.orders, x.gross_cents, x.refunds_cents, x.net_cents) for x in d.days] == [
        (date(2026, 3, 1), 2, 8000, 0, 8000),
        (date(2026, 3, 2), 0, 0, 0, 0),
        (date(2026, 3, 3), 1, 2000, 1500, 500),
    ]
    assert [x.cumulative_net_cents for x in d.days] == [8000, 8000, 8500]
    assert (d.totals.orders, d.totals.gross_cents, d.totals.refunds_cents, d.totals.net_cents) == (3, 10000, 1500, 8500)
    assert (d.refunds.count, d.refunds.total_cents) == (1, 1500)


def test_mrr_normalizes_intervals_and_quantity(db: Session, dataset: dict[str, int]) -> None:
    d = metrics.dashboard(db, start=START, end=END, now=at(10))
    assert d.mrr.mrr_cents == 6033
    assert d.mrr.paying_subscriptions == 5


def test_active_subscriptions_over_time(db: Session, dataset: dict[str, int]) -> None:
    d = metrics.dashboard(db, start=START, end=END, now=at(10))
    # End of Mar 1: S1 S2 S3 S5 S7. End of Mar 2: S3 out, S4 in. End of Mar 3: S7 out.
    assert [x.active_subscriptions for x in d.days] == [5, 5, 4]


def test_churn_is_cohort_based(db: Session, dataset: dict[str, int]) -> None:
    d = metrics.dashboard(db, start=START, end=END, now=at(10))
    # Paying at Mar 1 00:00: S1 S2 S3 S5. Of those, S3 canceled. S7 also canceled but joined later.
    assert (d.churn.active_at_start, d.churn.churned) == (4, 1)
    assert d.churn_rate == 0.25


def test_top_products(db: Session, dataset: dict[str, int]) -> None:
    d = metrics.dashboard(db, start=START, end=END, now=at(10))
    assert [(p.rank, p.product_id, p.name, p.units, p.orders, p.revenue_cents) for p in d.top_products] == [
        (1, dataset["p1"], "Alpha", 2, 2, 7000),
        (2, dataset["p2"], "Beta", 2, 1, 3000),
    ]


def test_funnel_is_ordered_unique_visitors(db: Session, dataset: dict[str, int]) -> None:
    d = metrics.dashboard(db, start=START, end=END, now=at(10))
    assert [(f.step, f.visitors) for f in d.funnel] == [
        ("page_view", 4),  # v1 v2 v3 v4
        ("add_to_cart", 2),  # v1 v2 (v3's cart came before its view; v5 has no view in range)
        ("checkout_started", 1),  # v1 (v4 skipped the cart)
        ("order_paid", 1),
    ]
    assert [f.rate_from_previous for f in d.funnel] == [None, 0.5, 0.5, 1.0]
    assert [f.rate_from_start for f in d.funnel] == [1.0, 0.5, 0.25, 0.25]


def test_single_day_range(db: Session, dataset: dict[str, int]) -> None:
    d = metrics.dashboard(db, start=date(2026, 3, 2), end=date(2026, 3, 2), now=at(10))
    assert [(x.day, x.net_cents) for x in d.days] == [(date(2026, 3, 2), 0)]
    assert d.top_products == []


def test_empty_database(db: Session) -> None:
    d = metrics.dashboard(db, start=START, end=END, now=at(10))
    assert [x.net_cents for x in d.days] == [0, 0, 0]
    assert d.mrr.mrr_cents == 0 and d.churn_rate is None
    assert [f.visitors for f in d.funnel] == [0, 0, 0, 0]
    assert all(f.rate_from_start is None for f in d.funnel)


def test_range_defaults_and_validation() -> None:
    now = at(31)
    assert metrics.resolve_range(None, None, now=now) == (date(2026, 3, 2), date(2026, 3, 31))
    assert metrics.resolve_range(date(2026, 3, 30), None, now=now) == (date(2026, 3, 30), date(2026, 3, 31))
    with pytest.raises(AppError) as backwards:
        metrics.resolve_range(date(2026, 3, 2), date(2026, 3, 1), now=now)
    assert backwards.value.code == "invalid_range"
    with pytest.raises(AppError) as long:
        metrics.resolve_range(date(2025, 1, 1), date(2026, 3, 1), now=now)
    assert long.value.code == "range_too_long"
    assert metrics.resolve_range(date(2026, 1, 1), date(2026, 1, 1) + timedelta(days=365), now=now)
