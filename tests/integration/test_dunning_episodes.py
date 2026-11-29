"""Dunning across more than one episode on the same subscription, retry keys that follow the
card, and a second payment for a period that is already paid."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock
from app.payments.provider import ProviderError
from app.services import renewals
from app.services import subscriptions as service
from tests.factories.subscriptions import (
    T0,
    StrictFakeProvider,
    add_card,
    deliver_intent_event,
    emails,
    jobs_of,
    make_recurring,
    make_subscription,
    make_user,
    renewal_orders,
    strict_provider,
    sub_row,
    tick,
    use_provider,
)

FEB_28 = datetime(2031, 2, 28, 12, tzinfo=UTC)
MAR_31 = datetime(2031, 3, 31, 12, tzinfo=UTC)
APR_30 = datetime(2031, 4, 30, 12, tzinfo=UTC)


@pytest.fixture
def fake() -> StrictFakeProvider:
    return strict_provider()


def setup(db: Session) -> tuple[int, int, int, int]:
    """(user, subscription, declined card, good card): an active subscription on the declined
    card whose Jan 31 -> Feb 28 period has ended."""
    user = make_user(db)
    good = add_card(db, user, "pm_card_visa", default=False)
    bad = add_card(db, user, "pm_card_declined")
    _, price = make_recurring(db, amount_cents=1000)
    sid = make_subscription(db, user, price, period_start=T0, anchor_day=31, payment_method_id=bad)
    return user, sid, bad, good


def use_card(db: Session, sid: int, card: int) -> None:
    db.execute(text("UPDATE subscriptions SET payment_method_id = :pm WHERE id = :id"), {"pm": card, "id": sid})
    db.commit()


def test_a_second_dunning_episode_in_a_later_period_is_retried_and_ends(
    db: Session, fake: StrictFakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: the retry dedupe key was retry:<id>:<retry_count>; retry_count resets after
    a recovery, so the next period's retries were blocked by the old keys forever."""
    use_provider(monkeypatch, fake)
    _, sid, bad, good = setup(db)
    clock = FrozenClock(FEB_28 + timedelta(minutes=1))

    # Episode 1: Feb 28 declined, Mar 1 retry on a good card succeeds.
    assert tick(db, clock) == 1
    assert sub_row(db, sid).status == "past_due"
    use_card(db, sid, good)
    clock.advance(days=1)
    assert tick(db, clock) == 1
    sub = sub_row(db, sid)
    assert (sub.status, sub.retry_count, sub.current_period_end) == ("active", 0, MAR_31)

    # Episode 2: Mar 31 declined again, at the same retry_count 0.
    use_card(db, sid, bad)
    clock = FrozenClock(MAR_31 + timedelta(minutes=1))
    assert tick(db, clock) == 1
    sub = sub_row(db, sid)
    assert (sub.status, sub.retry_count) == ("past_due", 0)

    # Retries 1, 3 and 5 days after the first failure all run, then it is canceled.
    for days, expected in ((1, ("past_due", 1)), (3, ("past_due", 2)), (5, ("canceled", 2))):
        clock = FrozenClock(MAR_31 + timedelta(days=days, minutes=2))
        assert tick(db, clock) == 1, f"retry at +{days}d did not run"
        sub = sub_row(db, sid)
        assert (sub.status, sub.retry_count) == expected

    keys = [j.dedupe_key for j in jobs_of(db, "renew_subscription") if j.dedupe_key.startswith("retry:")]
    assert len(keys) == len(set(keys)) == 4  # 1 retry in episode 1, 3 in episode 2
    assert sum(k.endswith(":0") for k in keys) == 2  # retry_count 0 in both episodes
    (canceled,) = emails(db, "subscription_canceled")
    assert canceled.payload["context"]["reason"] == "retries_exhausted"


def test_switching_back_to_a_card_in_a_later_episode_enqueues_a_retry(db: Session, fake: StrictFakeProvider) -> None:
    """card_retry:<id>:<retry_count>:<pm> collided across episodes the same way."""
    user, sid, bad, good = setup(db)
    renewals.renew_subscription(db, fake, sid, now=FEB_28)
    service.change_payment_method(db, user, sid, good, now=FEB_28 + timedelta(hours=1))
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28 + timedelta(hours=1), retry_count=0) == "renewed"

    use_card(db, sid, bad)
    renewals.renew_subscription(db, fake, sid, now=MAR_31)
    assert (sub_row(db, sid).status, sub_row(db, sid).retry_count) == ("past_due", 0)
    service.change_payment_method(db, user, sid, good, now=MAR_31 + timedelta(hours=1))
    card_retries = [j for j in jobs_of(db, "renew_subscription") if j.dedupe_key.startswith("card_retry:")]
    assert len(card_retries) == 2
    assert renewals.renew_subscription(db, fake, sid, now=MAR_31 + timedelta(hours=1), retry_count=0) == "renewed"
    assert sub_row(db, sid).current_period_end == APR_30


def test_strict_fake_refuses_a_key_replayed_with_another_card(fake: StrictFakeProvider) -> None:
    args = {"amount_cents": 100, "currency": "USD", "customer_id": "cus_1", "metadata": {}}
    fake.charge_off_session(payment_method_id="pm_card_visa", idempotency_key="k", **args)  # type: ignore[arg-type]
    with pytest.raises(ProviderError):
        fake.charge_off_session(payment_method_id="pm_card_mastercard", idempotency_key="k", **args)  # type: ignore[arg-type]


class Crash(Exception):
    pass


def test_retry_rerun_after_a_crash_and_a_card_switch_charges_the_new_card(
    db: Session, fake: StrictFakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retry 1 is charged on card A, the worker dies before recording, the customer switches to
    card B. The rerun must not replay retry 1's key with card B (the provider refuses it, and
    the subscription would be stuck past due): the card is part of the retry key."""
    user, sid, _bad, good = setup(db)
    renewals.renew_subscription(db, fake, sid, now=FEB_28)
    (order,) = renewal_orders(db, sid)

    real = renewals.record_charge
    with monkeypatch.context() as m:
        m.setattr(renewals, "record_charge", lambda *a, **k: (_ for _ in ()).throw(Crash()))
        with pytest.raises(Crash):
            renewals.renew_subscription(db, fake, sid, now=FEB_28 + timedelta(days=1), retry_count=0)
    db.rollback()
    assert renewals.record_charge is real

    service.change_payment_method(db, user, sid, good, now=FEB_28 + timedelta(days=1, hours=1))
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28 + timedelta(days=1, hours=1), retry_count=0) == (
        "renewed"
    )
    assert sub_row(db, sid).current_period_end == MAR_31
    keys = [k for (op, k) in fake._by_key if op == "charge"]
    rows = db.execute(
        text("SELECT id, attempt, provider_payment_method_id FROM charge_attempts WHERE order_id = :o ORDER BY id"),
        {"o": order.id},
    ).all()
    # The crashed retry on card A is replayed (same key, same card: no idempotency error) to
    # learn it was declined; only then is card B charged, under a fresh attempt.
    assert [(r.attempt, r.provider_payment_method_id) for r in rows] == [
        (0, "pm_card_declined"),
        (1, "pm_card_declined"),
        (1, "pm_card_visa"),
    ]
    assert keys == [f"order:{order.id}:attempt:{r.id}" for r in rows]


def test_same_card_rerun_after_a_crash_reuses_the_key_and_charges_once(
    db: Session, fake: StrictFakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    _user, sid, _bad, good = setup(db)
    renewals.renew_subscription(db, fake, sid, now=FEB_28)
    use_card(db, sid, good)
    with monkeypatch.context() as m:
        m.setattr(renewals, "record_charge", lambda *a, **k: (_ for _ in ()).throw(Crash()))
        with pytest.raises(Crash):
            renewals.renew_subscription(db, fake, sid, now=FEB_28 + timedelta(days=1), retry_count=0)
    db.rollback()
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28 + timedelta(days=1), retry_count=0) == "renewed"
    assert fake.count("charge") == 2  # the declined renewal + one retry, not two


def test_old_3ds_intent_is_canceled_before_a_retry_so_it_cannot_pay_the_period_again(
    db: Session, fake: StrictFakeProvider
) -> None:
    """requires_action leaves the first intent open. Before a retry on another card charges,
    the renewal asks the provider about it and cancels it, so the customer (or bank) can no
    longer complete it on top of the retry. Were money to move on it anyway, the canceled
    payment's success is flagged for a person, and the period advances only once."""
    user = make_user(db)
    three_ds = add_card(db, user, "pm_card_authentication_required")
    good = add_card(db, user, "pm_card_visa", default=False)
    _, price = make_recurring(db, amount_cents=1000)
    sid = make_subscription(db, user, price, period_start=T0, anchor_day=31, payment_method_id=three_ds)
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28) == "requires_action"
    (order,) = renewal_orders(db, sid)
    old_intent = db.execute(text("SELECT provider_payment_id FROM payments WHERE order_id = :o"), {"o": order.id})
    old_id = old_intent.scalar_one()

    service.change_payment_method(db, user, sid, good, now=FEB_28 + timedelta(hours=1))
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28 + timedelta(hours=1), retry_count=0) == "renewed"
    assert fake.get_payment_intent(old_id).status == "canceled"
    assert ("cancel_payment_intent", {"id": old_id}) in fake.calls
    old_status = db.execute(text("SELECT status FROM payments WHERE provider_payment_id = :p"), {"p": old_id})
    assert old_status.scalar_one() == "canceled"
    assert db.execute(text("SELECT count(*) FROM audit_log WHERE action = 'payment.needs_review'")).scalar_one() == 0

    deliver_intent_event(db, "payment_intent.succeeded", old_id, order.id, 1000, FEB_28 + timedelta(hours=2))
    flagged = db.execute(text("SELECT entity_id, after FROM audit_log WHERE action = 'payment.needs_review'")).one()
    assert flagged.after["reason"] == "illegal_transition"
    old_payment = db.execute(text("SELECT id FROM payments WHERE provider_payment_id = :p"), {"p": old_id}).scalar()
    assert flagged.entity_id == old_payment
    assert sub_row(db, sid).current_period_end == MAR_31
    assert len([e for e in emails(db, "dunning")]) == 1


def test_requires_action_dunning_email_asks_to_confirm_the_payment(db: Session, fake: StrictFakeProvider) -> None:
    from app.emails import load_template

    user = make_user(db)
    card = add_card(db, user, "pm_card_authentication_required")
    _, price = make_recurring(db)
    sid = make_subscription(db, user, price, period_start=T0, anchor_day=31, payment_method_id=card)
    renewals.renew_subscription(db, fake, sid, now=FEB_28)
    (mail,) = emails(db, "dunning")
    subject, body, _ = load_template("dunning")(mail.payload["context"])
    assert subject.startswith("Confirm your payment") and "account page" in body
