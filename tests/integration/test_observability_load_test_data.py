"""scripts/load_test_data.py at a tiny scale: valid data under every constraint, the shapes the
performance doc relies on, and the refusal to touch a database that already has orders.

(Named test_observability_* because the platform track's test paths are observability,
prometheus and graphql; this is the performance part of that track.)"""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from scripts import load_test_data as ltd
from tests.factories import make_product, make_user
from tests.factories.platform import make_order

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
SCALE = 0.002  # 200 customers, 2,000 orders, 40 subscriptions, 4,000 events


def scalar(db: Session, sql: str) -> int:
    return int(db.execute(text(sql)).scalar_one())


@pytest.fixture
def empty_orders(db: Session) -> Session:
    db.execute(text("TRUNCATE orders, order_items, payments, refunds RESTART IDENTITY CASCADE"))
    return db


def test_plan_scales_every_table() -> None:
    assert ltd.Plan.at(1) == ltd.Plan(customers=100_000, orders=1_000_000, subscriptions=20_000, events=2_000_000)
    assert ltd.Plan.at(0.1).orders == 100_000
    tiny = ltd.Plan.at(0.000001)
    assert min(tiny.customers, tiny.orders, tiny.subscriptions, tiny.events) == 1
    with pytest.raises(ValueError):
        ltd.Plan.at(0)


def test_generates_valid_data_at_tiny_scale(empty_orders: Session) -> None:
    db = empty_orders
    counts = ltd.generate(db.connection(), scale=SCALE, now=NOW, ledger=True)
    plan = ltd.Plan.at(SCALE)

    assert counts["users"] == plan.customers
    assert counts["orders"] == plan.orders == scalar(db, "SELECT count(*) FROM orders")
    assert counts["subscriptions"] == plan.subscriptions
    assert counts["events"] + counts["events.order_paid"] == plan.events
    assert counts["order_items"] >= plan.orders  # at least one line each
    assert counts["payments"] == plan.orders  # every order has a payment row

    # Refunds on roughly 3% of orders (2% full, 1% partial), never more than was paid.
    refunded = scalar(db, "SELECT count(*) FROM orders WHERE status IN ('refunded', 'partially_refunded')")
    assert 0.015 * plan.orders <= refunded <= 0.05 * plan.orders
    assert counts["refunds"] == refunded
    assert (
        scalar(
            db,
            """SELECT count(*) FROM refunds r JOIN payments p ON p.id = r.payment_id
                WHERE r.amount_cents > p.amount_cents""",
        )
        == 0
    )
    # Totals are the sums of their line snapshots (the CHECKs hold row by row; this is across rows).
    assert (
        scalar(
            db,
            """SELECT count(*) FROM orders o
                 JOIN (SELECT order_id, sum(line_total_cents) AS s FROM order_items GROUP BY 1) i ON i.order_id = o.id
                WHERE i.s <> o.total_cents""",
        )
        == 0
    )
    # Paid orders' payments succeeded; failed ones failed.
    mismatched = scalar(
        db,
        """SELECT count(*) FROM orders o JOIN payments p ON p.order_id = o.id
            WHERE (o.status IN ('paid', 'refunded', 'partially_refunded') AND p.status <> 'succeeded')
               OR (o.status = 'failed' AND p.status <> 'failed')""",
    )
    assert mismatched == 0
    # Skew: a few customers have many orders.
    top = scalar(db, "SELECT max(c) FROM (SELECT count(*) AS c FROM orders GROUP BY user_id) t")
    assert top > 3 * plan.orders / plan.customers
    # Order times span the two years, nothing in the future.
    assert scalar(db, "SELECT count(*) FROM orders WHERE created_at > now() + interval '1 day'") == 0
    span_days = scalar(db, "SELECT extract(day FROM max(created_at) - min(created_at))::int FROM orders")
    assert span_days > 300
    # One order_paid event per paid order at most (the unique index would refuse otherwise).
    assert scalar(db, "SELECT count(*) FROM events WHERE name = 'order_paid'") == counts["events.order_paid"]
    # Every ledger transaction balances (the deferred trigger checks at commit; check now too).
    assert (
        scalar(
            db,
            """SELECT count(*) FROM (SELECT transaction_id FROM ledger_entries
                GROUP BY 1 HAVING sum(amount_cents) <> 0) t""",
        )
        == 0
    )
    # Several subscription states, as the admin metrics (MRR, churn) need.
    assert scalar(db, "SELECT count(DISTINCT status) FROM subscriptions") >= 2
    # The deferred ledger balance trigger, which normally runs at commit, passes too.
    db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))


def test_customers_can_sign_in(empty_orders: Session) -> None:
    from app.auth.passwords import verify

    ltd.generate(empty_orders.connection(), scale=0.0005, now=NOW, ledger=False)
    ph = empty_orders.execute(
        text("SELECT password_hash FROM users WHERE email LIKE 'load%@example.test' LIMIT 1")
    ).scalar_one()
    assert verify(ph, ltd.LOAD_PASSWORD)


def test_refuses_a_database_with_orders(db: Session) -> None:
    uid = make_user(db)
    pid, _ = make_product(db)
    make_order(db, uid, [(pid, "Real order", 100, 1)])
    with pytest.raises(ltd.Refused, match="already has orders"):
        ltd.generate(db.connection(), scale=SCALE, now=NOW)


def test_force_adds_alongside_existing_orders(db: Session) -> None:
    uid = make_user(db)
    pid, _ = make_product(db)
    make_order(db, uid, [(pid, "Real order", 100, 1)])
    before = scalar(db, "SELECT count(*) FROM orders")
    counts = ltd.generate(db.connection(), scale=0.0005, now=NOW, force=True, ledger=False)
    assert scalar(db, "SELECT count(*) FROM orders") == before + counts["orders"]
    # A second forced run never collides with the first (run-tagged emails and numbers).
    again = ltd.generate(db.connection(), scale=0.0005, now=NOW, force=True, ledger=False)
    assert again["orders"] == counts["orders"]


def test_refuses_prod(empty_orders: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "env", "prod")
    with pytest.raises(ltd.Refused, match="ENV=prod"):
        ltd.generate(empty_orders.connection(), scale=SCALE, now=NOW, force=True)


def test_main_reports_refusal_with_exit_code(db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_: object, **__: object) -> dict[str, int]:
        raise ltd.Refused("this database already has orders; pass --force to add load-test data anyway")

    monkeypatch.setattr(ltd, "generate", refuse)
    assert ltd.main(["--scale", "0.001"]) == 2


def test_order_paid_events_are_a_uniform_sample_over_time(empty_orders: Session) -> None:
    """Regression: the generator kept the *oldest* paid orders, so recent analytics windows had
    almost no conversions. The sample must follow the paid orders' own spread over time."""
    db = empty_orders
    counts = ltd.generate(db.connection(), scale=SCALE, now=NOW, ledger=False)
    assert counts["events.order_paid"] == ltd.Plan.at(SCALE).events // 5
    params = {"cut": NOW - timedelta(days=365)}
    paid_recent = db.execute(
        text("SELECT avg((paid_at >= :cut)::int)::float8 FROM orders WHERE paid_at IS NOT NULL"), params
    ).scalar_one()
    events_recent = db.execute(
        text("SELECT avg((occurred_at >= :cut)::int)::float8 FROM events WHERE name = 'order_paid'"), params
    ).scalar_one()
    assert paid_recent > 0.6  # volume grows toward now
    assert abs(events_recent - paid_recent) < 0.08, (events_recent, paid_recent)
    # And the last 30 days, the dashboard's default range, has conversions too.
    last_month = scalar_at(
        db, "SELECT count(*) FROM events WHERE name = 'order_paid' AND occurred_at >= :t", NOW - timedelta(days=30)
    )
    assert last_month > 0
    # Each sampled event points at a distinct paid order, at the moment it was paid.
    assert (
        scalar(
            db,
            """SELECT count(*) FROM events e JOIN orders o ON o.id = (e.properties->>'order_id')::bigint
                WHERE e.name = 'order_paid' AND e.occurred_at = o.paid_at""",
        )
        == counts["events.order_paid"]
    )


def test_canceled_subscriptions_end_in_the_past_over_their_lifetime(empty_orders: Session) -> None:
    """Regression: cancellations were start + 3 days, with start in the last 28 days, so some
    ended in the future and all of them were squeezed into the last month."""
    db = empty_orders
    # A zone with DST: lifetimes that span a change must not overshoot `now` by the hour.
    db.execute(text("SET LOCAL TimeZone = 'America/Los_Angeles'"))
    ltd.generate(db.connection(), scale=0.01, now=NOW, ledger=False)  # 200 subscriptions
    rows = db.execute(
        text(
            """SELECT canceled_at, ended_at, created_at, current_period_start, current_period_end
                 FROM subscriptions WHERE status = 'canceled'"""
        )
    ).all()
    assert len(rows) >= 20
    for r in rows:
        assert r.canceled_at == r.ended_at
        assert r.created_at <= r.ended_at <= NOW
        assert r.created_at <= r.current_period_start <= r.ended_at < r.current_period_end
    assert min(r.ended_at for r in rows) < NOW - timedelta(days=90)
    # Live subscriptions never carry an end.
    assert scalar(db, "SELECT count(*) FROM subscriptions WHERE status <> 'canceled' AND ended_at IS NOT NULL") == 0
    # The status transition sits at the moment the subscription ended, never in the future.
    bad = scalar_at(
        db,
        """SELECT count(*) FROM subscriptions s JOIN subscription_events e ON e.subscription_id = s.id
            WHERE s.status = 'canceled' AND e.to_status = 'canceled'
              AND (e.created_at <> s.ended_at OR e.created_at > :t)""",
        NOW,
    )
    assert bad == 0
    assert scalar_at(db, "SELECT count(*) FROM subscription_events WHERE created_at > :t", NOW) == 0


def scalar_at(db: Session, sql: str, t: datetime) -> int:
    return int(db.execute(text(sql), {"t": t}).scalar_one())
