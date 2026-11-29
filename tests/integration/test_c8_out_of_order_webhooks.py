"""C8: webhooks arriving out of order end in the right state."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from tests.factories import login, make_product, make_user
from tests.factories.commerce import (
    add_to_cart,
    checkout,
    intent_object,
    make_fake,
    order_row,
    payment_row,
    provider_override,
    run_jobs,
    send_webhook,
)


@pytest.mark.parametrize(
    "sequence",
    [
        ["payment_intent.succeeded", "payment_intent.processing"],
        ["payment_intent.succeeded", "payment_intent.requires_action", "payment_intent.processing"],
        ["payment_intent.processing", "payment_intent.succeeded", "payment_intent.payment_failed"],
        ["payment_intent.succeeded", "payment_intent.payment_failed", "payment_intent.processing"],
    ],
)
def test_c8_succeeded_before_processing_ends_paid(client: TestClient, db: Session, sequence: list[str]) -> None:
    fake = make_fake()
    with provider_override(client, fake) as shop:
        login(shop, db, make_user(db))
        add_to_cart(shop, make_product(db)[1])
        number = checkout(shop)["order_number"]
        obj = intent_object(db, number)
        for event_type in sequence:
            assert send_webhook(shop, fake, event_type, obj).status_code == 200
            run_jobs(db)  # processed in arrival order

    order = order_row(db, number)
    assert order.status == "paid" and order.paid_at is not None
    assert payment_row(db, order.id).status == "succeeded"


def test_c8_late_events_processed_in_one_batch(client: TestClient, db: Session) -> None:
    """All three arrive before the worker runs; they are processed in queue order."""
    fake = make_fake()
    with provider_override(client, fake) as shop:
        login(shop, db, make_user(db))
        add_to_cart(shop, make_product(db)[1])
        number = checkout(shop)["order_number"]
        obj = intent_object(db, number)
        for event_type in ("payment_intent.succeeded", "payment_intent.processing", "payment_intent.requires_action"):
            send_webhook(shop, fake, event_type, obj)
        run_jobs(db)
    order = order_row(db, number)
    assert order.status == "paid" and payment_row(db, order.id).status == "succeeded"
