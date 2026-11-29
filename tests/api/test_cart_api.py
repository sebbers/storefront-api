"""Cart API: guest cookie carts, user carts, re-pricing, quantity rules, discount codes."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import ratelimit
from app.auth.tokens import hash_token
from app.services.cart import CART_COOKIE
from tests.factories import login, make_product, make_user
from tests.factories.commerce import add_to_cart


@pytest.fixture(autouse=True)
def _reset_rate_limits() -> None:
    ratelimit.reset()


def test_empty_cart_without_creating_one(client: TestClient, db: Session) -> None:
    res = client.get("/api/v1/cart")
    assert res.status_code == 200
    body = res.json()
    assert body["items"] == [] and body["total_cents"] == 0 and body["currency"] == "USD"
    assert CART_COOKIE not in res.cookies
    assert db.execute(text("SELECT count(*) FROM carts")).scalar_one() == 0


def test_guest_add_sets_httponly_cookie_and_stores_only_the_hash(client: TestClient, db: Session) -> None:
    _, price = make_product(db, amount_cents=2500)
    res = client.post("/api/v1/cart/items", json={"price_id": price, "quantity": 2})
    assert res.status_code == 200
    set_cookie = res.headers["set-cookie"]
    assert (
        set_cookie.startswith(f"{CART_COOKIE}=") and "HttpOnly" in set_cookie and "samesite=lax" in set_cookie.lower()
    )
    token = res.cookies[CART_COOKIE]
    stored = db.execute(text("SELECT token_hash, user_id FROM carts")).one()
    assert bytes(stored.token_hash) == hash_token(token) and stored.user_id is None
    body = res.json()
    assert body["subtotal_cents"] == 5000 and body["total_cents"] == 5000 and body["item_count"] == 2
    (item,) = body["items"]
    assert item["unit_amount_cents"] == 2500 and item["line_total_cents"] == 5000 and item["available"]

    # The cookie finds the same cart again; a second add doesn't create another cart.
    again = client.post("/api/v1/cart/items", json={"price_id": price, "quantity": 1})
    assert CART_COOKIE not in again.cookies
    assert again.json()["items"][0]["quantity"] == 3
    assert db.execute(text("SELECT count(*) FROM carts")).scalar_one() == 1


def test_adding_the_same_price_merges_quantity(client: TestClient, db: Session) -> None:
    _, a = make_product(db, amount_cents=1000)
    _, b = make_product(db, amount_cents=300)
    add_to_cart(client, a, 1)
    add_to_cart(client, b, 2)
    body = add_to_cart(client, a, 4)
    assert [(i["price_id"], i["quantity"]) for i in body["items"]] == [(a, 5), (b, 2)]
    assert body["subtotal_cents"] == 5 * 1000 + 2 * 300


def test_user_cart_is_per_user(client: TestClient, db: Session) -> None:
    _, price = make_product(db)
    user = make_user(db)
    login(client, db, user)
    add_to_cart(client, price)
    row = db.execute(text("SELECT user_id, token_hash FROM carts")).one()
    assert row.user_id == user and row.token_hash is None


@pytest.mark.parametrize("status", ["draft", "archived"])
def test_only_active_products_can_be_added(client: TestClient, db: Session, status: str) -> None:
    _, price = make_product(db, status=status)
    res = client.post("/api/v1/cart/items", json={"price_id": price})
    assert res.status_code == 400
    assert res.json()["error"] == {
        "code": "price_not_available",
        "message": "That price isn't available",
        "field": "price_id",
    }


def test_inactive_price_rejected(client: TestClient, db: Session) -> None:
    _, price = make_product(db)
    db.execute(text("UPDATE prices SET active = false WHERE id = :id"), {"id": price})
    res = client.post("/api/v1/cart/items", json={"price_id": price})
    assert res.status_code == 400 and res.json()["error"]["code"] == "price_not_available"


def test_unknown_price_rejected(client: TestClient) -> None:
    res = client.post("/api/v1/cart/items", json={"price_id": 999999})
    assert res.status_code == 400


@pytest.mark.parametrize("quantity", [0, -1, 101])
def test_quantity_bounds(client: TestClient, db: Session, quantity: int) -> None:
    _, price = make_product(db)
    res = client.post("/api/v1/cart/items", json={"price_id": price, "quantity": quantity})
    assert res.status_code == 422 and res.json()["error"]["code"] == "invalid_request"


def test_merged_quantity_over_100_rejected(client: TestClient, db: Session) -> None:
    _, price = make_product(db)
    add_to_cart(client, price, 60)
    res = client.post("/api/v1/cart/items", json={"price_id": price, "quantity": 41})
    assert res.status_code == 400 and res.json()["error"]["code"] == "quantity_too_large"


def test_patch_and_delete_items(client: TestClient, db: Session) -> None:
    _, price = make_product(db, amount_cents=700)
    item_id = add_to_cart(client, price)["items"][0]["id"]
    res = client.patch(f"/api/v1/cart/items/{item_id}", json={"quantity": 3})
    assert res.status_code == 200 and res.json()["total_cents"] == 2100
    res = client.delete(f"/api/v1/cart/items/{item_id}")
    assert res.status_code == 200 and res.json()["items"] == []


def test_cannot_touch_someone_elses_item(client: TestClient, db: Session) -> None:
    _, price = make_product(db)
    item_id = add_to_cart(client, price)["items"][0]["id"]
    client.cookies.clear()
    other_price = make_product(db)[1]
    add_to_cart(client, other_price)  # a different guest cart
    assert client.patch(f"/api/v1/cart/items/{item_id}", json={"quantity": 2}).status_code == 404
    res = client.delete(f"/api/v1/cart/items/{item_id}")
    assert res.status_code == 404 and res.json()["error"]["code"] == "cart_item_not_found"


def test_patch_without_cart_is_404(client: TestClient) -> None:
    assert client.patch("/api/v1/cart/items/1", json={"quantity": 2}).status_code == 404


def test_cart_is_repriced_and_deactivated_prices_drop_out(client: TestClient, db: Session) -> None:
    _, keep = make_product(db, amount_cents=1000)
    _, gone = make_product(db, amount_cents=500)
    add_to_cart(client, keep)
    add_to_cart(client, gone, 2)
    db.execute(text("UPDATE prices SET active = false WHERE id = :id"), {"id": gone})
    body = client.get("/api/v1/cart").json()
    assert body["subtotal_cents"] == 1000 and body["total_cents"] == 1000
    unavailable = next(i for i in body["items"] if i["price_id"] == gone)
    assert unavailable["available"] is False and body["item_count"] == 1


def test_mutations_need_csrf_header(client: TestClient, db: Session) -> None:
    _, price = make_product(db)
    res = client.post("/api/v1/cart/items", json={"price_id": price}, headers={"X-Requested-With": ""})
    assert res.status_code == 403


def test_discount_code_surfaces_promotions_error(client: TestClient, db: Session) -> None:
    _, price = make_product(db)
    add_to_cart(client, price)
    res = client.post("/api/v1/cart/discount", json={"code": "NOPE"})
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "discount_not_found" and res.json()["error"]["field"] == "code"


def test_discount_on_empty_cart(client: TestClient) -> None:
    res = client.post("/api/v1/cart/discount", json={"code": "SAVE10"})
    assert res.status_code == 400 and res.json()["error"]["code"] == "cart_empty"


def test_discount_applied_and_removed(client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    from app.domain.lines import DiscountResult
    from app.services import discounts

    def ten_percent(session: Session, *, code: str, user_id: int | None, lines: list, now: object) -> DiscountResult:  # type: ignore[type-arg]
        return DiscountResult(1, code.upper(), [line.subtotal_cents // 10 for line in lines])

    monkeypatch.setattr(discounts, "evaluate_discount", ten_percent)
    _, price = make_product(db, amount_cents=2000)
    add_to_cart(client, price, 2)
    body = client.post("/api/v1/cart/discount", json={"code": "save10"}).json()
    assert body["discount_code"] == "SAVE10"
    assert (body["subtotal_cents"], body["discount_cents"], body["total_cents"]) == (4000, 400, 3600)
    assert body["items"][0]["discount_cents"] == 400 and body["items"][0]["line_total_cents"] == 3600

    body = client.delete("/api/v1/cart/discount").json()
    assert body["discount_code"] is None and body["total_cents"] == 4000


def test_stored_code_that_stops_applying_is_reported_not_fatal(
    client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, price = make_product(db, amount_cents=2000)
    add_to_cart(client, price)
    db.execute(text("UPDATE carts SET discount_code = 'OLD'"))
    body = client.get("/api/v1/cart").json()  # the stub raises discount_not_found
    assert body["discount_code"] is None and body["total_cents"] == 2000
    assert body["discount_error"]["code"] == "discount_not_found"
