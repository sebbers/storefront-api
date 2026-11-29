"""Checkout retries that resume an interrupted request: a canceled order, a lost lease."""

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.payments.fake import FakeProvider
from app.payments.provider import PaymentIntent, ProviderError
from tests.factories import login, make_product, make_user
from tests.factories.commerce import ADDRESS, add_to_cart, make_fake, provider_override

KEY = "checkout-resume-0001"


class LeaseThief(FakeProvider):
    """While the PaymentIntent is being created, another request takes over the key (as if
    this one had been silent past its lease)."""

    db: Session | None = None

    def create_payment_intent(self, **kwargs: Any) -> PaymentIntent:
        assert self.db is not None
        self.db.execute(
            text(
                "UPDATE idempotency_keys SET response_body = jsonb_set(response_body, '{lease}', '\"thief\"')"
                " WHERE key = :k"
            ),
            {"k": KEY},
        )
        self.db.commit()  # the other request's takeover is its own committed transaction
        return super().create_payment_intent(**kwargs)


@pytest.fixture
def fake() -> FakeProvider:
    return make_fake()


@pytest.fixture
def shop(client: TestClient, fake: FakeProvider) -> Iterator[TestClient]:
    with provider_override(client, fake) as c:
        yield c


def post(shop: TestClient) -> Any:
    return shop.post("/api/v1/checkout", json={"billing_address": ADDRESS}, headers={"Idempotency-Key": KEY})


def test_retry_resuming_a_canceled_order_is_409_order_canceled(
    shop: TestClient, db: Session, fake: FakeProvider
) -> None:
    login(shop, db, make_user(db))
    add_to_cart(shop, make_product(db, amount_cents=1500)[1])
    fake.fail_next = ProviderError("api_connection_error", "Stripe is down")
    assert post(shop).status_code == 502  # the order is committed, the key resumable

    db.execute(text("UPDATE orders SET status = 'canceled'"))

    for _ in range(2):  # every retry gets the same answer, never a client_secret
        res = post(shop)
        assert res.status_code == 409 and res.json()["error"]["code"] == "order_canceled"
    assert fake.count("payment_intent") == 0
    assert db.execute(text("SELECT count(*) FROM payments")).scalar_one() == 0


def test_replay_of_a_completed_checkout_whose_order_was_canceled_is_409(
    shop: TestClient, db: Session, fake: FakeProvider
) -> None:
    login(shop, db, make_user(db))
    add_to_cart(shop, make_product(db, amount_cents=1500)[1])
    first = post(shop)
    assert first.status_code == 201 and first.json()["client_secret"]
    assert post(shop).json() == first.json()  # a plain replay while the order is payable

    db.execute(text("UPDATE orders SET status = 'canceled'"))  # e.g. payment_intent.canceled
    res = post(shop)
    assert res.status_code == 409 and res.json()["error"]["code"] == "order_canceled"


def test_replay_of_a_paid_free_order_still_replays(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    login(shop, db, make_user(db))
    add_to_cart(shop, make_product(db, amount_cents=0)[1])
    first = post(shop)
    assert first.status_code == 201 and first.json()["mode"] == "none"
    assert post(shop).json() == first.json()


def test_retry_resuming_a_pending_order_still_works(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    login(shop, db, make_user(db))
    add_to_cart(shop, make_product(db, amount_cents=1500)[1])
    fake.fail_next = ProviderError("api_connection_error", "Stripe is down")
    assert post(shop).status_code == 502
    res = post(shop)
    assert res.status_code == 201 and res.json()["mode"] == "payment" and res.json()["client_secret"]


def test_lost_lease_is_reported_as_in_progress_and_leaves_the_key_to_its_holder(
    client: TestClient, db: Session
) -> None:
    thief = LeaseThief(webhook_secret=make_fake().webhook_secret)
    thief.db = db
    with provider_override(client, thief) as shop:
        login(shop, db, make_user(db))
        add_to_cart(shop, make_product(db, amount_cents=1500)[1])
        res = post(shop)

    assert res.status_code == 409 and res.json()["error"]["code"] == "request_in_progress"
    row = db.execute(text("SELECT status, response_body FROM idempotency_keys WHERE key = :k"), {"k": KEY}).one()
    # Still the new holder's: in progress, its lease, the order checkpoint kept for it to resume.
    assert row.status == "in_progress" and row.response_body["lease"] == "thief"
    assert row.response_body["checkpoint"]["order_id"]
    # Our payments row was rolled back with the completion; the holder inserts it (same intent).
    assert db.execute(text("SELECT count(*) FROM payments")).scalar_one() == 0
