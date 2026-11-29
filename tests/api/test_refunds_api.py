"""Admin refund routes: POST /admin/orders/{id}/refunds and GET /admin/orders/{id}/refunds."""

from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.payments.fake import FakeProvider
from app.payments.provider import ProviderError
from tests.factories import login, make_user
from tests.factories.commerce import make_fake, paid_order, provider_override


@pytest.fixture
def fake() -> FakeProvider:
    return make_fake()


@pytest.fixture
def shop(client: TestClient, fake: FakeProvider) -> Iterator[TestClient]:
    with provider_override(client, fake) as c:
        yield c


@pytest.fixture
def admin_id(db: Session) -> int:
    return make_user(db, role="admin", email="boss@example.com")


def as_admin(shop: TestClient, db: Session, admin_id: int) -> TestClient:
    login(shop, db, admin_id)
    return shop


def post_refund(shop: TestClient, order_id: int, body: dict[str, Any], key: str | None = "refund-api-key-1") -> Any:
    headers = {"Idempotency-Key": key} if key else {}
    return shop.post(f"/api/v1/admin/orders/{order_id}/refunds", json=body, headers=headers)


def test_refund_and_list(shop: TestClient, db: Session, fake: FakeProvider, admin_id: int) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    as_admin(shop, db, admin_id)

    res = post_refund(shop, order.id, {"amount_cents": 1200, "reason": "Late delivery"})
    assert res.status_code == 201, res.text
    body = res.json()
    assert (body["amount_cents"], body["currency"], body["status"], body["reason"]) == (
        1200,
        "USD",
        "succeeded",
        "Late delivery",
    )
    assert body["created_by"] == admin_id and body["order_id"] == order.id
    assert "Idempotent-Replayed" not in res.headers

    replay = post_refund(shop, order.id, {"amount_cents": 1200, "reason": "Late delivery"})
    assert replay.status_code == 201 and replay.json() == body and replay.headers["Idempotent-Replayed"] == "true"

    listing = shop.get(f"/api/v1/admin/orders/{order.id}/refunds")
    assert listing.status_code == 200
    data = listing.json()
    assert (data["order_number"], data["order_status"], data["currency"]) == (order.number, "partially_refunded", "USD")
    assert (data["paid_cents"], data["refunded_cents"], data["pending_cents"], data["remaining_cents"]) == (
        5000,
        1200,
        0,
        3800,
    )
    assert [r["id"] for r in data["items"]] == [body["id"]]


def test_full_refund_via_api(shop: TestClient, db: Session, fake: FakeProvider, admin_id: int) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    as_admin(shop, db, admin_id)
    assert post_refund(shop, order.id, {"amount_cents": 5000}).status_code == 201
    data = shop.get(f"/api/v1/admin/orders/{order.id}/refunds").json()
    assert data["order_status"] == "refunded" and data["remaining_cents"] == 0


def test_exceeding_the_payment_is_422(shop: TestClient, db: Session, fake: FakeProvider, admin_id: int) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    as_admin(shop, db, admin_id)
    res = post_refund(shop, order.id, {"amount_cents": 5001})
    assert res.status_code == 422
    assert res.json()["error"] == {
        "code": "refund_exceeds_remaining",
        "message": "Only 5000 cents of this payment can still be refunded",
        "field": "amount_cents",
    }


@pytest.mark.parametrize("amount", [0, -5])
def test_amount_must_be_positive(shop: TestClient, db: Session, fake: FakeProvider, admin_id: int, amount: int) -> None:
    order = paid_order(shop, db, fake)
    as_admin(shop, db, admin_id)
    res = post_refund(shop, order.id, {"amount_cents": amount})
    assert res.status_code == 422 and res.json()["error"]["code"] == "invalid_request"


def test_float_amount_is_rejected(shop: TestClient, db: Session, fake: FakeProvider, admin_id: int) -> None:
    order = paid_order(shop, db, fake)
    as_admin(shop, db, admin_id)
    assert post_refund(shop, order.id, {"amount_cents": 10.5}).status_code == 422


def test_idempotency_key_required_and_reuse_rejected(
    shop: TestClient, db: Session, fake: FakeProvider, admin_id: int
) -> None:
    order = paid_order(shop, db, fake)
    as_admin(shop, db, admin_id)
    res = post_refund(shop, order.id, {"amount_cents": 100}, key=None)
    assert res.status_code == 400 and res.json()["error"]["code"] == "idempotency_key_required"
    assert post_refund(shop, order.id, {"amount_cents": 100}).status_code == 201
    res = post_refund(shop, order.id, {"amount_cents": 200})
    assert res.status_code == 422 and res.json()["error"]["code"] == "idempotency_key_reused"


def test_unknown_order_is_404(shop: TestClient, db: Session, admin_id: int) -> None:
    as_admin(shop, db, admin_id)
    res = post_refund(shop, 987654, {"amount_cents": 100})
    assert res.status_code == 404 and res.json()["error"]["code"] == "order_not_found"
    assert shop.get("/api/v1/admin/orders/987654/refunds").status_code == 404


def test_provider_errors_are_502(shop: TestClient, db: Session, fake: FakeProvider, admin_id: int) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    as_admin(shop, db, admin_id)
    fake.fail_next = ProviderError("APIConnectionError", "down")
    res = post_refund(shop, order.id, {"amount_cents": 100}, key="refund-api-transient")
    assert res.status_code == 502 and res.json()["error"]["code"] == "payment_provider_error"
    assert post_refund(shop, order.id, {"amount_cents": 100}, key="refund-api-transient").status_code == 201

    fake.fail_next = ProviderError("charge_disputed", "disputed")
    res = post_refund(shop, order.id, {"amount_cents": 100}, key="refund-api-refused")
    assert res.status_code == 502 and res.json()["error"]["code"] == "refund_failed"
    statuses = db.execute(text("SELECT status FROM refunds ORDER BY id")).scalars().all()
    assert statuses == ["succeeded", "failed"]


def test_requires_an_admin(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    order = paid_order(shop, db, fake)  # logged in as the customer
    assert post_refund(shop, order.id, {"amount_cents": 100}).status_code == 403
    assert shop.get(f"/api/v1/admin/orders/{order.id}/refunds").status_code == 403
    shop.cookies.clear()
    assert post_refund(shop, order.id, {"amount_cents": 100}).status_code == 401
    assert db.execute(text("SELECT count(*) FROM refunds")).scalar_one() == 0


def test_openapi_contract(shop: TestClient) -> None:
    schema = shop.get("/api/v1/openapi.json").json()
    item = schema["paths"]["/api/v1/admin/orders/{order_id}/refunds"]
    assert (item["post"]["operationId"], item["post"]["tags"]) == ("createOrderRefund", ["admin"])
    assert (item["get"]["operationId"], item["get"]["tags"]) == ("listOrderRefunds", ["admin"])
    assert item["post"]["responses"]["201"]["content"]["application/json"]["schema"]["$ref"].endswith("/RefundOut")
    assert item["get"]["responses"]["200"]["content"]["application/json"]["schema"]["$ref"].endswith("/OrderRefundsOut")
    assert {"409", "422", "502"} <= set(item["post"]["responses"])
    assert any(p["name"] == "Idempotency-Key" for p in item["post"]["parameters"])
    checkout = schema["components"]["schemas"]["CheckoutOut"]
    assert checkout["properties"]["mode"]["enum"] == ["payment", "setup", "none"] and "mode" in checkout["required"]
