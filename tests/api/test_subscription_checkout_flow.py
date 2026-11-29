"""End to end through commerce: a customer checks out a recurring plan, the provider's
payment_intent.succeeded webhook is processed by the worker job, and the subscription starts
(the order.paid subscriber). A redelivered webhook starts nothing more."""

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from tests.factories import login, make_user
from tests.factories.commerce import (
    add_to_cart,
    checkout,
    intent_object,
    make_fake,
    order_row,
    provider_override,
    run_jobs,
    send_webhook,
)
from tests.factories.subscriptions import add_card, make_recurring


def test_checkout_of_a_recurring_plan_starts_a_subscription(client: TestClient, db: Session) -> None:
    fake = make_fake()
    with provider_override(client, fake) as shop:
        user = make_user(db)
        card = add_card(db, user)
        login(shop, db, user)
        product, price = make_recurring(db, amount_cents=1900)
        add_to_cart(shop, price, 2)
        number = checkout(shop)["order_number"]
        obj = intent_object(db, number, amount_received=3800)
        assert send_webhook(shop, fake, "payment_intent.succeeded", obj, event_id="evt_sub_start").status_code == 200
        run_jobs(db, kinds={"process_webhook"})
        assert send_webhook(shop, fake, "payment_intent.succeeded", obj, event_id="evt_sub_start2").status_code == 200
        run_jobs(db, kinds={"process_webhook"})

    order = order_row(db, number)
    assert order.status == "paid"
    (sub,) = db.execute(text("SELECT * FROM subscriptions WHERE user_id = :u"), {"u": user}).all()
    assert (sub.status, sub.product_id, sub.price_id, sub.quantity, sub.payment_method_id) == (
        "active",
        product,
        price,
        2,
        card,
    )
    assert sub.current_period_start == order.paid_at
    events = db.execute(
        text("SELECT reason, order_id FROM subscription_events WHERE subscription_id = :s"), {"s": sub.id}
    ).all()
    assert [tuple(e) for e in events] == [("started", order.id)]

    login(client, db, user)
    listed = client.get("/api/v1/account/subscriptions").json()
    assert [s["id"] for s in listed] == [sub.id] and listed[0]["next_charge_amount_cents"] == 3800
