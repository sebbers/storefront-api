"""Tracking events in the database, and the login / order.paid subscribers."""

import json
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from app import events
from app.handlers import analytics as handlers
from app.repositories import analytics as repo
from app.services import analytics
from app.services import experiments as experiments_service
from tests.factories import make_user
from tests.factories.analytics import make_assignment, make_event, make_experiment, make_paid_order

NOW = datetime(2026, 3, 10, 12, tzinfo=UTC)
VID = "visitor-aaaaaaaaaaaaaaaa"


def event_rows(db: Session, visitor_id: str) -> list[tuple[str, int | None, dict[str, object]]]:
    rows = db.execute(
        text("SELECT name, user_id, properties FROM events WHERE visitor_id = :v ORDER BY id"), {"v": visitor_id}
    ).all()
    return [(r.name, r.user_id, r.properties) for r in rows]


def test_record_events_stores_batch_with_server_time(db: Session) -> None:
    uid = make_user(db)
    n = analytics.record_events(
        db,
        visitor_id=VID,
        user_id=uid,
        events=[("page_view", {"path": "/"}), ("add_to_cart", {"price_id": 3})],
        now=NOW,
    )
    assert n == 2
    assert event_rows(db, VID) == [("page_view", uid, {"path": "/"}), ("add_to_cart", uid, {"price_id": 3})]
    times = db.execute(text("SELECT DISTINCT occurred_at FROM events WHERE visitor_id = :v"), {"v": VID}).scalars()
    assert list(times) == [NOW]


def test_visitor_id_validation() -> None:
    assert analytics.is_valid_visitor_id(analytics.new_visitor_id())
    assert analytics.new_visitor_id() != analytics.new_visitor_id()
    assert not analytics.is_valid_visitor_id(None)
    assert not analytics.is_valid_visitor_id("")
    assert not analytics.is_valid_visitor_id("short")
    assert not analytics.is_valid_visitor_id("x" * 65)
    assert not analytics.is_valid_visitor_id("has spaces in it ok?")


def test_subscribers_are_registered() -> None:
    assert handlers.link_visitor_on_login in events.subscribers("user.logged_in")
    assert handlers.record_order_paid in events.subscribers("order.paid")


def test_login_links_visitor_assignments_and_events(db: Session) -> None:
    uid = make_user(db)
    other = make_user(db)
    exp = make_experiment(db, status="running", started_at=NOW)
    make_assignment(db, exp, VID, "control", at=NOW)
    make_event(db, VID, "page_view", at=NOW)
    make_event(db, VID, "add_to_cart", at=NOW, user_id=other)  # already someone's: left alone
    make_event(db, "someone-else-entirely", "page_view", at=NOW)

    events.emit(db, "user.logged_in", user_id=uid, cart_token=None, visitor_id=VID)

    assert [r[1] for r in event_rows(db, VID)] == [uid, other]
    assert event_rows(db, "someone-else-entirely")[0][1] is None
    assigned = db.execute(text("SELECT user_id FROM experiment_assignments WHERE visitor_id = :v"), {"v": VID})
    assert assigned.scalar_one() == uid


def test_login_without_visitor_is_a_no_op(db: Session) -> None:
    uid = make_user(db)
    make_event(db, VID, "page_view", at=NOW)
    events.emit(db, "user.logged_in", user_id=uid, cart_token=None, visitor_id=None)
    events.emit(db, "user.logged_in", user_id=uid, cart_token=None, visitor_id="not valid!")
    assert event_rows(db, VID)[0][1] is None


def test_order_paid_records_event_on_checkout_visitor(db: Session) -> None:
    uid = make_user(db)
    make_event(db, "older-visitor-id-0000", "page_view", at=NOW - timedelta(days=2), user_id=uid)
    make_event(db, VID, "checkout_started", at=NOW - timedelta(minutes=5), user_id=uid)
    paid_at = NOW - timedelta(minutes=1)
    order_id = make_paid_order(db, uid, total_cents=4900, paid_at=paid_at)

    events.emit(db, "order.paid", order_id=order_id, user_id=uid)

    row = db.execute(
        text("SELECT visitor_id, user_id, properties, occurred_at FROM events WHERE name = 'order_paid'")
    ).one()
    assert (row.visitor_id, row.user_id, row.occurred_at) == (VID, uid, paid_at)
    assert row.properties == {"order_id": order_id, "kind": "checkout", "total_cents": 4900}


def test_order_paid_twice_records_once(db: Session) -> None:
    uid = make_user(db)
    order_id = make_paid_order(db, uid, total_cents=1000, paid_at=NOW)
    events.emit(db, "order.paid", order_id=order_id, user_id=uid)
    events.emit(db, "order.paid", order_id=order_id, user_id=uid)
    count = db.execute(text("SELECT count(*) FROM events WHERE name = 'order_paid'")).scalar_one()
    assert count == 1


def test_order_paid_without_visits_uses_placeholder_visitor(db: Session) -> None:
    uid = make_user(db)
    order_id = make_paid_order(db, uid, total_cents=1000, paid_at=NOW)
    assert analytics.record_order_paid(db, order_id=order_id)
    assert event_rows(db, f"user-{uid}")[0][0] == "order_paid"


def test_order_paid_ignores_old_or_non_checkout_visits(db: Session) -> None:
    """Only a checkout_started in the week before payment names the visitor. Older activity,
    and other event names, fall back to the placeholder (experiments still credit the order
    through user_id)."""
    uid = make_user(db)
    make_event(db, VID, "checkout_started", at=NOW - timedelta(days=8), user_id=uid)
    make_event(db, "page-viewer-0000000000", "page_view", at=NOW - timedelta(minutes=2), user_id=uid)
    order_id = make_paid_order(db, uid, total_cents=1000, paid_at=NOW)
    assert analytics.record_order_paid(db, order_id=order_id)
    assert event_rows(db, f"user-{uid}")[0][0] == "order_paid"


def test_order_paid_skips_renewals_invoices_and_redemptions(db: Session) -> None:
    """An automatic renewal charge is not a decision made on the page under test: it must not
    become a conversion, a funnel step or experiment revenue."""
    uid = make_user(db)
    exp = make_experiment(db, key="pricing_page", status="running", started_at=NOW - timedelta(days=1))
    make_assignment(db, exp, VID, "control", at=NOW - timedelta(days=1), user_id=uid)
    for kind in ("renewal", "invoice", "redemption"):
        order_id = make_paid_order(db, uid, total_cents=1500, paid_at=NOW, kind=kind)
        events.emit(db, "order.paid", order_id=order_id, user_id=uid)
    assert db.execute(text("SELECT count(*) FROM events WHERE name = 'order_paid'")).scalar_one() == 0
    _, stats = experiments_service.results(db, exp)
    assert (stats[0].conversions, stats[0].revenue_cents) == (0, 0)

    checkout = make_paid_order(db, uid, total_cents=1500, paid_at=NOW)
    events.emit(db, "order.paid", order_id=checkout, user_id=uid)
    _, stats = experiments_service.results(db, exp)
    assert (stats[0].conversions, stats[0].revenue_cents) == (1, 1500)


def test_order_paid_for_unpaid_order_records_nothing(db: Session) -> None:
    uid = make_user(db)
    order_id = make_paid_order(db, uid, total_cents=1000, paid_at=None)
    assert not analytics.record_order_paid(db, order_id=order_id)
    assert db.execute(text("SELECT count(*) FROM events WHERE name = 'order_paid'")).scalar_one() == 0


def test_order_paid_unknown_order_is_ignored(db: Session) -> None:
    assert not analytics.record_order_paid(db, order_id=999_999)


# ---------- order_paid: unique index and events_user_idx (migration 0009) ----------


def test_order_paid_insert_is_arbitrated_by_the_unique_index(db: Session) -> None:
    """A second insert for the same order does nothing through ON CONFLICT on
    events_order_paid_once, even when it carries a different visitor and stamp."""
    uid = make_user(db)
    order_id = make_paid_order(db, uid, total_cents=1000, paid_at=NOW)
    args = {"user_id": uid, "order_id": order_id, "kind": "checkout", "total_cents": 1000}
    assert repo.insert_order_paid_event(db, visitor_id=VID, paid_at=NOW, **args) is True
    assert repo.insert_order_paid_event(db, visitor_id="other-visitor-0000000", paid_at=NOW, **args) is False
    rows = db.execute(text("SELECT visitor_id FROM events WHERE name = 'order_paid'")).scalars().all()
    assert rows == [VID]


def test_order_paid_insert_takes_no_advisory_lock(db: Session) -> None:
    uid = make_user(db)
    order_id = make_paid_order(db, uid, total_cents=1000, paid_at=NOW)
    repo.insert_order_paid_event(
        db, visitor_id=VID, user_id=uid, order_id=order_id, kind="checkout", total_cents=1000, paid_at=NOW
    )
    held = db.execute(
        text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()")
    ).scalar_one()
    assert held == 0


def test_order_paid_for_two_orders_records_two_events(db: Session) -> None:
    uid = make_user(db)
    first = make_paid_order(db, uid, total_cents=1000, paid_at=NOW)
    second = make_paid_order(db, uid, total_cents=2000, paid_at=NOW)
    assert analytics.record_order_paid(db, order_id=first)
    assert analytics.record_order_paid(db, order_id=second)
    assert db.execute(text("SELECT count(*) FROM events WHERE name = 'order_paid'")).scalar_one() == 2


def test_checkout_visitor_lookup_picks_newest_in_window_for_that_user(db: Session) -> None:
    uid, other = make_user(db), make_user(db)
    make_event(db, "older-checkout-000000", "checkout_started", at=NOW - timedelta(days=1), user_id=uid)
    make_event(db, VID, "checkout_started", at=NOW - timedelta(minutes=3), user_id=uid)
    make_event(db, "someone-else-00000000", "checkout_started", at=NOW - timedelta(minutes=1), user_id=other)
    make_event(db, "after-payment-0000000", "checkout_started", at=NOW + timedelta(minutes=1), user_id=uid)
    make_event(db, "page-view-later-00000", "page_view", at=NOW - timedelta(minutes=1), user_id=uid)
    assert repo.checkout_visitor_for_user(db, user_id=uid, paid_at=NOW) == VID


def test_checkout_visitor_lookup_plan_stays_on_events_user_idx(db: Session) -> None:
    """Regression guard on the plan, not proof of a change: Postgres already chose
    events_user_idx for this lookup before stage 2 (the strict `=` on user_id implies the
    partial index's predicate). With many buyers' checkout_started rows in the week, the plan
    must keep reading just this buyer's rows, with a custom and with a generic plan (the
    latter is what a prepared statement reused many times gets)."""
    uid = make_user(db)
    db.execute(
        text(
            """
            INSERT INTO events (visitor_id, user_id, name, occurred_at)
            SELECT 'bulk-visitor-' || lpad(g::text, 10, '0'), :uid, 'checkout_started',
                   :now - make_interval(mins => g)
              FROM generate_series(1, 5) g
            """
        ),
        {"uid": uid, "now": NOW},
    )
    others = [make_user(db) for _ in range(20)]
    db.execute(
        text(
            """
            INSERT INTO events (visitor_id, user_id, name, occurred_at)
            SELECT 'bulk-other-' || lpad(g::text, 10, '0'), (CAST(:others AS bigint[]))[1 + g % 20],
                   'checkout_started', :now - make_interval(secs => g)
              FROM generate_series(1, 5000) g
            """
        ),
        {"others": others, "now": NOW},
    )
    db.execute(text("ANALYZE events"))
    plan = db.execute(
        text("EXPLAIN (FORMAT JSON) " + repo.CHECKOUT_VISITOR_SQL),
        {"uid": uid, "since": NOW - repo.CHECKOUT_LOOKBACK, "paid_at": NOW},
    ).scalar_one()
    assert "events_user_idx" in json.dumps(plan)
    generic_sql = repo.CHECKOUT_VISITOR_SQL.replace(":uid", "$1").replace(":since", "$2").replace(":paid_at", "$3")
    generic = db.execute(text("EXPLAIN (GENERIC_PLAN, FORMAT JSON) " + generic_sql)).scalar_one()
    assert "events_user_idx" in json.dumps(generic)
    assert repo.checkout_visitor_for_user(db, user_id=uid, paid_at=NOW) == "bulk-visitor-0000000001"
