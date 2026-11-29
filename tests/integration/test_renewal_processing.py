"""Renewal charges that come back `processing` and settle later by webhook: a failure starts
dunning (it used to leave the subscription live and unpaid forever), a success renews, and no
second charge is made while one is still settling."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock
from app.services import renewals
from app.services import subscriptions as service
from tests.factories.subscriptions import (
    T0,
    ProcessingFakeProvider,
    add_card,
    deliver_intent_event,
    emails,
    jobs_of,
    make_recurring,
    make_subscription,
    make_user,
    processing_provider,
    renewal_orders,
    sub_events,
    sub_row,
    tick,
    use_provider,
)

FEB_28 = datetime(2031, 2, 28, 12, tzinfo=UTC)
MAR_31 = datetime(2031, 3, 31, 12, tzinfo=UTC)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> ProcessingFakeProvider:
    provider = processing_provider()
    use_provider(monkeypatch, provider)
    return provider


def setup(db: Session, pm: str = "pm_card_processing") -> tuple[int, int]:
    user = make_user(db)
    card = add_card(db, user, pm)
    _, price = make_recurring(db, amount_cents=1000)
    sid = make_subscription(db, user, price, period_start=T0, anchor_day=31, payment_method_id=card)
    db.commit()
    return user, sid


def the_payment(db: Session, order_id: int) -> tuple[int, str]:
    row = db.execute(text("SELECT id, provider_payment_id FROM payments WHERE order_id = :o"), {"o": order_id}).one()
    return row.id, row.provider_payment_id


def test_processing_then_failed_by_webhook_starts_dunning(db: Session, fake: ProcessingFakeProvider) -> None:
    _, sid = setup(db)
    clock = FrozenClock(FEB_28 + timedelta(minutes=1))
    assert tick(db, clock) == 1
    sub = sub_row(db, sid)
    assert (sub.status, sub.current_period_end) == ("active", FEB_28)  # waiting for the bank
    (order,) = renewal_orders(db, sid)
    payment_id, intent = the_payment(db, order.id)
    assert any(e.reason == f"payment_processing:{payment_id}:0" for e in sub_events(db, sid))

    clock.advance(hours=1)
    assert tick(db, clock) == 0  # nothing to do while it settles

    clock.advance(days=2)
    deliver_intent_event(
        db, "payment_intent.payment_failed", intent, order.id, 1000, clock.now(), failure_code="debit_failed"
    )
    db.commit()
    assert renewal_orders(db, sid)[0].status == "failed"
    assert tick(db, clock) == 1  # the scheduler finds it and settles it

    sub = sub_row(db, sid)
    assert (sub.status, sub.retry_count) == ("past_due", 0)
    assert sub.next_retry_at == clock.now()  # day 1 after the first failure is already past
    (mail,) = emails(db, "dunning")
    assert mail.payload["context"]["reason"] == "debit_failed"
    assert any(e.reason == f"processing_settled:{payment_id}" for e in sub_events(db, sid))

    # Settled once: more passes enqueue no second settle job.
    assert service.schedule(db, now=clock.now() + timedelta(minutes=5)).settlements == 0
    assert renewals.settle_failed_charge(db, sid, payment_id, now=clock.now()) == "not_due"
    assert len([j for j in jobs_of(db, "renew_subscription") if j.dedupe_key.startswith("settle:")]) == 1


def test_processing_on_a_retry_then_failed_advances_the_retry_count(db: Session, fake: ProcessingFakeProvider) -> None:
    user, sid = setup(db, pm="pm_card_declined")
    clock = FrozenClock(FEB_28)
    tick(db, clock)
    assert sub_row(db, sid).status == "past_due"
    bank = add_card(db, user, "pm_card_processing")
    service.change_payment_method(db, user, sid, bank, now=FEB_28 + timedelta(hours=1))
    clock = FrozenClock(FEB_28 + timedelta(hours=1))
    assert tick(db, clock) >= 1  # the immediate card retry: processing
    (order,) = renewal_orders(db, sid)
    payment_id, intent = sorted(
        db.execute(text("SELECT id, provider_payment_id FROM payments WHERE order_id = :o"), {"o": order.id}).all()
    )[-1]
    assert (sub_row(db, sid).status, sub_row(db, sid).retry_count) == ("past_due", 0)

    clock.advance(days=1)
    tick(db, clock)  # the scheduled retry is due, but makes no second charge while processing
    assert fake.count("charge") == 2

    deliver_intent_event(
        db, "payment_intent.payment_failed", intent, order.id, 1000, clock.now(), failure_code="debit_failed"
    )
    db.commit()
    assert tick(db, clock) == 1
    sub = sub_row(db, sid)
    assert (sub.status, sub.retry_count, sub.next_retry_at) == ("past_due", 1, FEB_28 + timedelta(days=3))
    assert len(emails(db, "dunning")) == 2
    assert payment_id


def test_processing_then_succeeded_by_webhook_renews_once(db: Session, fake: ProcessingFakeProvider) -> None:
    _, sid = setup(db)
    clock = FrozenClock(FEB_28)
    tick(db, clock)
    (order,) = renewal_orders(db, sid)
    _, intent = the_payment(db, order.id)
    deliver_intent_event(db, "payment_intent.succeeded", intent, order.id, 1000, FEB_28 + timedelta(days=2))
    db.commit()
    sub = sub_row(db, sid)
    assert (sub.status, sub.current_period_end) == ("active", MAR_31)
    clock.advance(days=3)
    assert tick(db, clock) == 0
    assert fake.count("charge") == 1 and emails(db, "dunning") == []


def test_a_rerun_while_processing_does_not_charge_again(db: Session, fake: ProcessingFakeProvider) -> None:
    _, sid = setup(db)
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28) == "processing"
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28 + timedelta(hours=1)) == "processing"
    assert len([c for c in fake.calls if c[0] == "charge_off_session"]) == 1


def test_settle_ignores_a_payment_that_did_not_fail(db: Session, fake: ProcessingFakeProvider) -> None:
    _, sid = setup(db)
    renewals.renew_subscription(db, fake, sid, now=FEB_28)
    (order,) = renewal_orders(db, sid)
    payment_id, _ = the_payment(db, order.id)
    assert renewals.settle_failed_charge(db, sid, payment_id, now=FEB_28 + timedelta(days=1)) == "stale"
    assert sub_row(db, sid).status == "active"
    assert renewals.settle_failed_charge(db, sid, 999_999_999, now=FEB_28) == "missing"


def test_canceled_while_processing_ends_instead_of_dunning(db: Session, fake: ProcessingFakeProvider) -> None:
    _, sid = setup(db)
    renewals.renew_subscription(db, fake, sid, now=FEB_28)
    db.execute(text("UPDATE subscriptions SET cancel_at_period_end = true WHERE id = :id"), {"id": sid})
    (order,) = renewal_orders(db, sid)
    payment_id, intent = the_payment(db, order.id)
    deliver_intent_event(db, "payment_intent.payment_failed", intent, order.id, 1000, FEB_28 + timedelta(days=1))
    assert renewals.settle_failed_charge(db, sid, payment_id, now=FEB_28 + timedelta(days=1)) == "canceled"
    assert sub_row(db, sid).status == "canceled" and emails(db, "dunning") == []
