"""Admin /admin/discounts: CRUD, validation mirroring the CHECKs, scope, deactivate, redemptions."""

from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.domain.lines import PricedLine
from app.errors import AppError
from app.services import discounts as discounts_service
from tests.factories import login, make_product, make_user
from tests.factories.promotions import NOW, audit_rows, discount_row, login_admin, make_discount, make_order

API = "/api/v1/admin/discounts"


@pytest.fixture
def admin(client: TestClient, db: Session) -> TestClient:
    login_admin(client, db)
    return client


def create(admin: TestClient, **body: Any) -> dict[str, Any]:
    payload = {"code": "SPRING", "kind": "percent", "percent_off": 15, **body}
    res = admin.post(API, json=payload)
    assert res.status_code == 201, res.text
    out: dict[str, Any] = res.json()
    return out


def error(res: Any) -> tuple[int, str, str | None]:
    e = res.json()["error"]
    return res.status_code, e["code"], e["field"]


# ---------------------------------------------------------------- access


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", ""),
        ("POST", ""),
        ("GET", "/1"),
        ("PATCH", "/1"),
        ("DELETE", "/1"),
        ("PUT", "/1/products"),
        ("POST", "/1/deactivate"),
        ("GET", "/1/redemptions"),
    ],
)
def test_customers_and_guests_are_refused(client: TestClient, db: Session, method: str, path: str) -> None:
    assert client.request(method, API + path, json={}).status_code == 401
    login(client, db, make_user(db))
    assert client.request(method, API + path, json={}).status_code == 403


# ---------------------------------------------------------------- create


def test_create_percent_discount(admin: TestClient, db: Session) -> None:
    p1, _ = make_product(db)
    body = create(
        admin,
        code="  Spring26 ",
        starts_at="2026-03-01T00:00:00Z",
        ends_at="2026-04-01T00:00:00Z",
        max_redemptions=100,
        per_customer_limit=1,
        min_subtotal_cents=2000,
        product_ids=[p1, p1],
    )
    assert body["code"] == "Spring26"
    assert body["kind"] == "percent" and body["percent_off"] == 15 and body["amount_off_cents"] is None
    assert body["currency"] == "USD"
    assert body["redemption_count"] == 0 and body["active"] is True
    assert body["duration"] == "once" and body["duration_periods"] is None
    assert body["product_ids"] == [p1]
    assert datetime.fromisoformat(body["starts_at"]) == datetime(2026, 3, 1, tzinfo=UTC)
    row = discount_row(db, body["id"])
    assert (row.max_redemptions, row.per_customer_limit, row.min_subtotal_cents) == (100, 1, 2000)
    (audit,) = audit_rows(db, "discount.created")
    assert audit.entity_id == body["id"] and audit.actor_id is not None
    assert audit.after["code"] == "Spring26" and audit.after["product_ids"] == [p1]


def test_create_amount_repeating_discount(admin: TestClient) -> None:
    body = create(
        admin,
        code="FIVE",
        kind="amount",
        percent_off=None,
        amount_off_cents=500,
        duration="repeating",
        duration_periods=3,
    )
    assert (body["amount_off_cents"], body["duration"], body["duration_periods"]) == (500, "repeating", 3)


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"percent_off": None}, "percent_off"),
        ({"percent_off": 0}, "percent_off"),
        ({"percent_off": 101}, "percent_off"),
        ({"percent_off": 10.5}, "percent_off"),
        ({"amount_off_cents": 100}, "amount_off_cents"),
        ({"kind": "amount", "percent_off": None}, "amount_off_cents"),
        ({"kind": "amount", "percent_off": None, "amount_off_cents": 0}, "amount_off_cents"),
        ({"kind": "amount", "percent_off": None, "amount_off_cents": 9.99}, "amount_off_cents"),
        ({"kind": "amount", "amount_off_cents": 100}, "percent_off"),
        ({"kind": "bogo"}, "kind"),
        ({"starts_at": "2026-03-01T00:00:00Z", "ends_at": "2026-03-01T00:00:00Z"}, "ends_at"),
        ({"starts_at": "2026-03-02T00:00:00Z", "ends_at": "2026-03-01T00:00:00Z"}, "ends_at"),
        ({"starts_at": "2026-03-01T00:00:00"}, "starts_at"),  # naive datetimes are ambiguous
        ({"max_redemptions": 0}, "max_redemptions"),
        ({"per_customer_limit": -1}, "per_customer_limit"),
        ({"min_subtotal_cents": -1}, "min_subtotal_cents"),
        ({"duration": "repeating"}, "duration_periods"),
        ({"duration_periods": 2}, "duration_periods"),
        ({"code": ""}, "code"),
        ({"code": "has space"}, "code"),
        ({"code": "x" * 65}, "code"),
        ({"product_ids": [999_999_999]}, "product_ids"),
    ],
)
def test_create_rejects_what_the_checks_reject(
    admin: TestClient, db: Session, body: dict[str, Any], field: str
) -> None:
    payload = {"code": "BAD", "kind": "percent", "percent_off": 10, **body}
    res = admin.post(API, json=payload)
    status, _, got_field = error(res)
    assert status == 422, res.text
    assert got_field == field
    assert db.execute(text("SELECT count(*) FROM discounts")).scalar_one() == 0


def test_create_duplicate_code_is_409_case_insensitive(admin: TestClient) -> None:
    create(admin, code="SPRING")
    assert error(admin.post(API, json={"code": "spring", "kind": "percent", "percent_off": 5})) == (
        409,
        "discount_code_taken",
        None,
    )


# ---------------------------------------------------------------- read


def test_get_and_404(admin: TestClient, db: Session) -> None:
    p1, _ = make_product(db)
    discount_id = make_discount(db, code="GETME", product_ids=[p1])
    body = admin.get(f"{API}/{discount_id}").json()
    assert body["code"] == "GETME" and body["product_ids"] == [p1]
    assert error(admin.get(f"{API}/999999")) == (404, "discount_not_found", None)


def test_list_filters_and_paginates(admin: TestClient, db: Session) -> None:
    ids = [make_discount(db, code=f"LIST{i}") for i in range(5)]
    make_discount(db, code="OTHER_OFF", active=False)
    first = admin.get(API, params={"q": "list", "limit": 2}).json()
    assert [d["id"] for d in first["items"]] == [ids[4], ids[3]]
    second = admin.get(API, params={"q": "list", "limit": 2, "after": first["next_cursor"]}).json()
    assert [d["id"] for d in second["items"]] == [ids[2], ids[1]]
    third = admin.get(API, params={"q": "list", "limit": 2, "after": second["next_cursor"]}).json()
    assert [d["id"] for d in third["items"]] == [ids[0]] and third["next_cursor"] is None
    inactive = admin.get(API, params={"active": "false"}).json()["items"]
    assert [d["code"] for d in inactive] == ["OTHER_OFF"]
    # LIKE wildcards in q are literal
    assert admin.get(API, params={"q": "_"}).json()["items"][0]["code"] == "OTHER_OFF"
    assert error(admin.get(API, params={"after": "garbage"})) == (400, "invalid_cursor", "after")


# ---------------------------------------------------------------- update


def test_update_changes_only_given_fields_and_audits(admin: TestClient, db: Session) -> None:
    body = create(admin, code="EDIT", max_redemptions=10, ends_at="2027-01-01T00:00:00Z")
    res = admin.patch(f"{API}/{body['id']}", json={"percent_off": 20, "ends_at": None})
    assert res.status_code == 200, res.text
    out = res.json()
    assert out["percent_off"] == 20 and out["ends_at"] is None and out["max_redemptions"] == 10
    (audit,) = audit_rows(db, "discount.updated")
    assert audit.before["percent_off"] == 15
    assert datetime.fromisoformat(audit.before["ends_at"]) == datetime(2027, 1, 1, tzinfo=UTC)
    assert audit.after == {"percent_off": 20, "ends_at": None}


def test_update_switching_kind_clears_the_other_amount(admin: TestClient) -> None:
    body = create(admin, code="SWITCH")
    out = admin.patch(f"{API}/{body['id']}", json={"kind": "amount", "amount_off_cents": 700}).json()
    assert (out["kind"], out["amount_off_cents"], out["percent_off"]) == ("amount", 700, None)
    res = admin.patch(f"{API}/{body['id']}", json={"kind": "percent"})
    assert error(res) == (422, "invalid_discount", "percent_off")


def test_update_leaving_repeating_clears_periods(admin: TestClient) -> None:
    body = create(admin, code="REP", duration="repeating", duration_periods=3)
    out = admin.patch(f"{API}/{body['id']}", json={"duration": "forever"}).json()
    assert (out["duration"], out["duration_periods"]) == ("forever", None)


def test_update_validates_the_merged_definition(admin: TestClient, db: Session) -> None:
    body = create(admin, code="MERGE", starts_at="2026-03-01T00:00:00Z")
    assert error(admin.patch(f"{API}/{body['id']}", json={"ends_at": "2026-02-01T00:00:00Z"})) == (
        422,
        "invalid_discount",
        "ends_at",
    )
    assert error(admin.patch(f"{API}/{body['id']}", json={"code": None}))[0] == 422
    assert error(admin.patch(f"{API}/{body['id']}", json={"min_subtotal_cents": None}))[0] == 422
    db.execute(text("UPDATE discounts SET redemption_count = 4 WHERE id = :id"), {"id": body["id"]})
    assert error(admin.patch(f"{API}/{body['id']}", json={"max_redemptions": 3})) == (
        422,
        "invalid_discount",
        "max_redemptions",
    )
    assert admin.patch(f"{API}/{body['id']}", json={"max_redemptions": 4}).status_code == 200


def test_update_code_conflict_and_own_code_recased(admin: TestClient) -> None:
    create(admin, code="TAKEN")
    mine = create(admin, code="MINE")
    assert error(admin.patch(f"{API}/{mine['id']}", json={"code": "taken"})) == (409, "discount_code_taken", None)
    assert admin.patch(f"{API}/{mine['id']}", json={"code": "mine"}).json()["code"] == "mine"


def test_update_without_changes_writes_no_audit(admin: TestClient, db: Session) -> None:
    body = create(admin, code="SAME")
    assert admin.patch(f"{API}/{body['id']}", json={"percent_off": 15}).status_code == 200
    assert audit_rows(db, "discount.updated") == []


def test_update_404(admin: TestClient) -> None:
    assert error(admin.patch(f"{API}/999999", json={"percent_off": 5})) == (404, "discount_not_found", None)


# ---------------------------------------------------------------- scope, deactivate, delete


def test_set_products_replaces_the_scope(admin: TestClient, db: Session) -> None:
    p1, _ = make_product(db)
    p2, _ = make_product(db)
    body = create(admin, code="SCOPE", product_ids=[p1])
    out = admin.put(f"{API}/{body['id']}/products", json={"product_ids": [p2, p1]}).json()
    assert out["product_ids"] == sorted([p1, p2])
    out = admin.put(f"{API}/{body['id']}/products", json={"product_ids": []}).json()
    assert out["product_ids"] == []
    audits = audit_rows(db, "discount.products_set")
    assert [a.after["product_ids"] for a in audits] == [sorted([p1, p2]), []]
    res = admin.put(f"{API}/{body['id']}/products", json={"product_ids": [999_999_999]})
    assert error(res) == (422, "product_not_found", "product_ids")
    assert error(admin.put(f"{API}/999999/products", json={"product_ids": []}))[0] == 404


def test_scope_change_applies_to_the_next_evaluation(admin: TestClient, db: Session) -> None:
    p1, _ = make_product(db)
    p2, _ = make_product(db)
    body = create(admin, code="SCOPED", product_ids=[p2])
    line = PricedLine(
        price_id=1, product_id=p1, product_name="A", price_kind="one_time", unit_amount_cents=1000, quantity=1
    )
    with pytest.raises(AppError) as exc:
        discounts_service.evaluate_discount(db, code="SCOPED", user_id=None, lines=[line], now=NOW)
    assert exc.value.code == "discount_not_applicable"
    admin.put(f"{API}/{body['id']}/products", json={"product_ids": []})
    result = discounts_service.evaluate_discount(db, code="SCOPED", user_id=None, lines=[line], now=NOW)
    assert result.line_discounts == [150]


def test_deactivate_is_idempotent(admin: TestClient, db: Session) -> None:
    body = create(admin, code="STOP")
    first = admin.post(f"{API}/{body['id']}/deactivate")
    assert first.status_code == 200 and first.json()["active"] is False
    again = admin.post(f"{API}/{body['id']}/deactivate")
    assert again.status_code == 200 and again.json()["active"] is False
    assert len(audit_rows(db, "discount.deactivated")) == 1
    assert error(admin.post(f"{API}/999999/deactivate"))[0] == 404


def test_delete_unused_discount(admin: TestClient, db: Session) -> None:
    body = create(admin, code="BYE")
    res = admin.delete(f"{API}/{body['id']}")
    assert res.status_code == 204 and res.content == b""
    assert db.execute(text("SELECT count(*) FROM discounts")).scalar_one() == 0
    (audit,) = audit_rows(db, "discount.deleted")
    assert audit.before["code"] == "BYE"
    assert error(admin.delete(f"{API}/{body['id']}"))[0] == 404


def test_delete_used_discount_is_409(admin: TestClient, db: Session) -> None:
    body = create(admin, code="USED")
    make_order(db, make_user(db), discount_id=body["id"])
    assert error(admin.delete(f"{API}/{body['id']}")) == (409, "discount_in_use", None)
    assert discount_row(db, body["id"]).code == "USED"


# ---------------------------------------------------------------- redemptions


def test_redemptions_list(admin: TestClient, db: Session) -> None:
    discount_id = make_discount(db, code="WHO")
    buyers = [make_user(db, email=f"buyer{i}@example.com") for i in range(3)]
    orders = []
    for b in buyers:
        order_id = make_order(db, b, discount_id=discount_id)
        orders.append(order_id)
        assert discounts_service.record_redemption(db, discount_id=discount_id, user_id=b, order_id=order_id)
    page = admin.get(f"{API}/{discount_id}/redemptions", params={"limit": 2}).json()
    assert [r["user_email"] for r in page["items"]] == ["buyer2@example.com", "buyer1@example.com"]
    assert page["items"][0]["order_id"] == orders[2] and page["items"][0]["order_number"].startswith("SF-")
    rest = admin.get(f"{API}/{discount_id}/redemptions", params={"after": page["next_cursor"]}).json()
    assert [r["user_id"] for r in rest["items"]] == [buyers[0]] and rest["next_cursor"] is None
    assert admin.get(f"{API}/{discount_id}").json()["redemption_count"] == 3
    assert error(admin.get(f"{API}/999999/redemptions"))[0] == 404


# ---------------------------------------------------------------- contract


def test_openapi_operation_ids_tags_and_models(client: TestClient) -> None:
    paths = client.get("/api/v1/openapi.json").json()["paths"]
    ops = {
        (m.upper(), p): op
        for p, item in paths.items()
        if p.startswith("/api/v1/admin/discounts")
        for m, op in item.items()
    }
    assert {k: v["operationId"] for k, v in ops.items()} == {
        ("GET", "/api/v1/admin/discounts"): "listDiscounts",
        ("POST", "/api/v1/admin/discounts"): "createDiscount",
        ("GET", "/api/v1/admin/discounts/{discount_id}"): "getDiscount",
        ("PATCH", "/api/v1/admin/discounts/{discount_id}"): "updateDiscount",
        ("DELETE", "/api/v1/admin/discounts/{discount_id}"): "deleteDiscount",
        ("PUT", "/api/v1/admin/discounts/{discount_id}/products"): "setDiscountProducts",
        ("POST", "/api/v1/admin/discounts/{discount_id}/deactivate"): "deactivateDiscount",
        ("GET", "/api/v1/admin/discounts/{discount_id}/redemptions"): "listDiscountRedemptions",
    }
    assert all(op["tags"] == ["admin"] for op in ops.values())
    created = ops[("POST", "/api/v1/admin/discounts")]["responses"]["201"]["content"]["application/json"]["schema"]
    assert created["$ref"].endswith("/DiscountOut")
