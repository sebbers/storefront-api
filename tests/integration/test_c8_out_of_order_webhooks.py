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


@pytest.mark.parametrize(
    "sequence",
    [
        # ACH/SEPA: processing (t1) then payment_failed (t2), delivered failed first.
        [("payment_intent.payment_failed", 2_000), ("payment_intent.processing", 1_000)],
        [("payment_intent.payment_failed", 2_000), ("payment_intent.requires_action", 1_000)],
        [
            ("payment_intent.payment_failed", 2_000),
            ("payment_intent.requires_action", 500),
            ("payment_intent.processing", 1_000),
        ],
        # Same second: no proof the processing came after the failure.
        [("payment_intent.payment_failed", 2_000), ("payment_intent.processing", 2_000)],
    ],
)
def test_c8_stale_processing_after_failure_ends_failed(
    client: TestClient, db: Session, sequence: list[tuple[str, int]]
) -> None:
    fake = make_fake()
    with provider_override(client, fake) as shop:
        login(shop, db, make_user(db))
        add_to_cart(shop, make_product(db)[1])
        number = checkout(shop)["order_number"]
        obj = intent_object(db, number)
        for event_type, created in sequence:
            assert send_webhook(shop, fake, event_type, obj, created=created).status_code == 200
            run_jobs(db)

    order = order_row(db, number)
    assert order.status == "failed" and order.paid_at is None
    assert payment_row(db, order.id).status == "failed"


def test_c8_newer_attempt_after_failure_reopens_then_pays(client: TestClient, db: Session) -> None:
    """The flip side: a processing that really is newer than the failure is a retry."""
    fake = make_fake()
    with provider_override(client, fake) as shop:
        login(shop, db, make_user(db))
        add_to_cart(shop, make_product(db)[1])
        number = checkout(shop)["order_number"]
        obj = intent_object(db, number)
        send_webhook(shop, fake, "payment_intent.payment_failed", obj, created=1_000)
        run_jobs(db)
        send_webhook(shop, fake, "payment_intent.processing", obj, created=1_100)
        run_jobs(db)
        assert order_row(db, number).status == "pending"
        send_webhook(shop, fake, "payment_intent.payment_failed", obj, created=1_050)  # stale
        run_jobs(db)
        assert order_row(db, number).status == "pending"
        send_webhook(shop, fake, "payment_intent.succeeded", obj, created=1_200)
        run_jobs(db)
    order = order_row(db, number)
    assert order.status == "paid" and payment_row(db, order.id).status == "succeeded"
