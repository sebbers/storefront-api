"""A renewal job canceling a subscription at its period end races the webhook that pays the
period's pending order (3DS completed). Both take the order lock before the subscription's,
so they serialise without deadlocking, and the outcome is always consistent: either the
webhook paid first and the period is renewed (the order stays paid), or the job canceled
first and the late payment is flagged for review. Never a paid order overwritten as canceled."""

import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text

from app.db import new_session
from app.services import renewals
from tests.factories.subscriptions import (
    T0,
    add_card,
    deliver_intent_event,
    fake_provider,
    make_recurring,
    make_subscription,
    make_user,
)

FEB_28 = datetime(2031, 2, 28, 12, tzinfo=UTC)
MAR_31 = datetime(2031, 3, 31, 12, tzinfo=UTC)


def setup() -> tuple[int, int, str]:
    fake = fake_provider()
    with new_session() as s:
        user = make_user(s)
        card = add_card(s, user, "pm_card_authentication_required")
        _, price = make_recurring(s, amount_cents=1500)
        sid = make_subscription(s, user, price, period_start=T0, anchor_day=31, payment_method_id=card)
        s.commit()
        assert renewals.renew_subscription(s, fake, sid, now=FEB_28) == "requires_action"
        s.execute(text("UPDATE subscriptions SET cancel_at_period_end = true WHERE id = :id"), {"id": sid})
        order_id, intent = s.execute(
            text(
                "SELECT o.id, p.provider_payment_id FROM orders o JOIN payments p ON p.order_id = o.id"
                " WHERE o.kind = 'renewal' AND o.subscription_id = :sid"
            ),
            {"sid": sid},
        ).one()
        s.commit()
    return sid, order_id, intent


@pytest.mark.parametrize("attempt", range(3))
def test_c6_cancel_at_period_end_and_a_paying_webhook_at_once(committed_db: None, attempt: int) -> None:
    sid, order_id, intent = setup()
    barrier = threading.Barrier(2)
    errors: list[BaseException] = []
    results: dict[str, Any] = {}
    now = FEB_28 + timedelta(days=1)

    def job() -> None:
        with new_session() as s:
            barrier.wait(timeout=10)
            results["job"] = renewals.renew_subscription(s, fake_provider(), sid, now=now, retry_count=0)

    def webhook() -> None:
        with new_session() as s:
            barrier.wait(timeout=10)
            deliver_intent_event(s, "payment_intent.succeeded", intent, order_id, 1500, now)
            s.commit()

    def run(fn: Any) -> None:
        try:
            fn()
        except BaseException as exc:  # a deadlock would land here
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(f,)) for f in (job, webhook)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors

    with new_session() as s:
        order_status = s.execute(text("SELECT status FROM orders WHERE id = :id"), {"id": order_id}).scalar_one()
        sub = s.execute(text("SELECT status, current_period_end FROM subscriptions WHERE id = :id"), {"id": sid}).one()
        flagged = s.execute(text("SELECT count(*) FROM audit_log WHERE action = 'payment.needs_review'")).scalar_one()
        payment = s.execute(text("SELECT status FROM payments WHERE provider_payment_id = :p"), {"p": intent}).scalar()
    assert payment == "succeeded"
    if order_status == "paid":  # the webhook won: renewed, the cancel waits for the new period end
        assert (sub.status, sub.current_period_end) == ("active", MAR_31)
        assert flagged == 0
    else:  # the job won: canceled before the money arrived, which is flagged for a refund
        assert order_status == "canceled" and sub.status == "canceled"
        assert flagged == 1
