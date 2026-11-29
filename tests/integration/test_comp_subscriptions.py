"""Comp subscriptions (docs/decisions/0008-comp-subscriptions.md): started from a redeem code or
an admin grant, so no card was ever collected. At the period end with still no card they end
quietly (canceled, reason comp_ended, an invitation to subscribe); with a card they renew."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock
from app.services import renewals
from tests.factories.subscriptions import (
    T0,
    StrictFakeProvider,
    add_card,
    emails,
    make_recurring,
    make_subscription,
    make_user,
    paid_order,
    renewal_orders,
    strict_provider,
    sub_events,
    sub_row,
    tick,
    use_provider,
)


@pytest.fixture
def fake() -> StrictFakeProvider:
    return strict_provider()


def comp(db: Session, *, amount_cents: int = 1000) -> tuple[int, int]:
    """(user, subscription) started by a $0 redemption order (what a redeem code or an admin
    grant creates), with no card on file."""
    user = make_user(db)
    _, price = make_recurring(db, amount_cents=amount_cents, name="Studio")
    paid_order(db, user, [(price, 1)], paid_at=T0, kind="redemption", line_discounts=[amount_cents])
    sid = db.execute(text("SELECT id FROM subscriptions WHERE user_id = :u"), {"u": user}).scalar_one()
    return user, int(sid)


def test_comp_without_a_card_ends_quietly_at_the_period_end(db: Session, fake: StrictFakeProvider) -> None:
    _user, sid = comp(db)
    end = sub_row(db, sid).current_period_end
    assert renewals.renew_subscription(db, fake, sid, now=end + timedelta(minutes=5)) == "comp_ended"

    sub = sub_row(db, sid)
    assert (sub.status, sub.ended_at, sub.retry_count, sub.next_retry_at) == ("canceled", end, 0, None)
    assert sub_events(db, sid)[-1].reason == "comp_ended"
    assert renewal_orders(db, sid) == []  # nothing was billed
    assert fake.calls == []
    assert emails(db, "dunning") == [] and emails(db, "subscription_canceled") == []
    (mail,) = emails(db, "comp_ended")
    assert mail.payload["context"]["product_name"] == "Studio"
    assert mail.payload["context"]["amount_cents"] == 1000
    audit = db.execute(
        text("SELECT after FROM audit_log WHERE action = 'subscription.canceled' AND entity_id = :id"), {"id": sid}
    ).scalar_one()
    assert audit["reason"] == "comp_ended"


def test_comp_ends_through_the_scheduler_too(
    db: Session, fake: StrictFakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    _user, sid = comp(db)
    use_provider(monkeypatch, fake)
    clock = FrozenClock(sub_row(db, sid).current_period_end + timedelta(minutes=1))
    assert tick(db, clock) == 1
    assert sub_row(db, sid).status == "canceled"
    assert tick(db, clock) == 0  # ended: nothing more to schedule


def test_comp_with_a_card_added_renews_normally(db: Session, fake: StrictFakeProvider) -> None:
    user, sid = comp(db)
    add_card(db, user, "pm_card_visa")  # the customer added a card during the comp period
    end = sub_row(db, sid).current_period_end
    assert renewals.renew_subscription(db, fake, sid, now=end) == "renewed"
    (order,) = renewal_orders(db, sid)
    assert (order.status, order.total_cents) == ("paid", 1000)
    assert sub_row(db, sid).status == "active"
    assert emails(db, "comp_ended") == []


def test_a_comp_that_was_renewed_by_card_is_dunned_like_any_paid_subscription(
    db: Session, fake: StrictFakeProvider
) -> None:
    user, sid = comp(db)
    card = add_card(db, user, "pm_card_visa")
    end = sub_row(db, sid).current_period_end
    assert renewals.renew_subscription(db, fake, sid, now=end) == "renewed"
    db.execute(text("UPDATE payment_methods SET detached_at = now(), is_default = false WHERE id = :id"), {"id": card})
    db.commit()
    next_end = sub_row(db, sid).current_period_end
    assert renewals.renew_subscription(db, fake, sid, now=next_end) == "no_payment_method"
    assert sub_row(db, sid).status == "past_due"
    assert len(emails(db, "dunning")) == 1


def test_a_paid_subscription_without_a_card_still_goes_into_dunning(db: Session, fake: StrictFakeProvider) -> None:
    user = make_user(db)
    _, price = make_recurring(db, amount_cents=1000)
    paid_order(db, user, [(price, 1)], paid_at=T0)  # a checkout, paid by card
    sid = int(db.execute(text("SELECT id FROM subscriptions WHERE user_id = :u"), {"u": user}).scalar_one())
    end = sub_row(db, sid).current_period_end
    assert renewals.renew_subscription(db, fake, sid, now=end) == "no_payment_method"
    assert sub_row(db, sid).status == "past_due"
    assert emails(db, "comp_ended") == []


def test_a_comp_set_to_cancel_ends_as_requested_not_as_comp_ended(db: Session, fake: StrictFakeProvider) -> None:
    _user, sid = comp(db)
    db.execute(text("UPDATE subscriptions SET cancel_at_period_end = true WHERE id = :id"), {"id": sid})
    db.commit()
    end = sub_row(db, sid).current_period_end
    assert renewals.renew_subscription(db, fake, sid, now=end) == "canceled"
    assert sub_events(db, sid)[-1].reason == "canceled_at_period_end"
    assert emails(db, "comp_ended") == []


def test_a_subscription_made_without_a_starting_order_is_not_comp(db: Session, fake: StrictFakeProvider) -> None:
    """is_comp looks at the order that started the subscription; one with no such history
    (migrated or created by hand) is treated as paid: dunning, never a silent end."""
    user = make_user(db)
    _, price = make_recurring(db)
    sid = make_subscription(db, user, price, period_start=T0, anchor_day=31)
    feb_28 = datetime(2031, 2, 28, 12, tzinfo=UTC)
    assert renewals.renew_subscription(db, fake, sid, now=feb_28) == "no_payment_method"
