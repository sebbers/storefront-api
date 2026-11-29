"""POST /webhooks/stripe: verify the raw body, store once, enqueue, 200. Never process inline."""

import json
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.payments.fake import FakeProvider
from tests.factories import login, make_product, make_user
from tests.factories.commerce import (
    add_to_cart,
    checkout,
    intent_object,
    jobs_of,
    make_fake,
    order_row,
    provider_override,
    send_webhook,
)


@pytest.fixture
def fake() -> FakeProvider:
    return make_fake()


@pytest.fixture
def shop(client: TestClient, fake: FakeProvider) -> Iterator[TestClient]:
    with provider_override(client, fake) as c:
        yield c


def test_valid_event_is_stored_and_enqueued_not_processed(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    login(shop, db, make_user(db))
    add_to_cart(shop, make_product(db)[1])
    number = checkout(shop)["order_number"]

    res = send_webhook(shop, fake, "payment_intent.succeeded", intent_object(db, number), event_id="evt_1")
    assert res.status_code == 200 and res.json() == {"received": True, "duplicate": False}

    event = db.execute(text("SELECT * FROM webhook_events")).one()
    assert (event.provider, event.event_id, event.type, event.processed_at) == (
        "stripe",
        "evt_1",
        "payment_intent.succeeded",
        None,
    )
    assert event.payload["data"]["object"]["metadata"]["order_id"] == str(order_row(db, number).id)
    (job,) = jobs_of(db, "process_webhook")
    assert job.dedupe_key == "webhook:stripe:evt_1" and job.payload == {"webhook_event_id": event.id}
    assert job.status == "queued"
    assert order_row(db, number).status == "pending"  # processing happens in the worker


def test_redelivery_stores_nothing_new(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    obj = {"id": "pi_x", "object": "payment_intent"}
    first = send_webhook(shop, fake, "payment_intent.processing", obj, event_id="evt_dup")
    second = send_webhook(shop, fake, "payment_intent.processing", obj, event_id="evt_dup")
    assert first.json()["duplicate"] is False and second.json() == {"received": True, "duplicate": True}
    assert db.execute(text("SELECT count(*) FROM webhook_events")).scalar_one() == 1
    assert len(jobs_of(db, "process_webhook")) == 1


def test_bad_signature_rejected(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    body, signature = fake.signed_event("payment_intent.succeeded", {"id": "pi_1"}, event_id="evt_bad")
    tampered = body.replace(b"pi_1", b"pi_2")
    res = shop.post("/api/v1/webhooks/stripe", content=tampered, headers={"Stripe-Signature": signature})
    assert res.status_code == 400 and res.json()["error"]["code"] == "invalid_signature"
    assert db.execute(text("SELECT count(*) FROM webhook_events")).scalar_one() == 0


def test_missing_signature_rejected(shop: TestClient) -> None:
    body = json.dumps({"id": "evt", "type": "x", "data": {"object": {}}}).encode()
    res = shop.post("/api/v1/webhooks/stripe", content=body)
    assert res.status_code == 400 and res.json()["error"]["code"] == "invalid_signature"


def test_signature_from_another_secret_rejected(shop: TestClient) -> None:
    other = FakeProvider(webhook_secret="whsec_someone_else")
    body, signature = other.signed_event("payment_intent.succeeded", {"id": "pi_1"})
    res = shop.post("/api/v1/webhooks/stripe", content=body, headers={"Stripe-Signature": signature})
    assert res.status_code == 400


def test_exempt_from_csrf_header(shop: TestClient, fake: FakeProvider) -> None:
    body, signature = fake.signed_event("ping", {})
    res = shop.post(
        "/api/v1/webhooks/stripe", content=body, headers={"Stripe-Signature": signature, "X-Requested-With": ""}
    )
    assert res.status_code == 200
