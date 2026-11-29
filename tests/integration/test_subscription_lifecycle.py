"""A subscription's whole life with a FrozenClock jumping months: trial -> active -> three
renewals -> the card starts declining -> dunning -> recovery after a card update -> cancel at
period end -> canceled. Customer actions go through the HTTP API; time passes through the
scheduler and the renewal job handlers, exactly as the worker runs them."""

from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock
from app.payments.fake import FakeProvider
from app.payments.provider import ChargeResult
from tests.factories.subscriptions import (
    T0,
    api_overrides,
    emails,
    fake_provider,
    login_at,
    make_recurring,
    make_user,
    paid_order,
    renewal_orders,
    sub_events,
    sub_row,
    tick,
    use_provider,
)


def at(month: int, day: int) -> datetime:
    return datetime(2031, month, day, 12, tzinfo=UTC)


class ExpiringCard(FakeProvider):
    """pm_card_visa starts declining once `expired` is set (the card expired)."""

    expired = False

    def charge_off_session(self, **kwargs: Any) -> ChargeResult:
        if self.expired and kwargs["payment_method_id"] == "pm_card_visa":
            kwargs["payment_method_id"] = "pm_card_declined"
        return super().charge_off_session(**kwargs)


def test_full_lifecycle(client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FrozenClock(T0)  # Jan 31, 2031
    fake = ExpiringCard(webhook_secret=fake_provider().webhook_secret)
    use_provider(monkeypatch, fake)
    user = make_user(db, name="Ada")
    _, price = make_recurring(db, amount_cents=1000, trial_days=14, name="Studio")

    def as_customer() -> TestClient:
        login_at(client, db, user, clock.now())
        return client

    def advance_to(when: datetime) -> int:
        clock.advance(seconds=(when - clock.now()).total_seconds())
        return tick(db, clock)

    with api_overrides(client, clock=clock, fake=fake):
        # The customer saves a card, then buys the plan.
        res = as_customer().post("/api/v1/account/payment-methods", json={"provider_payment_method_id": "pm_card_visa"})
        assert res.status_code == 201, res.text
        visa = res.json()["id"]
        paid_order(db, user, [(price, 1)], paid_at=clock.now())
        sid = db.execute(text("SELECT id FROM subscriptions WHERE user_id = :u"), {"u": user}).scalar_one()
        sub = sub_row(db, sid)
        assert (sub.status, sub.current_period_end, sub.payment_method_id) == ("trialing", at(2, 14), visa)

        # Three days before the trial ends: one notice, however often the scheduler runs.
        advance_to(at(2, 11))
        advance_to(at(2, 11).replace(hour=13))
        assert len(emails(db, "trial_ending")) == 1

        # Trial ends: first charge, active, anchored on the 14th.
        assert advance_to(at(2, 14)) == 1
        sub = sub_row(db, sid)
        assert (sub.status, sub.current_period_start, sub.current_period_end) == ("active", at(2, 14), at(3, 14))

        # Three renewals.
        for month in (3, 4, 5):
            assert advance_to(at(month, 14)) == 1
            assert sub_row(db, sid).current_period_end == at(month + 1, 14)
        assert sub_row(db, sid).status == "active"

        # The card expires: the June renewal fails and dunning starts.
        fake.expired = True
        advance_to(at(6, 14))
        sub = sub_row(db, sid)
        assert (sub.status, sub.retry_count, sub.next_retry_at) == ("past_due", 0, at(6, 15))
        assert sub.current_period_end == at(6, 14)
        advance_to(at(6, 15))  # first retry fails too
        sub = sub_row(db, sid)
        assert (sub.status, sub.retry_count, sub.next_retry_at) == ("past_due", 1, at(6, 17))
        assert len(emails(db, "dunning")) == 2
        listed = as_customer().get("/api/v1/account/subscriptions").json()[0]
        assert listed["status"] == "past_due"
        assert datetime.fromisoformat(listed["next_charge_at"]) == at(6, 17)

        # The customer adds a new card and switches the subscription to it: retried at once.
        clock.advance(hours=3)
        res = as_customer().post(
            "/api/v1/account/payment-methods", json={"provider_payment_method_id": "pm_card_mastercard"}
        )
        mastercard = res.json()["id"]
        res = as_customer().put(
            f"/api/v1/account/subscriptions/{sid}/payment-method", json={"payment_method_id": mastercard}
        )
        assert res.status_code == 200, res.text
        assert tick(db, clock) == 1
        sub = sub_row(db, sid)
        assert (sub.status, sub.retry_count, sub.next_retry_at) == ("active", 0, None)
        assert (sub.current_period_start, sub.current_period_end) == (at(6, 14), at(7, 14))  # not shifted
        advance_to(at(6, 17))  # the old scheduled retry no longer applies
        assert sub_row(db, sid).current_period_end == at(7, 14)

        # Cancel at period end; nothing is charged at the period end and it ends.
        res = as_customer().post(f"/api/v1/account/subscriptions/{sid}/cancel")
        assert res.status_code == 200 and res.json()["next_charge_at"] is None
        advance_to(at(7, 14))
        sub = sub_row(db, sid)
        assert (sub.status, sub.ended_at) == ("canceled", at(7, 14))
        res = as_customer().post(f"/api/v1/account/subscriptions/{sid}/resume")
        assert res.status_code == 409

    orders = renewal_orders(db, sid)
    assert [(o.period_start, o.status) for o in orders] == [(at(m, 14), "paid") for m in (2, 3, 4, 5, 6)]
    assert all(o.total_cents == 1000 for o in orders)
    june = orders[-1]
    june_payments = db.execute(text("SELECT status FROM payments WHERE order_id = :o ORDER BY id"), {"o": june.id})
    assert list(june_payments.scalars()) == ["failed", "failed", "succeeded"]
    assert fake.count("charge") == 7  # 4 paid periods + 2 declines + the recovery
    receipts = {e.payload["context"]["order_number"] for e in emails(db, "receipt")}
    assert {o.number for o in orders} <= receipts
    assert len(emails(db, "dunning")) == 2
    (canceled,) = emails(db, "subscription_canceled")
    assert canceled.payload["context"]["reason"] == "canceled_at_period_end"

    history = [(e.from_status, e.to_status, e.reason) for e in sub_events(db, sid)]
    assert history == [
        (None, "trialing", "started"),
        ("trialing", "active", "renewed"),
        ("active", "active", "renewed"),
        ("active", "active", "renewed"),
        ("active", "active", "renewed"),
        ("active", "past_due", "payment_failed:card_declined"),
        ("past_due", "past_due", "payment_failed:card_declined"),
        ("past_due", "active", "renewed"),
        ("active", "active", "cancel_requested:customer"),
        ("active", "canceled", "canceled_at_period_end"),
    ]
