"""POST /account/redeem and the admin redeem-code routes (batches, list, CSV export)."""

import csv
import io
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import events, ratelimit
from tests.factories import login, make_product, make_user
from tests.factories.commerce import add_keys, emails
from tests.factories.promotions import audit_rows, idem_key, login_admin, make_redeem_code

REDEEM = "/api/v1/account/redeem"
ADMIN = "/api/v1/admin/redeem-codes"


@pytest.fixture(autouse=True)
def _fresh_rate_limits() -> Iterator[None]:
    ratelimit.reset()
    yield
    ratelimit.reset()


def redeem(client: TestClient, code: str, key: str | None = None) -> Any:
    return client.post(REDEEM, json={"code": code}, headers={"Idempotency-Key": key or idem_key()})


def error(res: Any) -> tuple[int, str, str | None]:
    e = res.json()["error"]
    return res.status_code, e["code"], e["field"]


def code_row(db: Session, code: str) -> Any:
    return db.execute(text("SELECT * FROM redeem_codes WHERE code = :c"), {"c": code}).one()


# ---------------------------------------------------------------- redeem


def test_redeem_creates_a_paid_zero_order_and_delivers_the_key(client: TestClient, db: Session) -> None:
    buyer = make_user(db)
    login(client, db, buyer)
    product, price = make_product(db, name="Pro Tool", license=True, amount_cents=9900)
    db.execute(text("UPDATE products SET download_url = 'https://dl.example.com/pro' WHERE id = :p"), {"p": product})
    (key,) = add_keys(db, product, 1)
    code = make_redeem_code(db, price)

    res = redeem(client, code.lower().replace("-", " "))
    assert res.status_code == 201, res.text
    body = res.json()
    assert body["code"] == code and body["order_status"] == "paid"
    assert (body["product_id"], body["price_id"], body["product_name"], body["price_kind"]) == (
        product,
        price,
        "Pro Tool",
        "one_time",
    )
    assert "Idempotent-Replayed" not in res.headers

    order = db.execute(text("SELECT * FROM orders WHERE number = :n"), {"n": body["order_number"]}).one()
    assert (order.user_id, order.kind, order.status) == (buyer, "redemption", "paid")
    assert (order.subtotal_cents, order.discount_cents, order.tax_cents, order.total_cents) == (0, 0, 0, 0)
    assert order.paid_at is not None and order.discount_id is None and order.cart_id is None
    (item,) = db.execute(text("SELECT * FROM order_items WHERE order_id = :o"), {"o": order.id}).all()
    assert (item.product_id, item.price_id, item.product_name, item.price_kind) == (
        product,
        price,
        "Pro Tool",
        "one_time",
    )
    assert (item.unit_amount_cents, item.quantity, item.line_total_cents) == (0, 1, 0)
    assert item.delivers_license_key is True and item.download_url == "https://dl.example.com/pro"
    assigned = db.execute(text("SELECT key FROM license_keys WHERE order_item_id = :i"), {"i": item.id}).scalars()
    assert list(assigned) == [key]

    row = code_row(db, code)
    assert (row.redeemed_by, row.order_id) == (buyer, order.id) and row.redeemed_at is not None
    assert len(emails(db, "receipt")) == 1
    (audit,) = audit_rows(db, "redeem_code.redeemed")
    assert audit.entity_id == row.id and audit.actor_id == buyer and audit.after["order_id"] == order.id

    detail = client.get(f"/api/v1/account/orders/{body['order_number']}")
    assert detail.status_code == 200
    assert key in str(detail.json())


def test_redeem_recurring_price_emits_order_paid_for_the_subscription(
    client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[str, Any]] = []
    monkeypatch.setitem(
        events._subscribers, "order.paid", [*events.subscribers("order.paid"), lambda s, **kw: seen.append(kw)]
    )
    buyer = make_user(db)
    login(client, db, buyer)
    _, price = make_product(db, kind="recurring", interval="month", amount_cents=1500)
    body = redeem(client, make_redeem_code(db, price)).json()
    order_id = db.execute(text("SELECT id FROM orders WHERE number = :n"), {"n": body["order_number"]}).scalar_one()
    assert body["price_kind"] == "recurring"
    assert seen == [{"order_id": order_id, "user_id": buyer}]


def test_retry_with_the_same_key_replays(client: TestClient, db: Session) -> None:
    login(client, db, make_user(db))
    _, price = make_product(db)
    code = make_redeem_code(db, price)
    key = idem_key()
    first = redeem(client, code, key)
    second = redeem(client, code, key)
    assert first.status_code == second.status_code == 201
    assert second.json() == first.json() and second.headers["Idempotent-Replayed"] == "true"
    assert db.execute(text("SELECT count(*) FROM orders WHERE kind = 'redemption'")).scalar_one() == 1
    # The same key for a different code is a client bug.
    other = make_redeem_code(db, price)
    assert error(redeem(client, other, key)) == (422, "idempotency_key_reused", None)


def test_already_redeemed_code_is_409(client: TestClient, db: Session) -> None:
    _, price = make_product(db)
    code = make_redeem_code(db, price)
    login(client, db, make_user(db))
    assert redeem(client, code).status_code == 201
    assert error(redeem(client, code)) == (409, "code_already_redeemed", "code")  # same user, new key
    login(client, db, make_user(db))
    assert error(redeem(client, code)) == (409, "code_already_redeemed", "code")
    assert db.execute(text("SELECT count(*) FROM orders")).scalar_one() == 1


@pytest.mark.parametrize("code", ["ABCD-EFGH-JKMN-PQRS", "too-short", "ABCD-EFGH-JKMN-PQR!"])
def test_unknown_code_is_404(client: TestClient, db: Session, code: str) -> None:
    login(client, db, make_user(db))
    assert error(redeem(client, code)) == (404, "code_not_found", "code")
    assert db.execute(text("SELECT count(*) FROM idempotency_keys")).scalar_one() == 0  # the key is free again


def test_already_subscribed_leaves_the_code_unused(client: TestClient, db: Session) -> None:
    buyer = make_user(db)
    login(client, db, buyer)
    product, price = make_product(db, kind="recurring", interval="month")
    now = datetime.now(UTC)
    db.execute(
        text(
            "INSERT INTO subscriptions (user_id, product_id, price_id, status, current_period_start,"
            " current_period_end, anchor_day) VALUES (:u, :p, :pr, 'active', :s, :e, 1)"
        ),
        {"u": buyer, "p": product, "pr": price, "s": now, "e": now + timedelta(days=30)},
    )
    code = make_redeem_code(db, price)
    assert error(redeem(client, code)) == (409, "already_subscribed", "code")
    row = code_row(db, code)
    assert row.redeemed_at is None and row.redeemed_by is None and row.order_id is None
    assert db.execute(text("SELECT count(*) FROM orders")).scalar_one() == 0


def test_redeem_requires_login_key_and_body(client: TestClient, db: Session) -> None:
    assert client.post(REDEEM, json={"code": "X"}, headers={"Idempotency-Key": idem_key()}).status_code == 401
    login(client, db, make_user(db))
    assert error(client.post(REDEEM, json={"code": "X"}))[:2] == (400, "idempotency_key_required")
    assert client.post(REDEEM, json={}, headers={"Idempotency-Key": idem_key()}).status_code == 422
    assert client.post(REDEEM, json={"code": "x" * 65}, headers={"Idempotency-Key": idem_key()}).status_code == 422


def test_redeem_is_rate_limited(client: TestClient, db: Session) -> None:
    login(client, db, make_user(db))
    statuses = [redeem(client, "ABCD-EFGH-JKMN-PQRS").status_code for _ in range(11)]
    assert statuses[:10] == [404] * 10 and statuses[10] == 429


# ---------------------------------------------------------------- admin: batches


def test_admin_routes_require_admin(client: TestClient, db: Session) -> None:
    calls = [("POST", f"{ADMIN}/batches"), ("GET", ADMIN), ("GET", f"{ADMIN}/export?batch=x")]
    for method, path in calls:
        assert client.request(method, path, json={}).status_code == 401
    login(client, db, make_user(db))
    for method, path in calls:
        assert client.request(method, path, json={}).status_code == 403


def test_create_batch(client: TestClient, db: Session) -> None:
    login_admin(client, db)
    _, price = make_product(db, name="Gift")
    res = client.post(f"{ADMIN}/batches", json={"price_id": price, "count": 250, "batch": " reseller-a "})
    assert res.status_code == 201, res.text
    body = res.json()
    assert (body["batch"], body["price_id"], body["product_name"], body["count"]) == ("reseller-a", price, "Gift", 250)
    assert len(set(body["codes"])) == 250
    stored = db.execute(text("SELECT code FROM redeem_codes WHERE batch = 'reseller-a'")).scalars().all()
    assert sorted(stored) == sorted(body["codes"])
    (audit,) = audit_rows(db, "redeem_codes.batch_created")
    assert audit.after == {"batch": "reseller-a", "price_id": price, "count": 250}
    assert "codes" not in audit.after  # the codes themselves never go in the log


def test_batch_of_the_maximum_size(client: TestClient, db: Session) -> None:
    login_admin(client, db)
    _, price = make_product(db)
    res = client.post(f"{ADMIN}/batches", json={"price_id": price, "count": 10_000, "batch": "big"})
    assert res.status_code == 201 and res.json()["count"] == 10_000
    assert db.execute(text("SELECT count(DISTINCT code) FROM redeem_codes")).scalar_one() == 10_000


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"count": 0}, "count"),
        ({"count": 10_001}, "count"),
        ({"count": 1.5}, "count"),
        ({"batch": "   "}, "batch"),
        ({"batch": "x" * 101}, "batch"),
    ],
)
def test_batch_validation(client: TestClient, db: Session, body: dict[str, Any], field: str) -> None:
    login_admin(client, db)
    _, price = make_product(db)
    res = client.post(f"{ADMIN}/batches", json={"price_id": price, "count": 5, "batch": "b", **body})
    assert error(res) == (422, "invalid_request", field)


def test_batch_needs_an_available_price(client: TestClient, db: Session) -> None:
    login_admin(client, db)
    _, archived = make_product(db, status="archived")
    _, inactive = make_product(db)
    db.execute(text("UPDATE prices SET active = false WHERE id = :p"), {"p": inactive})
    for price_id in (999_999_999, archived, inactive):
        res = client.post(f"{ADMIN}/batches", json={"price_id": price_id, "count": 1, "batch": "b"})
        assert error(res) == (422, "price_not_available", "price_id")


def test_batch_label_holds_one_price(client: TestClient, db: Session) -> None:
    login_admin(client, db)
    _, price_a = make_product(db)
    _, price_b = make_product(db)
    assert client.post(f"{ADMIN}/batches", json={"price_id": price_a, "count": 2, "batch": "promo"}).status_code == 201
    assert client.post(f"{ADMIN}/batches", json={"price_id": price_a, "count": 3, "batch": "promo"}).status_code == 201
    res = client.post(f"{ADMIN}/batches", json={"price_id": price_b, "count": 1, "batch": "promo"})
    assert error(res) == (409, "batch_price_mismatch", "batch")
    assert db.execute(text("SELECT count(*) FROM redeem_codes WHERE batch = 'promo'")).scalar_one() == 5


# ---------------------------------------------------------------- admin: list and export


def redeemed_setup(client: TestClient, db: Session) -> tuple[list[str], str, int]:
    _, price = make_product(db, name="Thing")
    codes = [make_redeem_code(db, price, batch="june") for _ in range(4)]
    make_redeem_code(db, price, batch="july")
    buyer = make_user(db, email="winner@example.com")
    login(client, db, buyer)
    order_number = redeem(client, codes[1]).json()["order_number"]
    login_admin(client, db)
    return codes, order_number, buyer


def test_list_codes_filters_and_paginates(client: TestClient, db: Session) -> None:
    codes, order_number, buyer = redeemed_setup(client, db)
    page = client.get(ADMIN, params={"batch": "june", "limit": 3}).json()
    assert [c["code"] for c in page["items"]] == [codes[3], codes[2], codes[1]]
    rest = client.get(ADMIN, params={"batch": "june", "limit": 3, "after": page["next_cursor"]}).json()
    assert [c["code"] for c in rest["items"]] == [codes[0]] and rest["next_cursor"] is None

    (redeemed,) = client.get(ADMIN, params={"redeemed": "true"}).json()["items"]
    assert redeemed["code"] == codes[1] and redeemed["redeemed"] is True
    assert (redeemed["redeemed_by"], redeemed["redeemed_by_email"], redeemed["order_number"]) == (
        buyer,
        "winner@example.com",
        order_number,
    )
    available = client.get(ADMIN, params={"batch": "june", "redeemed": "false"}).json()["items"]
    assert {c["code"] for c in available} == {codes[0], codes[2], codes[3]}
    assert all(c["redeemed_at"] is None and c["product_name"] == "Thing" for c in available)
    assert len(client.get(ADMIN).json()["items"]) == 5


def test_export_csv(client: TestClient, db: Session) -> None:
    codes, order_number, _ = redeemed_setup(client, db)
    res = client.get(f"{ADMIN}/export", params={"batch": "june"})
    assert res.status_code == 200
    assert res.headers["content-type"].startswith("text/csv")
    assert 'filename="redeem-codes-june.csv"' in res.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(res.text)))
    assert [r["code"] for r in rows] == codes
    assert [r["status"] for r in rows] == ["available", "redeemed", "available", "available"]
    assert rows[1]["redeemed_by_email"] == "winner@example.com" and rows[1]["order_number"] == order_number
    assert rows[0]["redeemed_at"] == "" and rows[0]["product_name"] == "Thing"
    (audit,) = audit_rows(db, "redeem_codes.exported")
    assert audit.after == {"batch": "june", "count": 4}
    assert error(client.get(f"{ADMIN}/export", params={"batch": "nope"})) == (404, "batch_not_found", None)
    assert client.get(f"{ADMIN}/export").status_code == 422


def test_openapi_contract(client: TestClient) -> None:
    paths = client.get("/api/v1/openapi.json").json()["paths"]
    redeem_op = paths[REDEEM]["post"]
    assert (redeem_op["operationId"], redeem_op["tags"]) == ("redeemCode", ["account"])
    assert any(p["name"] == "Idempotency-Key" for p in redeem_op["parameters"])
    assert redeem_op["responses"]["201"]["content"]["application/json"]["schema"]["$ref"].endswith("/RedeemOut")
    ops = {(m.upper(), p): op for p, item in paths.items() if p.startswith(ADMIN) for m, op in item.items()}
    assert {k: v["operationId"] for k, v in ops.items()} == {
        ("POST", f"{ADMIN}/batches"): "createRedeemCodeBatch",
        ("GET", ADMIN): "listRedeemCodes",
        ("GET", f"{ADMIN}/export"): "exportRedeemCodes",
    }
    assert all(op["tags"] == ["admin"] for op in ops.values())
    assert "text/csv" in ops[("GET", f"{ADMIN}/export")]["responses"]["200"]["content"]
