"""C2: POST /checkout retried with the same key returns the same order and never creates a
second PaymentIntent."""

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from tests.factories import login, make_product, make_user
from tests.factories.commerce import ADDRESS, add_to_cart, make_fake, provider_override


def test_c2_checkout_retry_returns_same_order(client: TestClient, db: Session) -> None:
    fake = make_fake()
    with provider_override(client, fake) as shop:
        login(shop, db, make_user(db))
        add_to_cart(shop, make_product(db, amount_cents=4900)[1])
        headers = {"Idempotency-Key": "c2-retry-key-123"}
        payload = {"billing_address": ADDRESS}

        first = shop.post("/api/v1/checkout", json=payload, headers=headers)
        second = shop.post("/api/v1/checkout", json=payload, headers=headers)
        third = shop.post("/api/v1/checkout", json=payload, headers=headers)

    assert first.status_code == second.status_code == third.status_code == 201
    assert first.json() == second.json() == third.json()
    assert "Idempotent-Replayed" not in first.headers
    assert second.headers["Idempotent-Replayed"] == "true"
    assert fake.count("payment_intent") == 1
    assert db.execute(text("SELECT count(*) FROM orders")).scalar_one() == 1
    assert db.execute(text("SELECT count(*) FROM payments")).scalar_one() == 1


def test_c2_new_key_after_checkout_does_not_reorder(client: TestClient, db: Session) -> None:
    """A second checkout attempt with a fresh key finds the cart converted: nothing to buy."""
    fake = make_fake()
    with provider_override(client, fake) as shop:
        login(shop, db, make_user(db))
        add_to_cart(shop, make_product(db)[1])
        payload = {"billing_address": ADDRESS}
        assert (
            shop.post("/api/v1/checkout", json=payload, headers={"Idempotency-Key": "c2-key-one-1"}).status_code == 201
        )
        res = shop.post("/api/v1/checkout", json=payload, headers={"Idempotency-Key": "c2-key-two-2"})
    assert res.status_code == 400 and res.json()["error"]["code"] == "cart_empty"
    assert fake.count("payment_intent") == 1
