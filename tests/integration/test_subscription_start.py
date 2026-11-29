"""Starting subscriptions from paid orders (the order.paid subscriber)."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.services import subscriptions as service
from tests.factories import make_product
from tests.factories.subscriptions import (
    T0,
    add_card,
    make_discount,
    make_recurring,
    make_subscription,
    make_user,
    paid_order,
    sub_events,
)


def subs_for(db: Session, user_id: int) -> list[object]:
    return list(db.execute(text("SELECT * FROM subscriptions WHERE user_id = :u ORDER BY id"), {"u": user_id}).all())


def test_paid_checkout_starts_an_active_monthly_subscription(db: Session) -> None:
    user = make_user(db)
    card = add_card(db, user)
    product, price = make_recurring(db, amount_cents=1500)
    order_id = paid_order(db, user, [(price, 1)], paid_at=T0)

    (sub,) = subs_for(db, user)
    assert (sub.status, sub.product_id, sub.price_id, sub.quantity) == ("active", product, price, 1)
    assert sub.current_period_start == T0
    assert sub.current_period_end == datetime(2031, 2, 28, 12, 0, tzinfo=UTC)  # Jan 31 + 1 month, clamped
    assert sub.anchor_day == 31
    assert sub.payment_method_id == card
    assert sub.discount_id is None and sub.retry_count == 0 and not sub.cancel_at_period_end
    (event,) = sub_events(db, sub.id)
    assert (event.from_status, event.to_status, event.reason, event.order_id) == (None, "active", "started", order_id)
    audit = db.execute(
        text("SELECT after FROM audit_log WHERE action = 'subscription.created' AND entity_id = :id"), {"id": sub.id}
    ).scalar_one()
    assert audit["order_id"] == order_id


def test_yearly_price_period_is_one_year(db: Session) -> None:
    user = make_user(db)
    _, price = make_recurring(db, interval="year")
    paid_order(db, user, [(price, 1)], paid_at=datetime(2032, 2, 29, 9, tzinfo=UTC))
    (sub,) = subs_for(db, user)
    assert sub.current_period_end == datetime(2033, 2, 28, 9, tzinfo=UTC)
    assert sub.anchor_day == 29


def test_interval_count_is_honoured(db: Session) -> None:
    user = make_user(db)
    _, price = make_recurring(db, interval_count=3)
    paid_order(db, user, [(price, 1)], paid_at=T0)
    (sub,) = subs_for(db, user)
    assert sub.current_period_end == datetime(2031, 4, 30, 12, tzinfo=UTC)


def test_trial_price_starts_trialing_until_trial_end(db: Session) -> None:
    user = make_user(db)
    _, price = make_recurring(db, trial_days=14)
    order_id = paid_order(db, user, [(price, 1)], paid_at=T0)
    (sub,) = subs_for(db, user)
    assert sub.status == "trialing"
    assert (sub.current_period_start, sub.current_period_end) == (T0, T0 + timedelta(days=14))
    assert sub.anchor_day == 14  # Feb 14: billing is anchored on the day the trial ends
    assert sub_events(db, sub.id)[0].to_status == "trialing"
    assert sub_events(db, sub.id)[0].order_id == order_id


def test_one_subscription_per_recurring_item_and_one_time_items_are_ignored(db: Session) -> None:
    user = make_user(db)
    _, one_time = make_product(db, amount_cents=4900)
    p1, monthly = make_recurring(db)
    p2, yearly = make_recurring(db, interval="year")
    paid_order(db, user, [(one_time, 1), (monthly, 1), (yearly, 2)], paid_at=T0)
    subs = subs_for(db, user)
    assert [(s.product_id, s.quantity) for s in subs] == [(p1, 1), (p2, 2)]


def test_seats_split_into_quantity_one_items_become_one_subscription(db: Session) -> None:
    """Checkout writes N license-key seats as N items; that's one subscription of quantity N."""
    user = make_user(db)
    product, price = make_recurring(db, license=True)
    paid_order(db, user, [(price, 3)], paid_at=T0, split=True)
    (sub,) = subs_for(db, user)
    assert (sub.product_id, sub.quantity) == (product, 3)


def test_redelivered_order_paid_creates_nothing(db: Session) -> None:
    user = make_user(db)
    _, price = make_recurring(db)
    order_id = paid_order(db, user, [(price, 1)], paid_at=T0)
    assert service.start_from_order(db, order_id) == []
    service.on_order_paid(db, order_id)
    (sub,) = subs_for(db, user)
    assert len(sub_events(db, sub.id)) == 1


def test_existing_live_subscription_is_left_alone_and_the_skip_is_audited(db: Session) -> None:
    user = make_user(db)
    product, price = make_recurring(db)
    existing = make_subscription(db, user, price, period_start=T0 - timedelta(days=10))
    before = db.execute(text("SELECT * FROM subscriptions WHERE id = :id"), {"id": existing}).one()
    order_id = paid_order(db, user, [(price, 1)], paid_at=T0)
    (sub,) = subs_for(db, user)
    assert sub.id == existing and sub.current_period_end == before.current_period_end  # extended nothing
    audit = db.execute(text("SELECT entity_id, after FROM audit_log WHERE action = 'subscription.start_skipped'")).one()
    assert audit.entity_id == order_id
    assert audit.after == {
        "reason": "live_subscription_exists",
        "product_id": product,
        "existing_subscription_id": existing,
    }


def test_a_canceled_subscription_does_not_block_a_new_one(db: Session) -> None:
    user = make_user(db)
    _, price = make_recurring(db)
    old = make_subscription(db, user, price, status="canceled", period_start=T0 - timedelta(days=60))
    paid_order(db, user, [(price, 1)], paid_at=T0)
    subs = subs_for(db, user)
    assert [(s.id == old, s.status) for s in subs] == [(True, "canceled"), (False, "active")]


def test_redemption_orders_start_subscriptions(db: Session) -> None:
    user = make_user(db)
    _, price = make_recurring(db)
    paid_order(db, user, [(price, 1)], paid_at=T0, kind="redemption")
    assert len(subs_for(db, user)) == 1


def test_no_saved_card_leaves_payment_method_empty(db: Session) -> None:
    user = make_user(db)
    _, price = make_recurring(db)
    paid_order(db, user, [(price, 1)], paid_at=T0)
    assert subs_for(db, user)[0].payment_method_id is None


def test_repeating_discount_carries_its_remaining_periods(db: Session) -> None:
    user = make_user(db)
    _, price = make_recurring(db, amount_cents=1000)
    discount = make_discount(db, percent_off=20, duration="repeating", duration_periods=3)
    paid_order(db, user, [(price, 1)], paid_at=T0, discount_id=discount, line_discounts=[200])
    sub = subs_for(db, user)[0]
    assert (sub.discount_id, sub.discount_periods_remaining) == (discount, 2)


def test_forever_discount_has_no_period_limit(db: Session) -> None:
    user = make_user(db)
    _, price = make_recurring(db, amount_cents=1000)
    discount = make_discount(db, amount_off_cents=100, duration="forever")
    paid_order(db, user, [(price, 1)], paid_at=T0, discount_id=discount, line_discounts=[100])
    sub = subs_for(db, user)[0]
    assert (sub.discount_id, sub.discount_periods_remaining) == (discount, None)


def test_once_discount_is_not_carried(db: Session) -> None:
    user = make_user(db)
    _, price = make_recurring(db, amount_cents=1000)
    discount = make_discount(db, percent_off=50, duration="once")
    paid_order(db, user, [(price, 1)], paid_at=T0, discount_id=discount, line_discounts=[500])
    assert subs_for(db, user)[0].discount_id is None


def test_discount_that_did_not_apply_to_the_plan_is_not_carried(db: Session) -> None:
    user = make_user(db)
    _, one_time = make_product(db, amount_cents=4900)
    _, price = make_recurring(db, amount_cents=1000)
    discount = make_discount(db, percent_off=10, duration="forever")
    paid_order(db, user, [(one_time, 1), (price, 1)], paid_at=T0, discount_id=discount, line_discounts=[490, 0])
    assert subs_for(db, user)[0].discount_id is None


def test_one_period_repeating_discount_has_none_left(db: Session) -> None:
    user = make_user(db)
    _, price = make_recurring(db, amount_cents=1000)
    discount = make_discount(db, percent_off=10, duration="repeating", duration_periods=1)
    paid_order(db, user, [(price, 1)], paid_at=T0, discount_id=discount, line_discounts=[100])
    assert subs_for(db, user)[0].discount_periods_remaining == 0
