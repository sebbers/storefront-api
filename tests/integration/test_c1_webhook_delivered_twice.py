"""C1: a webhook delivered twice is processed once."""

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import SystemClock
from app.jobs.registry import get_handler
from tests.factories import login, make_product, make_user
from tests.factories.commerce import (
    add_keys,
    add_to_cart,
    checkout,
    emails,
    intent_object,
    jobs_of,
    make_fake,
    order_row,
    provider_override,
    run_jobs,
)


def test_c1_webhook_delivered_twice_is_processed_once(client: TestClient, db: Session) -> None:
    fake = make_fake()
    with provider_override(client, fake) as shop:
        login(shop, db, make_user(db))
        product, price = make_product(db, license=True, amount_cents=4900)
        add_keys(db, product, 5)
        add_to_cart(shop, price, 2)
        number = checkout(shop)["order_number"]

        body, signature = fake.signed_event("payment_intent.succeeded", intent_object(db, number), event_id="evt_c1")
        headers = {"Stripe-Signature": signature}
        assert shop.post("/api/v1/webhooks/stripe", content=body, headers=headers).json()["duplicate"] is False
        run_jobs(db)
        # Redelivered after we processed it, and again while a job might still be around.
        assert shop.post("/api/v1/webhooks/stripe", content=body, headers=headers).json()["duplicate"] is True
        assert shop.post("/api/v1/webhooks/stripe", content=body, headers=headers).json()["duplicate"] is True
        run_jobs(db)

    order = order_row(db, number)
    assert order.status == "paid"
    assert db.execute(text("SELECT count(*) FROM webhook_events")).scalar_one() == 1
    assert len(jobs_of(db, "process_webhook")) == 1
    assert db.execute(text("SELECT count(*) FROM license_keys WHERE order_item_id IS NOT NULL")).scalar_one() == 2
    assert len(emails(db, "receipt")) == 1
    paid_audits = db.execute(text("SELECT count(*) FROM audit_log WHERE action = 'order.paid'")).scalar_one()
    assert paid_audits == 1


def test_c1_job_run_twice_for_one_event_is_a_no_op(client: TestClient, db: Session) -> None:
    """The handler itself checks processed_at, so a job that runs again changes nothing."""
    fake = make_fake()
    with provider_override(client, fake) as shop:
        login(shop, db, make_user(db))
        product, price = make_product(db, license=True)
        add_keys(db, product, 5)
        add_to_cart(shop, price)
        number = checkout(shop)["order_number"]
        body, signature = fake.signed_event("payment_intent.succeeded", intent_object(db, number))
        shop.post("/api/v1/webhooks/stripe", content=body, headers={"Stripe-Signature": signature})

    (job,) = jobs_of(db, "process_webhook")
    handler = get_handler("process_webhook")
    assert handler is not None
    handler(db, job.payload, SystemClock())
    handler(db, job.payload, SystemClock())
    assert db.execute(text("SELECT count(*) FROM license_keys WHERE order_item_id IS NOT NULL")).scalar_one() == 1
    assert len(emails(db, "receipt")) == 1
    assert db.execute(text("SELECT attempts FROM webhook_events")).scalar_one() == 1


def test_c1_two_distinct_events_for_the_same_success(client: TestClient, db: Session) -> None:
    """Stripe can also send two different event ids that both say succeeded: the state machine
    makes the second a no-op."""
    fake = make_fake()
    with provider_override(client, fake) as shop:
        login(shop, db, make_user(db))
        product, price = make_product(db, license=True)
        add_keys(db, product, 5)
        add_to_cart(shop, price)
        number = checkout(shop)["order_number"]
        obj = intent_object(db, number)
        for event_id in ("evt_a", "evt_b"):
            body, signature = fake.signed_event("payment_intent.succeeded", obj, event_id=event_id)
            shop.post("/api/v1/webhooks/stripe", content=body, headers={"Stripe-Signature": signature})
        run_jobs(db)
    assert db.execute(text("SELECT count(*) FROM license_keys WHERE order_item_id IS NOT NULL")).scalar_one() == 1
    assert len(emails(db, "receipt")) == 1
    assert db.execute(text("SELECT count(*) FROM webhook_events WHERE processed_at IS NOT NULL")).scalar_one() == 2
