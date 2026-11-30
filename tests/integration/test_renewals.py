"""The renewal job: pricing the period, charging off-session, recording success and failure,
dunning, cancel at period end, and payment completed later by webhook."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock
from app.domain.lines import TaxResult
from app.payments.fake import FakeProvider
from app.payments.provider import ChargeResult, ProviderError
from app.repositories import payments as payments_repo
from app.services import renewals, webhooks
from tests.factories.subscriptions import (
    T0,
    add_card,
    emails,
    fake_provider,
    make_discount,
    make_recurring,
    make_subscription,
    make_user,
    paid_order,
    receipts_for,
    renewal_orders,
    sub_events,
    sub_row,
)

FEB_28 = datetime(2031, 2, 28, 12, tzinfo=UTC)
MAR_31 = datetime(2031, 3, 31, 12, tzinfo=UTC)


@pytest.fixture
def fake() -> FakeProvider:
    return fake_provider()


def charge_keys(fake: FakeProvider) -> list[str]:
    return [k for (op, k) in fake._by_key if op == "charge"]


def attempts(db: Session, order_id: int) -> list[Any]:
    return list(
        db.execute(text("SELECT * FROM charge_attempts WHERE order_id = :o ORDER BY id"), {"o": order_id}).all()
    )


def attempt_keys(db: Session, order_id: int) -> list[str]:
    """One idempotency key per charge attempt row: "order:<id>:attempt:<attempt id>"."""
    return [f"order:{order_id}:attempt:{a.id}" for a in attempts(db, order_id)]


def setup_due(
    db: Session, *, pm: str | None = "pm_card_visa", amount_cents: int = 1000, quantity: int = 1, **sub: Any
) -> tuple[int, int]:
    """An active subscription whose period Jan 31 -> Feb 28 has ended. Returns (user, sub)."""
    user = make_user(db)
    card = add_card(db, user, pm) if pm else None
    _, price = make_recurring(db, amount_cents=amount_cents, name="Editor Pro")
    paid_order(db, user, [(make_recurring(db)[1], 1)], paid_at=T0 - timedelta(days=40))  # a billing address
    sid = make_subscription(
        db, user, price, period_start=T0, anchor_day=31, payment_method_id=card, quantity=quantity, **sub
    )
    return user, sid


def renew(db: Session, fake: FakeProvider, sid: int, now: datetime, **kw: Any) -> str:
    return renewals.renew_subscription(db, fake, sid, now=now, **kw)


# --- success ------------------------------------------------------------------------------


def test_successful_renewal_charges_once_pays_the_order_and_extends_from_the_anchor(
    db: Session, fake: FakeProvider
) -> None:
    user, sid = setup_due(db, quantity=2)
    now = FEB_28 + timedelta(minutes=3)
    assert renew(db, fake, sid, now) == "renewed"

    sub = sub_row(db, sid)
    assert sub.status == "active"
    assert (sub.current_period_start, sub.current_period_end) == (FEB_28, MAR_31)  # anchor 31, not Mar 28
    (order,) = renewal_orders(db, sid)
    assert (order.kind, order.status, order.period_start, order.user_id) == ("renewal", "paid", FEB_28, user)
    assert (order.subtotal_cents, order.discount_cents, order.tax_cents, order.total_cents) == (2000, 0, 0, 2000)
    assert order.billing_address["postal_code"] == "94000"  # from the most recent order
    item = db.execute(text("SELECT * FROM order_items WHERE order_id = :o"), {"o": order.id}).one()
    assert (item.product_name, item.unit_amount_cents, item.quantity, item.line_total_cents) == (
        "Editor Pro",
        1000,
        2,
        2000,
    )
    assert item.price_kind == "recurring" and item.delivers_license_key is False
    payment = db.execute(text("SELECT * FROM payments WHERE order_id = :o"), {"o": order.id}).one()
    assert (payment.status, payment.amount_cents, payment.provider) == ("succeeded", 2000, "fake")
    assert charge_keys(fake) == attempt_keys(db, order.id)
    assert len(charge_keys(fake)) == 1
    assert fake.count("charge") == 1
    last = sub_events(db, sid)[-1]
    assert (last.from_status, last.to_status, last.reason, last.order_id) == ("active", "active", "renewed", order.id)
    (receipt,) = receipts_for(db, order.id)  # one receipt, never two
    assert receipt.payload["template"] == "renewal_receipt"
    ctx = receipt.payload["context"]
    assert (ctx["order_number"], ctx["amount_cents"], ctx["period_end"]) == (order.number, 2000, MAR_31.isoformat())
    actions = set(
        db.execute(
            text("SELECT action FROM audit_log WHERE (entity_type, entity_id) IN (('payment', :p), ('order', :o))"),
            {"p": payment.id, "o": order.id},
        ).scalars()
    )
    assert {"payment.succeeded", "order.paid"} <= actions


def test_renewal_charges_the_subscription_card_with_order_metadata(db: Session, fake: FakeProvider) -> None:
    _, sid = setup_due(db)
    renew(db, fake, sid, FEB_28)
    (_, call) = next(c for c in fake.calls if c[0] == "charge_off_session")
    assert call == {"amount_cents": 1000, "pm": "pm_card_visa"}
    assert db.execute(
        text("SELECT stripe_customer_id FROM users WHERE id = :u"), {"u": sub_row(db, sid).user_id}
    ).scalar()


def test_not_due_yet_does_nothing(db: Session, fake: FakeProvider) -> None:
    _, sid = setup_due(db)
    assert renew(db, fake, sid, FEB_28 - timedelta(seconds=1)) == "not_due"
    assert renewal_orders(db, sid) == [] and fake.count("charge") == 0


def test_a_job_for_an_old_period_does_nothing(db: Session, fake: FakeProvider) -> None:
    _, sid = setup_due(db)
    assert renew(db, fake, sid, FEB_28, period_end=FEB_28) == "renewed"
    assert renew(db, fake, sid, MAR_31 + timedelta(days=1), period_end=FEB_28) == "not_due"
    assert fake.count("charge") == 1


def test_rerun_after_success_is_a_no_op(db: Session, fake: FakeProvider) -> None:
    _, sid = setup_due(db)
    renew(db, fake, sid, FEB_28)
    assert renew(db, fake, sid, FEB_28 + timedelta(minutes=5)) == "not_due"
    assert len(renewal_orders(db, sid)) == 1 and fake.count("charge") == 1


def test_missing_subscription(db: Session, fake: FakeProvider) -> None:
    assert renew(db, fake, 999_999_999, FEB_28) == "missing"


def test_trial_converts_to_active_on_first_charge(db: Session, fake: FakeProvider) -> None:
    user = make_user(db)
    add_card(db, user)
    _, price = make_recurring(db, amount_cents=900, trial_days=14)
    paid_order(db, user, [(price, 1)], paid_at=T0)
    sid = db.execute(text("SELECT id FROM subscriptions WHERE user_id = :u"), {"u": user}).scalar_one()
    trial_end = T0 + timedelta(days=14)
    assert renew(db, fake, sid, trial_end) == "renewed"
    sub = sub_row(db, sid)
    assert sub.status == "active"
    assert (sub.current_period_start, sub.current_period_end) == (trial_end, datetime(2031, 3, 14, 12, tzinfo=UTC))
    assert [(e.from_status, e.to_status) for e in sub_events(db, sid)] == [(None, "trialing"), ("trialing", "active")]


# --- discounts and tax ---------------------------------------------------------------------


def test_repeating_percent_discount_applies_then_runs_out(db: Session, fake: FakeProvider) -> None:
    discount = make_discount(db, percent_off=15, duration="repeating", duration_periods=3)
    _, sid = setup_due(db, amount_cents=999, discount_id=discount, discount_periods_remaining=1)
    renew(db, fake, sid, FEB_28)
    first = renewal_orders(db, sid)[-1]
    assert (first.discount_cents, first.total_cents) == (150, 849)  # 15% of 9.99, half-up
    assert first.discount_id is None  # renewals don't redeem the code again
    assert sub_row(db, sid).discount_periods_remaining == 0

    renew(db, fake, sid, MAR_31)
    second = renewal_orders(db, sid)[-1]
    assert (second.discount_cents, second.total_cents) == (0, 999)
    assert sub_row(db, sid).discount_periods_remaining == 0


def test_forever_amount_discount_never_runs_out(db: Session, fake: FakeProvider) -> None:
    discount = make_discount(db, amount_off_cents=300, duration="forever")
    _, sid = setup_due(db, amount_cents=1000, discount_id=discount, discount_periods_remaining=None)
    renew(db, fake, sid, FEB_28)
    renew(db, fake, sid, MAR_31)
    assert [o.total_cents for o in renewal_orders(db, sid)] == [700, 700]
    assert sub_row(db, sid).discount_periods_remaining is None


def test_full_discount_renews_without_charging(db: Session, fake: FakeProvider) -> None:
    discount = make_discount(db, percent_off=100, duration="forever")
    _, sid = setup_due(db, discount_id=discount)
    assert renew(db, fake, sid, FEB_28) == "renewed"
    (order,) = renewal_orders(db, sid)
    assert (order.total_cents, order.status) == (0, "paid")
    assert fake.count("charge") == 0 and sub_row(db, sid).current_period_end == MAR_31


def test_tax_is_quoted_for_the_latest_billing_address(
    db: Session, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: dict[str, Any] = {}

    def quote_tax(session: Session, *, lines: Any, line_discounts: list[int], address: Any, now: datetime) -> TaxResult:
        seen.update(address=address, discounts=line_discounts, now=now)
        return TaxResult([88], [875], jurisdiction="CA-Springfield", detail={"rate_bps": 875})

    monkeypatch.setattr("app.services.tax.quote_tax", quote_tax)
    _, sid = setup_due(db)
    renew(db, fake, sid, FEB_28)
    (order,) = renewal_orders(db, sid)
    assert (order.subtotal_cents, order.tax_cents, order.total_cents) == (1000, 88, 1088)
    assert order.tax_detail == {"jurisdiction": "CA-Springfield", "rate_bps": 875}
    item = db.execute(text("SELECT * FROM order_items WHERE order_id = :o"), {"o": order.id}).one()
    assert (item.tax_cents, item.tax_rate_bps, item.tax_jurisdiction, item.line_total_cents) == (
        88,
        875,
        "CA-Springfield",
        1088,
    )
    assert seen["address"].postal_code == "94000" and seen["discounts"] == [0] and seen["now"] == FEB_28
    assert next(c for c in fake.calls if c[0] == "charge_off_session")[1]["amount_cents"] == 1088


# --- cancel at period end ------------------------------------------------------------------


def test_cancel_at_period_end_ends_without_charging(db: Session, fake: FakeProvider) -> None:
    _, sid = setup_due(db, cancel_at_period_end=True)
    assert renew(db, fake, sid, FEB_28 + timedelta(minutes=2)) == "canceled"
    sub = sub_row(db, sid)
    assert (sub.status, sub.ended_at) == ("canceled", FEB_28)
    assert sub.canceled_at is not None
    assert fake.count("charge") == 0 and renewal_orders(db, sid) == []
    last = sub_events(db, sid)[-1]
    assert (last.from_status, last.to_status, last.reason) == ("active", "canceled", "canceled_at_period_end")
    (mail,) = emails(db, "subscription_canceled")
    assert mail.payload["context"]["reason"] == "canceled_at_period_end"


# --- failures and dunning ------------------------------------------------------------------


def test_declined_card_goes_past_due_with_a_retry_tomorrow_and_a_dunning_email(db: Session, fake: FakeProvider) -> None:
    _, sid = setup_due(db, pm="pm_card_declined")
    now = FEB_28 + timedelta(minutes=1)
    assert renew(db, fake, sid, now) == "payment_failed"
    sub = sub_row(db, sid)
    assert (sub.status, sub.retry_count, sub.next_retry_at) == ("past_due", 0, now + timedelta(days=1))
    assert sub.current_period_end == FEB_28  # the period isn't advanced
    (order,) = renewal_orders(db, sid)
    assert order.status == "failed"
    payment = db.execute(text("SELECT * FROM payments WHERE order_id = :o"), {"o": order.id}).one()
    assert (payment.status, payment.failure_code) == ("failed", "card_declined")
    last = sub_events(db, sid)[-1]
    assert (last.from_status, last.to_status, last.order_id) == ("active", "past_due", order.id)
    (mail,) = emails(db, "dunning")
    assert mail.payload["context"]["reason"] == "card_declined"
    assert mail.payload["context"]["next_retry_at"] == (now + timedelta(days=1)).isoformat()


def test_retries_at_1_3_5_days_then_cancel(db: Session, fake: FakeProvider) -> None:
    _, sid = setup_due(db, pm="pm_card_declined")
    first = FEB_28
    renew(db, fake, sid, first)
    expected = [(1, first + timedelta(days=3)), (2, first + timedelta(days=5))]
    for days, (count, next_at) in zip((1, 3), expected, strict=True):
        assert renew(db, fake, sid, first + timedelta(days=days), retry_count=count - 1) == "payment_failed"
        sub = sub_row(db, sid)
        assert (sub.status, sub.retry_count, sub.next_retry_at) == ("past_due", count, next_at)
    assert renew(db, fake, sid, first + timedelta(days=5), retry_count=2) == "retries_exhausted"
    sub = sub_row(db, sid)
    assert (sub.status, sub.ended_at) == ("canceled", first + timedelta(days=5))
    (order,) = renewal_orders(db, sid)  # one order for the period, retried
    assert charge_keys(fake) == attempt_keys(db, order.id)
    assert [(a.attempt, a.provider_payment_method_id) for a in attempts(db, order.id)] == [
        (n, "pm_card_declined") for n in (0, 1, 2, 3)
    ]
    assert len(emails(db, "dunning")) == 3
    (mail,) = emails(db, "subscription_canceled")
    assert mail.payload["context"]["reason"] == "retries_exhausted"
    history = [(e.from_status, e.to_status) for e in sub_events(db, sid)]
    assert history[-4:] == [
        ("active", "past_due"),
        ("past_due", "past_due"),
        ("past_due", "past_due"),
        ("past_due", "canceled"),
    ]
    assert sub_events(db, sid)[-1].reason == "retries_exhausted"


def test_a_retry_job_for_an_old_retry_count_does_nothing(db: Session, fake: FakeProvider) -> None:
    _, sid = setup_due(db, pm="pm_card_declined")
    renew(db, fake, sid, FEB_28)
    renew(db, fake, sid, FEB_28 + timedelta(days=1), retry_count=0)
    assert renew(db, fake, sid, FEB_28 + timedelta(days=1), retry_count=0) == "not_due"
    assert fake.count("charge") == 2


def test_a_renewal_job_does_not_charge_a_past_due_subscription(db: Session, fake: FakeProvider) -> None:
    _, sid = setup_due(db, pm="pm_card_declined")
    renew(db, fake, sid, FEB_28)
    assert renew(db, fake, sid, FEB_28 + timedelta(hours=1), period_end=FEB_28) == "not_due"
    assert fake.count("charge") == 1


def test_retry_succeeds_after_card_update_and_extends_from_the_original_period(db: Session, fake: FakeProvider) -> None:
    user, sid = setup_due(db, pm="pm_card_declined")
    renew(db, fake, sid, FEB_28)
    good = add_card(db, user, "pm_card_mastercard")
    db.execute(text("UPDATE subscriptions SET payment_method_id = :pm WHERE id = :id"), {"pm": good, "id": sid})
    assert renew(db, fake, sid, FEB_28 + timedelta(days=2), retry_count=0) == "renewed"
    sub = sub_row(db, sid)
    assert (sub.status, sub.retry_count, sub.next_retry_at) == ("active", 0, None)
    assert (sub.current_period_start, sub.current_period_end) == (FEB_28, MAR_31)
    (order,) = renewal_orders(db, sid)
    assert order.status == "paid"
    statuses = db.execute(text("SELECT status FROM payments WHERE order_id = :o ORDER BY id"), {"o": order.id})
    assert list(statuses.scalars()) == ["failed", "succeeded"]
    assert sub_events(db, sid)[-1].from_status == "past_due"


def test_past_due_with_cancel_requested_ends_at_the_next_retry(db: Session, fake: FakeProvider) -> None:
    _, sid = setup_due(db, pm="pm_card_declined")
    renew(db, fake, sid, FEB_28)
    db.execute(text("UPDATE subscriptions SET cancel_at_period_end = true WHERE id = :id"), {"id": sid})
    now = FEB_28 + timedelta(days=1)
    assert renew(db, fake, sid, now, retry_count=0) == "canceled"
    assert (sub_row(db, sid).status, sub_row(db, sid).ended_at) == ("canceled", now)
    assert fake.count("charge") == 1


def test_authentication_required_goes_past_due_and_asks_the_customer(db: Session, fake: FakeProvider) -> None:
    _, sid = setup_due(db, pm="pm_card_authentication_required")
    assert renew(db, fake, sid, FEB_28) == "requires_action"
    sub = sub_row(db, sid)
    assert (sub.status, sub.retry_count) == ("past_due", 0)
    (order,) = renewal_orders(db, sid)
    assert order.status == "pending"
    payment = db.execute(text("SELECT * FROM payments WHERE order_id = :o"), {"o": order.id}).one()
    assert payment.status == "requires_action"
    (mail,) = emails(db, "dunning")
    assert mail.payload["context"]["reason"] == "authentication_required"


def _deliver_succeeded(db: Session, provider_payment_id: str, order_id: int, amount: int, now: datetime) -> None:
    event_id = payments_repo.insert_event(
        db,
        provider="stripe",
        event_id=f"evt_{provider_payment_id}",
        type="payment_intent.succeeded",
        payload={
            "id": f"evt_{provider_payment_id}",
            "type": "payment_intent.succeeded",
            "data": {
                "object": {
                    "id": provider_payment_id,
                    "amount": amount,
                    "amount_received": amount,
                    "currency": "usd",
                    "metadata": {"order_id": str(order_id)},
                }
            },
        },
    )
    assert event_id is not None
    webhooks.process(db, event_id, payment_provider="fake", now=now)


def test_3ds_completed_later_by_webhook_advances_the_period_once(db: Session, fake: FakeProvider) -> None:
    _, sid = setup_due(db, pm="pm_card_authentication_required")
    renew(db, fake, sid, FEB_28)
    (order,) = renewal_orders(db, sid)
    payment = db.execute(text("SELECT * FROM payments WHERE order_id = :o"), {"o": order.id}).one()
    later = FEB_28 + timedelta(hours=5)
    _deliver_succeeded(db, payment.provider_payment_id, order.id, int(order.total_cents), later)

    sub = sub_row(db, sid)
    assert (sub.status, sub.retry_count, sub.next_retry_at) == ("active", 0, None)
    assert (sub.current_period_start, sub.current_period_end) == (FEB_28, MAR_31)
    assert renewal_orders(db, sid)[0].status == "paid"
    renewed = [e for e in sub_events(db, sid) if e.reason == "renewed"]
    assert len(renewed) == 1 and renewed[0].order_id == order.id

    # The order.paid subscriber is idempotent per order: running it again changes nothing.
    from app.services import subscriptions as service

    assert service.apply_renewal_paid(db, order.id) is False
    assert sub_row(db, sid).current_period_end == MAR_31
    # And the scheduled retry for the old state does nothing.
    assert renew(db, fake, sid, FEB_28 + timedelta(days=1), retry_count=0) == "not_due"


def test_no_payment_method_goes_past_due_without_charging(db: Session, fake: FakeProvider) -> None:
    _, sid = setup_due(db, pm=None)
    assert renew(db, fake, sid, FEB_28) == "no_payment_method"
    sub = sub_row(db, sid)
    assert (sub.status, sub.next_retry_at) == ("past_due", FEB_28 + timedelta(days=1))
    assert renewal_orders(db, sid)[0].status == "failed"
    assert fake.count("charge") == 0
    (mail,) = emails(db, "dunning")
    assert mail.payload["context"]["reason"] == "no_payment_method"


def test_detached_subscription_card_falls_back_to_the_default(db: Session, fake: FakeProvider) -> None:
    user, sid = setup_due(db, pm="pm_card_declined")
    db.execute(
        text("UPDATE payment_methods SET detached_at = now(), is_default = false WHERE user_id = :u"), {"u": user}
    )
    add_card(db, user, "pm_card_mastercard")
    assert renew(db, fake, sid, FEB_28) == "renewed"
    assert next(c for c in fake.calls if c[0] == "charge_off_session")[1]["pm"] == "pm_card_mastercard"


def test_provider_error_raises_so_the_job_retries_with_the_same_key(db: Session, fake: FakeProvider) -> None:
    _, sid = setup_due(db)
    fake.fail_next = ProviderError("api_connection_error", "network down")
    with pytest.raises(ProviderError):
        renew(db, fake, sid, FEB_28)
    (order,) = renewal_orders(db, sid)
    assert order.status == "pending"  # committed before the charge
    assert renew(db, fake, sid, FEB_28 + timedelta(seconds=30)) == "renewed"
    assert charge_keys(fake) == attempt_keys(db, order.id)
    assert len(charge_keys(fake)) == 1


class CrashesBeforeRecording(Exception):
    pass


def test_crash_between_charge_and_record_does_not_double_charge(
    db: Session, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, sid = setup_due(db)
    real = renewals.record_charge
    calls = {"n": 0}

    def crash_once(*args: Any, **kwargs: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise CrashesBeforeRecording
        return real(*args, **kwargs)

    monkeypatch.setattr(renewals, "record_charge", crash_once)
    with pytest.raises(CrashesBeforeRecording):
        renew(db, fake, sid, FEB_28)
    db.rollback()
    assert renew(db, fake, sid, FEB_28 + timedelta(minutes=1)) == "renewed"
    assert fake.count("charge") == 1
    (order,) = renewal_orders(db, sid)
    assert db.execute(text("SELECT count(*) FROM payments WHERE order_id = :o"), {"o": order.id}).scalar_one() == 1


class WebhookFirst(FakeProvider):
    """The provider's payment_intent.succeeded webhook is processed before the job records the
    charge (the provider is fast, the worker is slow)."""

    db: Session
    now: datetime

    def charge_off_session(self, **kwargs: Any) -> ChargeResult:
        result = super().charge_off_session(**kwargs)
        _deliver_succeeded(self.db, result.id, int(kwargs["metadata"]["order_id"]), kwargs["amount_cents"], self.now)
        self.db.commit()
        return result


def test_webhook_processed_before_the_job_records_the_charge(db: Session) -> None:
    provider = WebhookFirst(webhook_secret=fake_provider().webhook_secret)
    provider.db, provider.now = db, FEB_28
    _, sid = setup_due(db)
    assert renew(db, provider, sid, FEB_28) == "renewed"
    (order,) = renewal_orders(db, sid)
    assert sub_row(db, sid).current_period_end == MAR_31
    assert len([e for e in sub_events(db, sid) if e.reason == "renewed"]) == 1
    assert db.execute(text("SELECT count(*) FROM payments WHERE order_id = :o"), {"o": order.id}).scalar_one() == 1
    assert len(receipts_for(db, order.id)) == 1


def test_frozen_clock_drives_the_dates(db: Session, fake: FakeProvider) -> None:
    clock = FrozenClock(FEB_28)
    _, sid = setup_due(db)
    renew(db, fake, sid, clock.now())
    clock.advance(days=31)
    assert renew(db, fake, sid, clock.now()) == "renewed"
    assert sub_row(db, sid).current_period_end == datetime(2031, 4, 30, 12, tzinfo=UTC)


class CanceledMeanwhile(FakeProvider):
    """While the charge is in flight, the period's order is canceled (and the admin ends the
    subscription)."""

    db: Session

    def charge_off_session(self, **kwargs: Any) -> ChargeResult:
        result = super().charge_off_session(**kwargs)
        order_id = int(kwargs["metadata"]["order_id"])
        self.db.execute(text("UPDATE orders SET status = 'canceled' WHERE id = :id"), {"id": order_id})
        self.db.commit()
        return result


def test_charge_that_succeeds_for_a_canceled_order_is_flagged_for_review(db: Session) -> None:
    provider = CanceledMeanwhile(webhook_secret=fake_provider().webhook_secret)
    provider.db = db
    _, sid = setup_due(db)
    assert renew(db, provider, sid, FEB_28) == "stale"
    (order,) = renewal_orders(db, sid)
    assert order.status == "canceled" and sub_row(db, sid).current_period_end == FEB_28
    flagged = db.execute(text("SELECT after FROM audit_log WHERE action = 'payment.needs_review'")).scalar_one()
    assert flagged["reason"] == "paid_after_cancel" and flagged["order_id"] == order.id


# --- cancel at period end vs. a payment that lands first ------------------------------------


def test_cancel_at_period_end_applies_a_renewal_order_that_was_paid_meanwhile(db: Session, fake: FakeProvider) -> None:
    """The period's order was paid (a 3DS or processing charge settled by webhook) but not yet
    applied when the job finds cancel_at_period_end: the money is in, so the period is
    renewed, never the paid order overwritten with canceled."""
    _, sid = setup_due(db, pm="pm_card_authentication_required")
    renew(db, fake, sid, FEB_28)
    (order,) = renewal_orders(db, sid)
    db.execute(text("UPDATE orders SET status = 'paid', paid_at = :t WHERE id = :id"), {"id": order.id, "t": FEB_28})
    db.execute(text("UPDATE subscriptions SET cancel_at_period_end = true WHERE id = :id"), {"id": sid})
    assert renew(db, fake, sid, FEB_28 + timedelta(days=1), retry_count=0) == "renewed"
    assert renewal_orders(db, sid)[0].status == "paid"
    sub = sub_row(db, sid)
    assert (sub.status, sub.current_period_end, sub.cancel_at_period_end) == ("active", MAR_31, True)
    # At the end of the paid period, the cancel takes effect.
    assert renew(db, fake, sid, MAR_31) == "canceled"
    assert sub_row(db, sid).ended_at == MAR_31


def test_cancel_at_period_end_cancels_a_still_pending_order(db: Session, fake: FakeProvider) -> None:
    _, sid = setup_due(db, pm="pm_card_authentication_required")
    renew(db, fake, sid, FEB_28)
    db.execute(text("UPDATE subscriptions SET cancel_at_period_end = true WHERE id = :id"), {"id": sid})
    assert renew(db, fake, sid, FEB_28 + timedelta(days=1), retry_count=0) == "canceled"
    assert renewal_orders(db, sid)[0].status == "canceled"
