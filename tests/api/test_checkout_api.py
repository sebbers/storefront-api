"""Checkout API: quote, create (idempotent), status poll."""

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.payments.fake import FakeProvider
from app.payments.provider import PaymentIntent, ProviderError
from tests.factories import login, make_product, make_user
from tests.factories.commerce import (
    ADDRESS,
    add_keys,
    add_to_cart,
    checkout,
    emails,
    make_fake,
    order_row,
    payment_row,
    provider_override,
)


class SpyProvider(FakeProvider):
    """FakeProvider that also records the save_payment_method flag."""

    saved: list[bool]

    def create_payment_intent(self, **kwargs: Any) -> PaymentIntent:
        self.saved.append(bool(kwargs.get("save_payment_method")))
        return super().create_payment_intent(**kwargs)


@pytest.fixture
def fake() -> SpyProvider:
    spy = SpyProvider(webhook_secret=make_fake().webhook_secret)
    spy.saved = []
    return spy


@pytest.fixture
def shop(client: TestClient, fake: FakeProvider) -> Iterator[TestClient]:
    with provider_override(client, fake) as c:
        yield c


@pytest.fixture
def buyer(shop: TestClient, db: Session) -> int:
    user = make_user(db, email="buyer@example.com", name="Ada Buyer")
    login(shop, db, user)
    return user


def post_checkout(client: TestClient, key: str | None = "checkout-key-0001", body: Any = None) -> Any:
    headers = {"Idempotency-Key": key} if key is not None else {}
    return client.post("/api/v1/checkout", json=body or {"billing_address": ADDRESS}, headers=headers)


# --- create ------------------------------------------------------------------------------


def test_checkout_creates_pending_order_and_payment_intent(
    shop: TestClient, db: Session, buyer: int, fake: SpyProvider
) -> None:
    product, price = make_product(db, name="Editor Pro", amount_cents=4900)
    add_to_cart(shop, price, 2)

    body = checkout(shop)
    assert body["status"] == "pending" and body["total_cents"] == 9800 and body["currency"] == "USD"
    assert body["order_number"].startswith("SF-") and body["client_secret"].endswith("_secret")

    order = order_row(db, body["order_number"])
    assert (order.user_id, order.kind, order.status) == (buyer, "checkout", "pending")
    assert (order.subtotal_cents, order.discount_cents, order.tax_cents, order.total_cents) == (9800, 0, 0, 9800)
    assert order.billing_address["city"] == "Springfield" and order.cart_id is not None
    item = db.execute(text("SELECT * FROM order_items WHERE order_id = :o"), {"o": order.id}).one()
    assert (item.product_id, item.price_id, item.product_name) == (product, price, "Editor Pro")
    assert (item.unit_amount_cents, item.quantity, item.line_total_cents) == (4900, 2, 9800)

    cart_status = db.execute(text("SELECT status FROM carts WHERE id = :c"), {"c": order.cart_id}).scalar_one()
    assert cart_status == "converted"

    payment = payment_row(db, order.id)
    assert (payment.provider, payment.status, payment.amount_cents) == ("fake", "requires_action", 9800)
    assert payment.provider_payment_id + "_secret" == body["client_secret"]

    # The provider saw our order id, and the customer was created once and stored.
    (_, pi_call) = next(c for c in fake.calls if c[0] == "create_payment_intent")
    assert pi_call == {"amount_cents": 9800, "metadata": {"order_id": str(order.id), "order_number": order.number}}
    customer = db.execute(text("SELECT stripe_customer_id FROM users WHERE id = :u"), {"u": buyer}).scalar_one()
    assert customer.startswith("cus_fake_") and fake.count("customer") == 1
    assert fake.saved == [False]

    # The cart is empty now (converted); the next GET shows a fresh one.
    assert shop.get("/api/v1/cart").json()["items"] == []


def test_existing_provider_customer_is_reused(shop: TestClient, db: Session, buyer: int, fake: SpyProvider) -> None:
    db.execute(text("UPDATE users SET stripe_customer_id = 'cus_existing' WHERE id = :u"), {"u": buyer})
    add_to_cart(shop, make_product(db)[1])
    checkout(shop)
    assert fake.count("customer") == 0


def test_recurring_line_saves_the_payment_method(shop: TestClient, db: Session, buyer: int, fake: SpyProvider) -> None:
    add_to_cart(shop, make_product(db, kind="recurring", interval="month", amount_cents=900)[1])
    checkout(shop)
    assert fake.saved == [True]


def test_license_seats_stay_one_item_with_quantity(shop: TestClient, db: Session, buyer: int) -> None:
    _, price = make_product(db, license=True, amount_cents=1000)
    add_to_cart(shop, price, 3)
    order = order_row(db, checkout(shop)["order_number"])
    rows = db.execute(
        text("SELECT quantity, line_total_cents, delivers_license_key FROM order_items WHERE order_id = :o"),
        {"o": order.id},
    )
    assert [tuple(r) for r in rows] == [(3, 3000, True)]
    assert order.total_cents == 3000


def test_zero_total_order_is_paid_immediately(shop: TestClient, db: Session, buyer: int, fake: SpyProvider) -> None:
    product, price = make_product(db, license=True, amount_cents=0)
    (key,) = add_keys(db, product, 1)
    add_to_cart(shop, price)
    body = checkout(shop)
    assert body["status"] == "paid" and body["client_secret"] is None and body["total_cents"] == 0
    assert body["mode"] == "none"
    order = order_row(db, body["order_number"])
    assert order.paid_at is not None
    assert db.execute(text("SELECT count(*) FROM payments")).scalar_one() == 0
    assert fake.count("payment_intent") == 0
    (receipt,) = emails(db, "receipt")
    assert receipt.payload["to"] == "buyer@example.com"
    assert receipt.payload["context"]["license_keys"][0]["key"] == key


def test_requires_login(shop: TestClient) -> None:
    res = post_checkout(shop)
    assert res.status_code == 401


def test_unverified_users_can_check_out(shop: TestClient, db: Session) -> None:
    login(shop, db, make_user(db, verified=False))
    add_to_cart(shop, make_product(db)[1])
    assert post_checkout(shop).status_code == 201


def test_requires_idempotency_key(shop: TestClient, db: Session, buyer: int) -> None:
    add_to_cart(shop, make_product(db)[1])
    res = post_checkout(shop, key=None)
    assert res.status_code == 400 and res.json()["error"]["code"] == "idempotency_key_required"
    res = post_checkout(shop, key="short")
    assert res.status_code == 400 and res.json()["error"]["code"] == "idempotency_key_invalid"


def test_empty_cart(shop: TestClient, db: Session, buyer: int) -> None:
    res = post_checkout(shop)
    assert res.status_code == 400 and res.json()["error"]["code"] == "cart_empty"
    # Nothing was committed, so the key is free: add something and retry with the same key.
    add_to_cart(shop, make_product(db)[1])
    assert post_checkout(shop).status_code == 201


@pytest.mark.parametrize("amount", [1, 49])
def test_total_below_card_minimum_is_refused_before_the_order(
    shop: TestClient, db: Session, buyer: int, fake: SpyProvider, amount: int
) -> None:
    """Stripe can't charge 1-49 cents: refuse up front instead of converting the cart into an
    order that can never get a PaymentIntent."""
    add_to_cart(shop, make_product(db, amount_cents=amount)[1])
    res = post_checkout(shop)
    assert res.status_code == 400 and res.json()["error"]["code"] == "amount_below_minimum"
    assert db.execute(text("SELECT count(*) FROM orders")).scalar_one() == 0
    assert db.execute(text("SELECT status FROM carts WHERE user_id = :u"), {"u": buyer}).scalar_one() == "open"
    assert fake.count("payment_intent") == 0
    # The cart is intact and the key is free: add more and the same key goes through.
    add_to_cart(shop, make_product(db, amount_cents=100)[1])
    assert post_checkout(shop).status_code == 201


def test_total_at_card_minimum_is_accepted(shop: TestClient, db: Session, buyer: int, fake: SpyProvider) -> None:
    add_to_cart(shop, make_product(db, amount_cents=50)[1])
    assert post_checkout(shop).status_code == 201 and fake.count("payment_intent") == 1


def test_discount_down_to_a_few_cents_is_refused(
    shop: TestClient, db: Session, buyer: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.domain.lines import DiscountResult
    from app.services import discounts

    discount_id = db.execute(
        text("INSERT INTO discounts (code, kind, amount_off_cents) VALUES ('BIG', 'amount', 980) RETURNING id")
    ).scalar_one()
    monkeypatch.setattr(
        discounts,
        "evaluate_discount",
        lambda session, *, code, user_id, lines, now: DiscountResult(discount_id, "BIG", [980] * len(lines)),
    )
    add_to_cart(shop, make_product(db, amount_cents=1000)[1])
    db.execute(text("UPDATE carts SET discount_code = 'BIG' WHERE user_id = :u"), {"u": buyer})
    res = post_checkout(shop)
    assert res.status_code == 400 and res.json()["error"]["code"] == "amount_below_minimum"


def test_unavailable_item_blocks_checkout(shop: TestClient, db: Session, buyer: int) -> None:
    _, price = make_product(db, name="Old Thing")
    add_to_cart(shop, price)
    db.execute(text("UPDATE prices SET active = false WHERE id = :id"), {"id": price})
    res = post_checkout(shop)
    assert res.status_code == 409 and res.json()["error"]["code"] == "cart_item_unavailable"
    assert db.execute(text("SELECT count(*) FROM orders")).scalar_one() == 0


def test_discount_revalidated_at_checkout(shop: TestClient, db: Session, buyer: int) -> None:
    add_to_cart(shop, make_product(db)[1])
    db.execute(text("UPDATE carts SET discount_code = 'GONE' WHERE user_id = :u"), {"u": buyer})
    res = post_checkout(shop)
    assert res.status_code == 400 and res.json()["error"]["code"] == "discount_not_found"


def test_discount_and_tax_flow_into_the_order(
    shop: TestClient, db: Session, buyer: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.domain.lines import DiscountResult, TaxResult
    from app.services import discounts, tax

    discount_id = db.execute(
        text("INSERT INTO discounts (code, kind, percent_off) VALUES ('TEN', 'percent', 10) RETURNING id")
    ).scalar_one()
    monkeypatch.setattr(
        discounts,
        "evaluate_discount",
        lambda session, *, code, user_id, lines, now: DiscountResult(
            discount_id, "TEN", [line.subtotal_cents // 10 for line in lines]
        ),
    )
    monkeypatch.setattr(
        tax,
        "quote_tax",
        lambda session, *, lines, line_discounts, address, now: TaxResult(
            [(line.subtotal_cents - d) * 725 // 10000 for line, d in zip(lines, line_discounts, strict=True)],
            [725] * len(lines),
            jurisdiction="CA",
        ),
    )
    add_to_cart(shop, make_product(db, amount_cents=10000)[1])
    db.execute(text("UPDATE carts SET discount_code = 'TEN' WHERE user_id = :u"), {"u": buyer})

    quote = shop.post("/api/v1/checkout/quote", json={"billing_address": ADDRESS}).json()
    assert (quote["subtotal_cents"], quote["discount_cents"], quote["tax_cents"], quote["total_cents"]) == (
        10000,
        1000,
        652,
        9652,
    )
    assert quote["discount_code"] == "TEN" and quote["tax_jurisdiction"] == "CA"
    assert quote["lines"][0]["tax_rate_bps"] == 725

    body = checkout(shop)
    order = order_row(db, body["order_number"])
    assert (order.discount_cents, order.tax_cents, order.total_cents, order.discount_id) == (
        1000,
        652,
        9652,
        discount_id,
    )
    assert order.tax_detail == {"jurisdiction": "CA"}
    item = db.execute(text("SELECT * FROM order_items WHERE order_id = :o"), {"o": order.id}).one()
    assert (item.discount_cents, item.tax_cents, item.tax_rate_bps, item.tax_jurisdiction) == (1000, 652, 725, "CA")


def test_key_reused_with_a_different_body(shop: TestClient, db: Session, buyer: int) -> None:
    add_to_cart(shop, make_product(db)[1])
    assert post_checkout(shop).status_code == 201
    other = {"billing_address": {**ADDRESS, "city": "Shelbyville"}}
    res = post_checkout(shop, body=other)
    assert res.status_code == 422 and res.json()["error"]["code"] == "idempotency_key_reused"


def test_request_in_progress(shop: TestClient, db: Session, buyer: int) -> None:
    from app.services.idempotency import request_hash

    db.execute(
        text(
            "INSERT INTO idempotency_keys (key, user_id, scope, endpoint, request_hash, expires_at)"
            " VALUES ('checkout-key-0001', :u, :scope, 'POST /checkout', :h, now() + interval '1 hour')"
        ),
        {"u": buyer, "scope": f"user:{buyer}", "h": request_hash({"billing_address": {**ADDRESS, "line2": ""}})},
    )
    add_to_cart(shop, make_product(db)[1])
    res = post_checkout(shop)
    assert res.status_code == 409 and res.json()["error"]["code"] == "request_in_progress"


def test_keys_are_scoped_per_user(shop: TestClient, db: Session, buyer: int) -> None:
    add_to_cart(shop, make_product(db)[1])
    first = post_checkout(shop).json()
    login(shop, db, make_user(db))
    add_to_cart(shop, make_product(db)[1])
    second = post_checkout(shop).json()  # same key, other user: a different order
    assert first["order_number"] != second["order_number"]


def test_provider_error_then_retry_resumes_the_same_order(
    shop: TestClient, db: Session, buyer: int, fake: SpyProvider
) -> None:
    add_to_cart(shop, make_product(db, amount_cents=1500)[1])
    fake.fail_next = ProviderError("api_connection_error", "Stripe is down")
    res = post_checkout(shop)
    assert res.status_code == 502 and res.json()["error"]["code"] == "payment_provider_error"
    assert db.execute(text("SELECT count(*) FROM orders")).scalar_one() == 1
    assert db.execute(text("SELECT count(*) FROM payments")).scalar_one() == 0

    res = post_checkout(shop)
    assert res.status_code == 201
    assert db.execute(text("SELECT count(*) FROM orders")).scalar_one() == 1
    assert res.json()["order_number"] == db.execute(text("SELECT number FROM orders")).scalar_one()
    assert fake.count("payment_intent") == 1 and fake.count("customer") == 1


# --- quote -------------------------------------------------------------------------------


def test_quote_has_no_side_effects(shop: TestClient, db: Session) -> None:
    _, price = make_product(db, amount_cents=1234)
    add_to_cart(shop, price, 2)  # a guest cart: quote works before login
    res = shop.post("/api/v1/checkout/quote", json={"billing_address": ADDRESS})
    assert res.status_code == 200
    q = res.json()
    assert (q["subtotal_cents"], q["discount_cents"], q["tax_cents"], q["total_cents"]) == (2468, 0, 0, 2468)
    (line,) = q["lines"]
    assert (line["quantity"], line["unit_amount_cents"], line["line_total_cents"]) == (2, 1234, 2468)
    assert db.execute(text("SELECT count(*) FROM orders")).scalar_one() == 0
    assert db.execute(text("SELECT status FROM carts")).scalar_one() == "open"


def test_quote_empty_cart(shop: TestClient) -> None:
    res = shop.post("/api/v1/checkout/quote", json={"billing_address": ADDRESS})
    assert res.status_code == 400 and res.json()["error"]["code"] == "cart_empty"


def test_quote_validates_address_shape(shop: TestClient) -> None:
    res = shop.post("/api/v1/checkout/quote", json={})
    assert res.status_code == 422


# --- status poll -------------------------------------------------------------------------


def test_order_status_poll_owner_only(shop: TestClient, db: Session, buyer: int) -> None:
    add_to_cart(shop, make_product(db, amount_cents=500)[1])
    number = checkout(shop)["order_number"]
    res = shop.get(f"/api/v1/checkout/orders/{number}")
    assert res.status_code == 200
    assert res.json() == {"number": number, "status": "pending", "total_cents": 500, "currency": "USD", "paid_at": None}

    login(shop, db, make_user(db))
    res = shop.get(f"/api/v1/checkout/orders/{number}")
    assert res.status_code == 404 and res.json()["error"]["code"] == "order_not_found"
    shop.cookies.clear()
    assert shop.get(f"/api/v1/checkout/orders/{number}").status_code == 401
