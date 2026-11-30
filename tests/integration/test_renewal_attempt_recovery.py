"""Renewal attempts whose outcome was never recorded, past the provider's idempotency window
(the attempt is looked up by its metadata instead of replayed), and attempts the provider
refuses outright (abandoned, so they can't block the current card). Also Stripe's shape of an
off-session 3D Secure decline: the intent in requires_payment_method, then a
payment_intent.payment_failed webhook with authentication_required."""

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.payments.provider import ProviderError
from app.repositories import payments as payments_repo
from app.services import renewals
from app.services import subscriptions as service
from tests.factories.subscriptions import StrictFakeProvider, add_card, emails, renewal_orders, strict_provider, sub_row
from tests.integration.test_renewal_attempts import (
    FEB_28,
    MAR_31,
    Crash,
    attempts,
    charged_cards,
    deliver,
    payments,
    renew_and_crash,
    subscription_on,
)

LATER = FEB_28 + renewals.REPLAY_WINDOW + timedelta(minutes=1)


@pytest.fixture
def fake() -> StrictFakeProvider:
    return strict_provider()


def die_before_the_provider_call(db: Session, fake: StrictFakeProvider, sid: int, **kw: Any) -> None:
    """The attempt row is committed, then the worker dies (or the provider call never got
    through) before anything reached the provider."""
    with pytest.MonkeyPatch.context() as m:
        m.setattr(fake, "charge_off_session", lambda **_: (_ for _ in ()).throw(Crash()))
        with pytest.raises(Crash):
            renewals.renew_subscription(db, fake, sid, **kw)
    db.rollback()


def abandoned_audits(db: Session) -> list[dict[str, Any]]:
    return list(db.execute(text("SELECT after FROM audit_log WHERE action = 'charge_attempt.abandoned'")).scalars())


def test_an_old_unrecorded_attempt_that_charged_is_found_by_metadata_and_recorded(
    db: Session, fake: StrictFakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Past the replay window the attempt is not replayed (that could charge twice): the
    provider is searched for its charge_attempt_id, the intent found is recorded, and the
    period is paid with no second charge."""
    _user, sid, _visa = subscription_on(db, "pm_card_visa")
    renew_and_crash(db, fake, sid, monkeypatch, now=FEB_28)
    assert renewals.renew_subscription(db, fake, sid, now=LATER, period_end=FEB_28) == "renewed"
    assert len(charged_cards(fake)) == 1 and fake.count("charge") == 1
    (order,) = renewal_orders(db, sid)
    (attempt,) = attempts(db, order.id)
    assert ("find_payment_intents", {"charge_attempt_id": str(attempt.id)}) in fake.calls
    assert attempt.provider_payment_id is not None and attempt.abandoned_at is None
    assert [p.status for p in payments(db, order.id)] == ["succeeded"]
    assert sub_row(db, sid).current_period_end == MAR_31
    assert db.execute(text("SELECT count(*) FROM audit_log WHERE action = 'payment.needs_review'")).scalar_one() == 0


def test_an_old_unrecorded_attempt_that_never_reached_the_provider_is_abandoned_and_charged_afresh(
    db: Session, fake: StrictFakeProvider
) -> None:
    """The provider has no intent for the attempt: nothing was charged. It is marked abandoned
    and a fresh attempt charges the period, instead of the subscription sitting unbilled."""
    _user, sid, _visa = subscription_on(db, "pm_card_visa")
    die_before_the_provider_call(db, fake, sid, now=FEB_28)
    assert fake.count("charge") == 0
    assert renewals.renew_subscription(db, fake, sid, now=LATER, period_end=FEB_28) == "renewed"
    (order,) = renewal_orders(db, sid)
    first, second = attempts(db, order.id)
    assert first.abandoned_at is not None and first.provider_payment_id is None
    assert second.abandoned_at is None and second.provider_payment_id is not None
    assert fake.count("charge") == 1
    (audit,) = abandoned_audits(db)
    assert (audit["reason"], audit["charge_attempt_id"]) == ("no_intent_at_provider", first.id)
    # And it stays settled: nothing is flagged or replayed on a later run.
    assert renewals.renew_subscription(db, fake, sid, now=LATER + timedelta(hours=1), period_end=FEB_28) == "not_due"


def test_an_old_unrecorded_3ds_attempt_is_canceled_then_the_new_card_charged(
    db: Session, fake: StrictFakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The old attempt's intent is waiting for 3D Secure: it is canceled first (the customer
    could otherwise still confirm it), recorded, and the card they switched to is charged."""
    user, sid, _card = subscription_on(db, "pm_card_authentication_required")
    renew_and_crash(db, fake, sid, monkeypatch, now=FEB_28)
    visa = add_card(db, user, "pm_card_visa")
    service.change_payment_method(db, user, sid, visa, now=FEB_28 + timedelta(minutes=1))
    assert renewals.renew_subscription(db, fake, sid, now=LATER, period_end=FEB_28) == "renewed"
    (order,) = renewal_orders(db, sid)
    old, new = payments(db, order.id)
    assert (old.status, new.status) == ("canceled", "succeeded")
    assert fake.get_payment_intent(old.provider_payment_id).status == "canceled"
    assert charged_cards(fake) == ["pm_card_authentication_required", "pm_card_visa"]


def refuse_card(fake: StrictFakeProvider, monkeypatch: pytest.MonkeyPatch, pm: str) -> None:
    """The provider rejects charges on `pm` outright (Stripe 400: the card was detached)."""
    real = fake.charge_off_session

    def charge(**kwargs: Any) -> Any:
        if kwargs["payment_method_id"] == pm:
            raise ProviderError(
                "resource_missing", "No such PaymentMethod attached to this customer", kind="invalid_request"
            )
        return real(**kwargs)

    monkeypatch.setattr(fake, "charge_off_session", charge)


def test_a_replay_the_provider_refuses_is_abandoned_and_the_new_card_is_charged(
    db: Session, fake: StrictFakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The crashed attempt on card A never reached the provider, and the customer switched to
    card B and detached A. The replay of A is refused (400): it can't have charged, so it is
    abandoned and B is charged in the same run."""
    user, sid, _visa = subscription_on(db, "pm_card_visa")
    die_before_the_provider_call(db, fake, sid, now=FEB_28)
    card_b = add_card(db, user, "pm_card_mastercard")
    service.change_payment_method(db, user, sid, card_b, now=FEB_28 + timedelta(minutes=1))
    refuse_card(fake, monkeypatch, "pm_card_visa")
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28 + timedelta(minutes=2), period_end=FEB_28) == (
        "renewed"
    )
    (order,) = renewal_orders(db, sid)
    first, second = attempts(db, order.id)
    assert (first.provider_payment_method_id, first.abandoned_at is not None) == ("pm_card_visa", True)
    assert (second.provider_payment_method_id, second.provider_payment_id is not None) == ("pm_card_mastercard", True)
    assert emails(db, "dunning") == []
    assert [a["reason"] for a in abandoned_audits(db)] == ["refused_by_provider"]


def test_a_fresh_attempt_the_provider_refuses_is_a_failed_charge_not_a_dead_end(
    db: Session, fake: StrictFakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    _user, sid, _visa = subscription_on(db, "pm_card_visa")
    refuse_card(fake, monkeypatch, "pm_card_visa")
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28) == "payment_failed"
    sub = sub_row(db, sid)
    assert (sub.status, sub.retry_count) == ("past_due", 0)
    (mail,) = emails(db, "dunning")
    assert mail.payload["context"]["reason"] == "resource_missing"
    (order,) = renewal_orders(db, sid)
    (attempt,) = attempts(db, order.id)
    assert attempt.abandoned_at is not None
    # The retry makes a new attempt rather than replaying the refused one forever.
    monkeypatch.undo()
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28 + timedelta(days=1), retry_count=0) == "renewed"
    assert len(attempts(db, order.id)) == 2


def test_stripe_payment_failed_webhook_for_an_off_session_3ds_decline_keeps_the_action(
    db: Session, fake: StrictFakeProvider
) -> None:
    """After the off-session 402 authentication_required, Stripe sends payment_intent.payment_failed
    (last_payment_error.code authentication_required, status requires_payment_method). The
    renewal's payment stays requires_action with its client_secret, so GET /account/subscriptions
    keeps offering confirmCardPayment, and the customer's confirmation then pays the period."""
    _user, sid, _card = subscription_on(db, "pm_card_authentication_required")
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28) == "requires_action"
    (order,) = renewal_orders(db, sid)
    (payment,) = payments(db, order.id)
    obj = {
        "id": payment.provider_payment_id,
        "object": "payment_intent",
        "status": "requires_payment_method",
        "amount": 1000,
        "currency": "usd",
        "client_secret": payment.client_secret,
        "last_payment_error": {"code": "authentication_required", "message": "Authentication required"},
        "metadata": fake.get_payment_intent(payment.provider_payment_id).metadata,
    }
    assert deliver(db, "payment_intent.payment_failed", obj, FEB_28 + timedelta(seconds=5)) is None
    (after,) = payments(db, order.id)
    assert (after.status, after.client_secret) == ("requires_action", payment.client_secret)
    assert payments_repo.pending_actions(db, [order.id])[order.id].client_secret == payment.client_secret
    assert renewal_orders(db, sid)[0].status == "pending"

    done = {**obj, "status": "succeeded", "amount_received": 1000, "last_payment_error": None}
    deliver(db, "payment_intent.succeeded", done, FEB_28 + timedelta(minutes=5))
    assert (sub_row(db, sid).status, sub_row(db, sid).current_period_end) == ("active", MAR_31)


def test_a_real_off_session_failure_webhook_still_fails_the_payment(db: Session, fake: StrictFakeProvider) -> None:
    _user, sid, _card = subscription_on(db, "pm_card_authentication_required")
    renewals.renew_subscription(db, fake, sid, now=FEB_28)
    (order,) = renewal_orders(db, sid)
    (payment,) = payments(db, order.id)
    obj = {
        "id": payment.provider_payment_id,
        "amount": 1000,
        "currency": "usd",
        "last_payment_error": {"code": "payment_intent_authentication_failure", "message": "3DS failed"},
    }
    deliver(db, "payment_intent.payment_failed", obj, FEB_28 + timedelta(minutes=5))
    assert payments(db, order.id)[0].status == "failed"
    assert payments_repo.pending_actions(db, [order.id]) == {}


def test_a_late_authentication_required_failure_never_reopens_a_failed_order(
    db: Session, fake: StrictFakeProvider
) -> None:
    """A payment_failed event remapped to requires_action (authentication_required) is still a
    failure report: arriving after the payment and its order failed, it must not move either
    back (failed -> requires_action, failed -> pending)."""
    _user, sid, _card = subscription_on(db, "pm_card_authentication_required")
    renewals.renew_subscription(db, fake, sid, now=FEB_28)
    (order,) = renewal_orders(db, sid)
    (payment,) = payments(db, order.id)
    failed = {
        "id": payment.provider_payment_id,
        "amount": 1000,
        "currency": "usd",
        "last_payment_error": {"code": "payment_intent_authentication_failure", "message": "3DS failed"},
    }
    deliver(db, "payment_intent.payment_failed", failed, FEB_28 + timedelta(minutes=5))
    assert payments(db, order.id)[0].status == "failed"
    assert renewal_orders(db, sid)[0].status == "failed"

    remapped = {
        **failed,
        "status": "requires_payment_method",
        "client_secret": payment.client_secret,
        "last_payment_error": {"code": "authentication_required", "message": "Authentication required"},
    }
    deliver(db, "payment_intent.payment_failed", remapped, FEB_28 + timedelta(minutes=10))
    assert payments(db, order.id)[0].status == "failed"
    assert renewal_orders(db, sid)[0].status == "failed"
    assert payments_repo.pending_actions(db, [order.id]) == {}


def test_a_remapped_authentication_required_failure_never_reopens_an_order_that_gave_up(
    db: Session, fake: StrictFakeProvider
) -> None:
    """The payment still waits for 3D Secure but its order already failed (the retries gave
    up): the remapped failure leaves the payment's action in place and the order failed."""
    _user, sid, _card = subscription_on(db, "pm_card_authentication_required")
    renewals.renew_subscription(db, fake, sid, now=FEB_28)
    (order,) = renewal_orders(db, sid)
    (payment,) = payments(db, order.id)
    assert payment.status == "requires_action"
    db.execute(text("UPDATE orders SET status = 'failed' WHERE id = :id"), {"id": order.id})
    remapped = {
        "id": payment.provider_payment_id,
        "object": "payment_intent",
        "status": "requires_payment_method",
        "amount": 1000,
        "currency": "usd",
        "client_secret": payment.client_secret,
        "last_payment_error": {"code": "authentication_required", "message": "Authentication required"},
        "metadata": fake.get_payment_intent(payment.provider_payment_id).metadata,
    }
    deliver(db, "payment_intent.payment_failed", remapped, FEB_28 + timedelta(minutes=5))
    assert payments(db, order.id)[0].status == "requires_action"
    assert renewal_orders(db, sid)[0].status == "failed"
