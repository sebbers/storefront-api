"""GET /account/subscriptions exposes a renewal charge that needs 3D Secure, with the client
secret the frontend passes to stripe.confirmCardPayment; the webhook then completes it."""

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock
from app.repositories import payments as payments_repo
from app.services import renewals, webhooks
from tests.factories.subscriptions import (
    T0,
    add_card,
    api_overrides,
    login_at,
    make_recurring,
    make_subscription,
    make_user,
    strict_provider,
    sub_row,
)

FEB_28 = datetime(2031, 2, 28, 12, tzinfo=UTC)
MAR_31 = datetime(2031, 3, 31, 12, tzinfo=UTC)
URL = "/api/v1/account/subscriptions"


def test_requires_action_is_exposed_then_cleared_by_the_webhook(client: TestClient, db: Session) -> None:
    fake = strict_provider()
    user = make_user(db)
    card = add_card(db, user, "pm_card_authentication_required")
    _, price = make_recurring(db, amount_cents=1500, name="Studio")
    sid = make_subscription(db, user, price, period_start=T0, anchor_day=31, payment_method_id=card)
    assert renewals.renew_subscription(db, fake, sid, now=FEB_28) == "requires_action"
    clock = FrozenClock(FEB_28 + timedelta(hours=1))

    with api_overrides(client, clock=clock, fake=fake):
        login_at(client, db, user, clock.now())
        (listed,) = client.get(URL).json()
        action = listed["payment_action"]
        intent_id = db.execute(text("SELECT provider_payment_id FROM payments ORDER BY id DESC LIMIT 1")).scalar_one()
        assert action == {
            "type": "requires_action",
            "client_secret": f"{intent_id}_secret",
            "order_number": action["order_number"],
            "amount_cents": 1500,
            "currency": "USD",
        }
        assert listed["status"] == "past_due"

        # On Stripe the 402 is followed by payment_intent.payment_failed (authentication_required):
        # the action must survive it, or the frontend never gets the secret to confirm.
        failed = {
            "id": intent_id,
            "amount": 1500,
            "currency": "usd",
            "status": "requires_payment_method",
            "client_secret": f"{intent_id}_secret",
            "last_payment_error": {"code": "authentication_required", "message": "Authentication required"},
        }
        stored = payments_repo.insert_event(
            db,
            provider="stripe",
            event_id="evt_3ds_failed",
            type="payment_intent.payment_failed",
            payload={"id": "evt_3ds_failed", "type": "payment_intent.payment_failed", "data": {"object": failed}},
        )
        assert stored is not None
        webhooks.process(db, stored, payment_provider="fake", now=clock.now())
        db.commit()
        (listed,) = client.get(URL).json()
        assert listed["payment_action"] == action

        # stripe.confirmCardPayment succeeds in the browser; the provider sends the webhook.
        event_id = "evt_3ds_done"
        obj = {"id": intent_id, "amount": 1500, "amount_received": 1500, "currency": "usd"}
        stored = payments_repo.insert_event(
            db,
            provider="stripe",
            event_id=event_id,
            type="payment_intent.succeeded",
            payload={"id": event_id, "type": "payment_intent.succeeded", "created": 1, "data": {"object": obj}},
        )
        assert stored is not None
        webhooks.process(db, stored, payment_provider="fake", now=clock.now())
        db.commit()

        (listed,) = client.get(URL).json()
        assert listed["payment_action"] is None
        assert (listed["status"], sub_row(db, sid).current_period_end) == ("active", MAR_31)


def test_no_payment_action_for_an_ordinary_subscription(client: TestClient, db: Session) -> None:
    user = make_user(db)
    _, price = make_recurring(db, amount_cents=1500)
    make_subscription(db, user, price, period_start=T0, anchor_day=31, payment_method_id=add_card(db, user))
    clock = FrozenClock(T0 + timedelta(days=1))
    with api_overrides(client, clock=clock):
        login_at(client, db, user, clock.now())
        (listed,) = client.get(URL).json()
    assert listed["payment_action"] is None


def test_another_users_pending_action_is_not_shown(client: TestClient, db: Session) -> None:
    fake = strict_provider()
    owner = make_user(db)
    _, price = make_recurring(db, amount_cents=1500)
    card = add_card(db, owner, "pm_card_authentication_required")
    sid = make_subscription(db, owner, price, period_start=T0, anchor_day=31, payment_method_id=card)
    renewals.renew_subscription(db, fake, sid, now=FEB_28)
    other = make_user(db)
    clock = FrozenClock(FEB_28 + timedelta(hours=1))
    with api_overrides(client, clock=clock):
        login_at(client, db, other, clock.now())
        assert client.get(URL).json() == []
