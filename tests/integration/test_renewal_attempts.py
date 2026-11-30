"""Renewal charge attempts: a worker that dies between charging and recording, a customer who
switches cards in between, and 3D Secure intents left open. Each crash is simulated by making
step 3 (record_charge) raise after the FakeProvider has charged."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.payments.fake import FakeProvider
from app.repositories import payments as payments_repo
from app.services import renewals, webhooks
from app.services import subscriptions as service
from tests.factories.subscriptions import (
    T0,
    StrictFakeProvider,
    add_card,
    emails,
    make_recurring,
    make_subscription,
    make_user,
    renewal_orders,
    strict_provider,
    sub_row,
)

FEB_28 = datetime(2031, 2, 28, 12, tzinfo=UTC)
MAR_31 = datetime(2031, 3, 31, 12, tzinfo=UTC)


class Crash(Exception):
    pass


@pytest.fixture
def fake() -> StrictFakeProvider:
    return strict_provider()


def subscription_on(db: Session, pm: str) -> tuple[int, int, int]:
    """(user, subscription, card): active, on `pm`, its Jan 31 -> Feb 28 period over."""
    user = make_user(db)
    card = add_card(db, user, pm)
    _, price = make_recurring(db, amount_cents=1000)
    sid = make_subscription(db, user, price, period_start=T0, anchor_day=31, payment_method_id=card)
    return user, sid, card


def renew_and_crash(db: Session, fake: FakeProvider, sid: int, monkeypatch: pytest.MonkeyPatch, **kw: Any) -> None:
    """Run the renewal; the worker dies right after the provider charged (step 3 never runs)."""
    with monkeypatch.context() as m:
        m.setattr(renewals, "record_charge", lambda *a, **k: (_ for _ in ()).throw(Crash()))
        with pytest.raises(Crash):
            renewals.renew_subscription(db, fake, sid, **kw)
    db.rollback()


def attempts(db: Session, order_id: int) -> list[Any]:
    return list(
        db.execute(text("SELECT * FROM charge_attempts WHERE order_id = :o ORDER BY id"), {"o": order_id}).all()
    )


def payments(db: Session, order_id: int) -> list[Any]:
    return list(db.execute(text("SELECT * FROM payments WHERE order_id = :o ORDER BY id"), {"o": order_id}).all())


def charged_cards(fake: FakeProvider) -> list[str]:
    return [c[1]["pm"] for c in fake.calls if c[0] == "charge_off_session"]


def deliver(db: Session, event_type: str, obj: dict[str, Any], now: datetime) -> str | None:
    """Store and process one webhook the way the process_webhook job does (no card fetch:
    renewal charges never save cards)."""
    event_id = f"evt_{obj['id']}_{event_type}_{int(now.timestamp())}"
    stored = payments_repo.insert_event(
        db,
        provider="stripe",
        event_id=event_id,
        type=event_type,
        payload={"id": event_id, "type": event_type, "created": int(now.timestamp()), "data": {"object": obj}},
    )
    assert stored is not None
    webhooks.process(db, stored, payment_provider="fake", now=now)
    db.commit()
    note: str | None = db.execute(text("SELECT last_error FROM webhook_events WHERE id = :id"), {"id": stored}).scalar()
    return note


def test_retry_paid_on_card_a_then_crash_then_card_b_charges_once(
    db: Session, fake: StrictFakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The subscriptions verifier's finding: retry 1 succeeds on card A, the worker dies before
    recording, the customer switches to card B and the retry runs again. It must learn that A
    paid (by replaying A's exact request) and never charge B."""
    user, sid, _declined = subscription_on(db, "pm_card_declined")
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28) == "payment_failed"
    card_a = add_card(db, user, "pm_card_visa")
    service.change_payment_method(db, user, sid, card_a, now=FEB_28 + timedelta(minutes=1))
    renew_and_crash(db, fake, sid, monkeypatch, now=FEB_28 + timedelta(minutes=1), retry_count=0)
    assert charged_cards(fake) == ["pm_card_declined", "pm_card_visa"]

    card_b = add_card(db, user, "pm_card_mastercard")
    service.change_payment_method(db, user, sid, card_b, now=FEB_28 + timedelta(minutes=2))
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28 + timedelta(minutes=2), retry_count=0) == "renewed"

    assert "pm_card_mastercard" not in charged_cards(fake)
    assert fake.count("charge") == 2  # the declined renewal and the one retry on A
    (order,) = renewal_orders(db, sid)
    assert order.status == "paid"
    assert [p.status for p in payments(db, order.id)] == ["failed", "succeeded"]
    assert [a.provider_payment_method_id for a in attempts(db, order.id)] == ["pm_card_declined", "pm_card_visa"]
    assert all(a.provider_payment_id is not None for a in attempts(db, order.id))
    assert sub_row(db, sid).current_period_end == MAR_31


def test_webhook_for_an_unrecorded_renewal_charge_is_matched_not_dropped(
    db: Session, fake: StrictFakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The charge succeeded, the worker died, and the provider's webhook arrives first. It is
    matched by its metadata (order and charge attempt), even without an amount on the event,
    pays the period, and the next run charges nothing."""
    user, sid, _visa = subscription_on(db, "pm_card_visa")
    renew_and_crash(db, fake, sid, monkeypatch, now=FEB_28)
    (order,) = renewal_orders(db, sid)
    (attempt,) = attempts(db, order.id)
    intent = fake.get_payment_intent(next(r.id for (op, _k), r in fake._by_key.items() if op == "charge"))
    assert intent.metadata["charge_attempt_id"] == str(attempt.id)
    assert intent.metadata["order_id"] == str(order.id)

    obj = {"id": intent.id, "currency": "usd", "metadata": intent.metadata}  # no amount reported
    assert deliver(db, "payment_intent.succeeded", obj, FEB_28 + timedelta(minutes=1)) is None
    (payment,) = payments(db, order.id)
    assert (payment.status, payment.amount_cents) == ("succeeded", 1000)
    assert attempts(db, order.id)[0].provider_payment_id == intent.id
    assert renewal_orders(db, sid)[0].status == "paid"
    assert sub_row(db, sid).current_period_end == MAR_31

    card_b = add_card(db, user, "pm_card_mastercard")
    service.change_payment_method(db, user, sid, card_b, now=FEB_28 + timedelta(minutes=2))
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28 + timedelta(minutes=2), period_end=FEB_28) == (
        "not_due"
    )
    assert fake.count("charge") == 1


def test_renewal_webhook_does_not_make_the_charged_card_the_default(
    db: Session, fake: StrictFakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    user, sid, visa = subscription_on(db, "pm_card_visa")
    newer = add_card(db, user, "pm_card_mastercard")  # the customer's default now
    renew_and_crash(db, fake, sid, monkeypatch, now=FEB_28)
    intent_id = next(r.id for (op, _k), r in fake._by_key.items() if op == "charge")
    intent = fake.get_payment_intent(intent_id)
    obj = {"id": intent_id, "amount": 1000, "amount_received": 1000, "currency": "usd", "metadata": intent.metadata}
    deliver(db, "payment_intent.succeeded", {**obj, "payment_method": "pm_card_visa"}, FEB_28)
    default = db.execute(
        text("SELECT id FROM payment_methods WHERE user_id = :u AND is_default"), {"u": user}
    ).scalar_one()
    assert default == newer != visa


def test_attempt_0_crash_then_card_change_replays_the_same_request(
    db: Session, fake: StrictFakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attempt 0's key names the attempt, and the attempt row stores the card: after a crash
    and a card change the rerun sends the identical request (the strict provider would reject
    the same key with another card), learns it was paid, and charges nothing else."""
    user, sid, _visa = subscription_on(db, "pm_card_visa")
    renew_and_crash(db, fake, sid, monkeypatch, now=FEB_28)
    other = add_card(db, user, "pm_card_mastercard")
    service.change_payment_method(db, user, sid, other, now=FEB_28 + timedelta(minutes=1))
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28 + timedelta(minutes=1), period_end=FEB_28) == (
        "renewed"
    )
    assert charged_cards(fake) == ["pm_card_visa", "pm_card_visa"]  # the same request, twice
    assert fake.count("charge") == 1
    (order,) = renewal_orders(db, sid)
    (attempt,) = attempts(db, order.id)
    assert (attempt.attempt, attempt.provider_payment_method_id) == (0, "pm_card_visa")


def test_attempt_0_declined_then_crash_then_card_change_charges_the_new_card(
    db: Session, fake: StrictFakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The replay of the crashed attempt says it was declined; the customer has since switched
    cards, so a fresh attempt on the new card follows in the same run, without dunning."""
    user, sid, _declined = subscription_on(db, "pm_card_declined")
    renew_and_crash(db, fake, sid, monkeypatch, now=FEB_28)
    good = add_card(db, user, "pm_card_visa")
    service.change_payment_method(db, user, sid, good, now=FEB_28 + timedelta(minutes=1))
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28 + timedelta(minutes=1), period_end=FEB_28) == (
        "renewed"
    )
    (order,) = renewal_orders(db, sid)
    assert [(a.attempt, a.provider_payment_method_id) for a in attempts(db, order.id)] == [
        (0, "pm_card_declined"),
        (0, "pm_card_visa"),
    ]
    assert emails(db, "dunning") == []
    assert sub_row(db, sid).status == "active"


def test_same_card_crash_records_the_replayed_failure_and_duns(
    db: Session, fake: StrictFakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    _user, sid, _declined = subscription_on(db, "pm_card_declined")
    renew_and_crash(db, fake, sid, monkeypatch, now=FEB_28)
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28 + timedelta(minutes=1), period_end=FEB_28) == (
        "payment_failed"
    )
    assert fake.count("charge") == 1
    assert (sub_row(db, sid).status, len(emails(db, "dunning"))) == ("past_due", 1)


def test_requires_action_keeps_the_client_secret(db: Session, fake: StrictFakeProvider) -> None:
    _user, sid, _card = subscription_on(db, "pm_card_authentication_required")
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28) == "requires_action"
    (order,) = renewal_orders(db, sid)
    (payment,) = payments(db, order.id)
    assert payment.status == "requires_action"
    assert payment.client_secret == f"{payment.provider_payment_id}_secret"
    assert payments_repo.pending_actions(db, [order.id])[order.id].client_secret == payment.client_secret


def test_abandoned_requires_action_intent_is_canceled_before_the_retry(db: Session, fake: StrictFakeProvider) -> None:
    _user, sid, _card = subscription_on(db, "pm_card_authentication_required")
    renewals.renew_subscription(db, fake, sid, now=FEB_28)
    (order,) = renewal_orders(db, sid)
    (old,) = payments(db, order.id)

    assert renewals.renew_subscription(db, fake, sid, now=FEB_28 + timedelta(days=1), retry_count=0) == (
        "requires_action"
    )
    assert fake.get_payment_intent(old.provider_payment_id).status == "canceled"
    statuses = [p.status for p in payments(db, order.id)]
    assert statuses == ["canceled", "requires_action"]
    # The provider's payment_intent.canceled webhook for the old intent leaves the order alone.
    deliver(
        db,
        "payment_intent.canceled",
        {"id": old.provider_payment_id, "amount": 1000, "currency": "usd", "metadata": {"order_id": str(order.id)}},
        FEB_28 + timedelta(days=1, minutes=1),
    )
    assert renewal_orders(db, sid)[0].status == "pending"
    newest = payments(db, order.id)[-1]
    assert payments_repo.pending_actions(db, [order.id])[order.id].provider_payment_id == newest.provider_payment_id


def test_requires_action_completed_before_the_retry_is_recorded_without_charging(
    db: Session, fake: StrictFakeProvider
) -> None:
    """The customer confirmed 3DS but the webhook hasn't been processed: the retry asks the
    provider first, records the payment, and charges nothing."""
    _user, sid, _card = subscription_on(db, "pm_card_authentication_required")
    renewals.renew_subscription(db, fake, sid, now=FEB_28)
    (order,) = renewal_orders(db, sid)
    (payment,) = payments(db, order.id)
    fake.set_intent_status(payment.provider_payment_id, "succeeded")

    assert renewals.renew_subscription(db, fake, sid, now=FEB_28 + timedelta(days=1), retry_count=0) == "renewed"
    assert fake.count("charge") == 1
    assert [p.status for p in payments(db, order.id)] == ["succeeded"]
    sub = sub_row(db, sid)
    assert (sub.status, sub.current_period_end, sub.retry_count) == ("active", MAR_31, 0)


def test_3ds_completed_by_webhook_renews(db: Session, fake: StrictFakeProvider) -> None:
    _user, sid, _card = subscription_on(db, "pm_card_authentication_required")
    renewals.renew_subscription(db, fake, sid, now=FEB_28)
    (order,) = renewal_orders(db, sid)
    (payment,) = payments(db, order.id)
    obj = {"id": payment.provider_payment_id, "amount": 1000, "amount_received": 1000, "currency": "usd"}
    deliver(db, "payment_intent.succeeded", obj, FEB_28 + timedelta(hours=1))
    assert (sub_row(db, sid).status, sub_row(db, sid).current_period_end) == ("active", MAR_31)
    assert payments_repo.pending_actions(db, [order.id]) == {}


def test_unrecorded_attempt_older_than_the_replay_window_is_flagged_not_replayed(
    db: Session, fake: StrictFakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The provider forgets idempotency keys after a day, so replaying an old unrecorded attempt
    could charge again: a person decides instead."""
    _user, sid, _visa = subscription_on(db, "pm_card_visa")
    renew_and_crash(db, fake, sid, monkeypatch, now=FEB_28)
    later = FEB_28 + renewals.REPLAY_WINDOW + timedelta(minutes=1)
    assert renewals.renew_subscription(db, fake, sid, now=later, period_end=FEB_28) == "stale"
    assert fake.count("charge") == 1 and len([c for c in fake.calls if c[0] == "charge_off_session"]) == 1
    flagged = db.execute(text("SELECT after FROM audit_log WHERE action = 'payment.needs_review'")).scalar_one()
    assert flagged["reason"] == "unrecorded_charge_attempt"


def test_processing_charge_that_failed_at_the_provider_is_settled_by_lookup(db: Session) -> None:
    """A debit still `processing` in our rows but failed at the provider (its webhook lost):
    the next run records the failure from the lookup and charges nothing new."""
    from tests.factories.subscriptions import processing_provider

    fake = processing_provider()
    _user, sid, _card = subscription_on(db, "pm_card_processing")
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28) == "processing"
    (order,) = renewal_orders(db, sid)
    (payment,) = payments(db, order.id)
    fake.set_intent_status(payment.provider_payment_id, "requires_payment_method")
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28 + timedelta(hours=1), period_end=FEB_28) == (
        "processing"
    )
    assert payments(db, order.id)[0].status == "failed"
    assert fake.count("charge") == 1


def test_an_intent_the_provider_no_longer_knows_counts_as_canceled(db: Session) -> None:
    """The in-memory FakeProvider forgets its intents when the dev server restarts: an open
    3DS payment it can't find never collected, so the retry goes ahead instead of failing
    forever on resource_missing."""
    _user, sid, _card = subscription_on(db, "pm_card_authentication_required")
    renewals.renew_subscription(db, strict_provider(), sid, now=FEB_28)
    restarted = strict_provider()
    assert renewals.renew_subscription(db, restarted, sid, now=FEB_28 + timedelta(days=1), retry_count=0) == (
        "requires_action"
    )
    (order,) = renewal_orders(db, sid)
    assert [p.status for p in payments(db, order.id)] == ["canceled", "requires_action"]
    assert restarted.count("charge") == 1
