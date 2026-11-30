"""Account orders: keyset list, detail with keys and downloads only once paid."""

from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.payments.fake import FakeProvider
from tests.factories import login, make_product, make_user
from tests.factories.commerce import (
    add_keys,
    add_to_cart,
    checkout,
    intent_object,
    make_fake,
    mount_account_orders,
    provider_override,
    run_jobs,
    send_webhook,
)


@pytest.fixture
def fake() -> FakeProvider:
    return make_fake()


@pytest.fixture
def shop(client: TestClient, fake: FakeProvider) -> Iterator[TestClient]:
    with provider_override(client, fake) as c:
        mount_account_orders(c)
        yield c


def place(shop: TestClient, price: int, quantity: int = 1) -> str:
    add_to_cart(shop, price, quantity)
    return str(checkout(shop)["order_number"])


def test_requires_login(shop: TestClient) -> None:
    assert shop.get("/api/v1/account/orders").status_code == 401
    assert shop.get("/api/v1/account/orders/SF-1").status_code == 401


def test_list_is_newest_first_with_keyset_pages(shop: TestClient, db: Session) -> None:
    login(shop, db, make_user(db))
    numbers = [place(shop, make_product(db, amount_cents=100 * (n + 1))[1], n + 1) for n in range(3)]
    # Same transaction in tests means the same created_at: the id breaks the tie.
    first = shop.get("/api/v1/account/orders", params={"limit": 2}).json()
    assert [o["number"] for o in first["items"]] == numbers[::-1][:2]
    assert first["items"][0]["item_count"] == 3 and first["items"][0]["total_cents"] == 900
    assert first["next_cursor"]
    second = shop.get("/api/v1/account/orders", params={"limit": 2, "after": first["next_cursor"]}).json()
    assert [o["number"] for o in second["items"]] == [numbers[0]]
    assert second["next_cursor"] is None


def test_list_shows_only_my_orders(shop: TestClient, db: Session) -> None:
    login(shop, db, make_user(db))
    place(shop, make_product(db)[1])
    login(shop, db, make_user(db))
    assert shop.get("/api/v1/account/orders").json() == {"items": [], "next_cursor": None}


def test_invalid_cursor(shop: TestClient, db: Session) -> None:
    login(shop, db, make_user(db))
    res = shop.get("/api/v1/account/orders", params={"after": "not-a-cursor"})
    assert res.status_code == 400 and res.json()["error"]["code"] == "invalid_cursor"


def test_detail_hides_keys_and_downloads_until_paid(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    login(shop, db, make_user(db))
    product, price = make_product(db, name="Editor Pro", license=True, amount_cents=4900)
    db.execute(text("UPDATE products SET download_url = 'https://dl.example.com/e' WHERE id = :p"), {"p": product})
    keys = add_keys(db, product, 2)
    number = place(shop, price, 2)

    pending = shop.get(f"/api/v1/account/orders/{number}").json()
    assert pending["status"] == "pending" and pending["license_keys_pending"] is False
    assert all(i["license_keys"] == [] and i["download_url"] is None for i in pending["items"])
    assert [p["status"] for p in pending["payments"]] == ["requires_action"]
    assert pending["billing_address"]["city"] == "Springfield"

    send_webhook(shop, fake, "payment_intent.succeeded", intent_object(db, number))
    run_jobs(db, kinds={"process_webhook"})

    paid = shop.get(f"/api/v1/account/orders/{number}").json()
    assert paid["status"] == "paid" and paid["paid_at"] is not None
    assert sorted(k for i in paid["items"] for k in i["license_keys"]) == sorted(keys)
    assert {i["download_url"] for i in paid["items"]} == {"https://dl.example.com/e"}
    assert (paid["subtotal_cents"], paid["discount_cents"], paid["tax_cents"], paid["total_cents"]) == (
        9800,
        0,
        0,
        9800,
    )
    assert [p["status"] for p in paid["payments"]] == ["succeeded"]
    assert paid["license_keys_pending"] is False


def test_detail_flags_pending_keys_after_shortage(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    login(shop, db, make_user(db))
    _, price = make_product(db, license=True)
    number = place(shop, price)
    send_webhook(shop, fake, "payment_intent.succeeded", intent_object(db, number))
    run_jobs(db, kinds={"process_webhook"})
    detail = shop.get(f"/api/v1/account/orders/{number}").json()
    assert detail["status"] == "paid" and detail["license_keys_pending"] is True


def test_detail_of_someone_elses_order_is_404(shop: TestClient, db: Session) -> None:
    login(shop, db, make_user(db))
    number = place(shop, make_product(db)[1])
    login(shop, db, make_user(db))
    res = shop.get(f"/api/v1/account/orders/{number}")
    assert res.status_code == 404 and res.json()["error"]["code"] == "order_not_found"


def test_openapi_has_operation_ids_and_tags(shop: TestClient) -> None:
    schema = shop.get("/api/v1/openapi.json").json()
    ops = {
        (method.upper(), path): op
        for path, item in schema["paths"].items()
        for method, op in item.items()
        if path.startswith(("/api/v1/cart", "/api/v1/checkout", "/api/v1/account/orders", "/api/v1/webhooks"))
    }
    expected = {
        ("GET", "/api/v1/cart"): ("getCart", "cart"),
        ("POST", "/api/v1/cart/items"): ("addCartItem", "cart"),
        ("PATCH", "/api/v1/cart/items/{item_id}"): ("updateCartItem", "cart"),
        ("DELETE", "/api/v1/cart/items/{item_id}"): ("removeCartItem", "cart"),
        ("POST", "/api/v1/cart/discount"): ("applyCartDiscount", "cart"),
        ("DELETE", "/api/v1/cart/discount"): ("removeCartDiscount", "cart"),
        ("POST", "/api/v1/checkout/quote"): ("quoteCheckout", "checkout"),
        ("POST", "/api/v1/checkout"): ("createCheckout", "checkout"),
        ("GET", "/api/v1/checkout/orders/{number}"): ("getCheckoutOrderStatus", "checkout"),
        ("GET", "/api/v1/account/orders"): ("listAccountOrders", "account"),
        ("GET", "/api/v1/account/orders/{number}"): ("getAccountOrder", "account"),
        ("POST", "/api/v1/webhooks/stripe"): ("receiveStripeWebhook", "webhooks"),
    }
    assert {k: (v["operationId"], v["tags"][0]) for k, v in ops.items()} == expected
    create = ops[("POST", "/api/v1/checkout")]
    assert create["responses"]["201"]["content"]["application/json"]["schema"]["$ref"].endswith("/CheckoutOut")
    assert any(p["name"] == "Idempotency-Key" for p in create["parameters"])


def test_detail_lists_the_orders_refunds(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    login(shop, db, make_user(db))
    _, price = make_product(db, name="Editor Pro", amount_cents=4900)
    number = place(shop, price)
    assert shop.get(f"/api/v1/account/orders/{number}").json()["refunds"] == []
    send_webhook(shop, fake, "payment_intent.succeeded", intent_object(db, number))
    run_jobs(db, kinds={"process_webhook"})
    payment_id = db.execute(
        text("SELECT p.id FROM payments p JOIN orders o ON o.id = p.order_id WHERE o.number = :n"), {"n": number}
    ).scalar_one()
    for amount, status, reason, at in [
        (1000, "succeeded", "requested_by_customer", "2026-11-02T10:00:00+00:00"),
        (500, "pending", "", "2026-11-03T10:00:00+00:00"),
    ]:
        db.execute(
            text(
                "INSERT INTO refunds (payment_id, amount_cents, status, reason, created_at)"
                " VALUES (:p, :a, :s, :r, :at)"
            ),
            {"p": payment_id, "a": amount, "s": status, "r": reason, "at": at},
        )
    db.commit()

    refunds = shop.get(f"/api/v1/account/orders/{number}").json()["refunds"]
    assert [(r["amount_cents"], r["currency"], r["status"], r["reason"]) for r in refunds] == [
        (1000, "USD", "succeeded", "requested_by_customer"),
        (500, "USD", "pending", ""),
    ]
    assert datetime.fromisoformat(refunds[0]["created_at"]) == datetime(2026, 11, 2, 10, tzinfo=UTC)
