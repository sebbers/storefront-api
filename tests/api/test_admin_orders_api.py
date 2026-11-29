"""GET /admin/orders (search, filters, sort, keyset) and GET /admin/orders/{id} (detail and
timeline), through the HTTP layer and the real checkout + webhook flow."""

from collections.abc import Iterator
from datetime import timedelta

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
    order_row,
    provider_override,
    run_jobs,
    send_webhook,
)
from tests.factories.ops import T0, login_admin, make_order, make_payment, make_refund, make_webhook_event

API = "/api/v1/admin"


@pytest.fixture
def fake() -> FakeProvider:
    return make_fake()


@pytest.fixture
def shop(client: TestClient, fake: FakeProvider) -> Iterator[TestClient]:
    with provider_override(client, fake) as c:
        yield c


def test_list_search_and_paginate(client: TestClient, db: Session) -> None:
    user = make_user(db, email="hilda.search@orders-api.test", name="Hilda Search")
    other = make_user(db, email="other@orders-api.test", name="Other Person")
    ids = [make_order(db, user, created_at=T0 + timedelta(minutes=i), total_cents=100 * (i + 1)) for i in range(3)]
    make_order(db, other)
    login_admin(client, db)

    res = client.get(f"{API}/orders", params={"q": "hilda", "limit": 2})
    assert res.status_code == 200, res.text
    body = res.json()
    assert [o["id"] for o in body["items"]] == [ids[2], ids[1]]
    first = body["items"][0]
    assert first["customer"] == {"id": user, "email": "hilda.search@orders-api.test", "name": "Hilda Search"}
    assert (first["total_cents"], first["currency"], first["status"], first["kind"]) == (300, "USD", "paid", "checkout")
    assert first["item_count"] == 1 and first["paid_at"] is not None
    assert body["next_cursor"]

    res = client.get(f"{API}/orders", params={"q": "hilda", "limit": 2, "after": body["next_cursor"]})
    assert [o["id"] for o in res.json()["items"]] == [ids[0]]
    assert res.json()["next_cursor"] is None


def test_list_sort_total_ascending_and_filters(client: TestClient, db: Session) -> None:
    user = make_user(db)
    big = make_order(db, user, total_cents=9000)
    small = make_order(db, user, total_cents=100, status="pending")
    login_admin(client, db)
    res = client.get(f"{API}/orders", params={"customer_id": user, "sort": "total", "direction": "asc"})
    assert [o["id"] for o in res.json()["items"]] == [small, big]
    res = client.get(f"{API}/orders", params={"customer_id": user, "status": "pending"})
    assert [o["id"] for o in res.json()["items"]] == [small]
    res = client.get(
        f"{API}/orders",
        params={"customer_id": user, "from": (T0 - timedelta(days=1)).isoformat(), "to": T0.isoformat()},
    )
    assert res.json()["items"] == []


@pytest.mark.parametrize(
    ("params", "status", "code"),
    [
        ({"status": "shipped"}, 422, "invalid_request"),
        ({"sort": "name"}, 422, "invalid_request"),
        ({"direction": "up"}, 422, "invalid_request"),
        ({"limit": 0}, 422, "invalid_request"),
        ({"limit": 101}, 422, "invalid_request"),
        ({"from": "yesterday"}, 422, "invalid_request"),
        ({"q": "x" * 201}, 422, "invalid_request"),
        ({"sort": "relevance"}, 400, "relevance_needs_query"),
        ({"after": "!!!"}, 400, "invalid_cursor"),
    ],
)
def test_list_rejects_bad_parameters(client: TestClient, db: Session, params: dict, status: int, code: str) -> None:
    login_admin(client, db)
    res = client.get(f"{API}/orders", params=params)
    assert res.status_code == status, res.text
    assert res.json()["error"]["code"] == code


def test_cursor_for_one_direction_is_rejected_by_the_other(client: TestClient, db: Session) -> None:
    user = make_user(db)
    for _ in range(3):
        make_order(db, user)
    login_admin(client, db)
    cursor = client.get(f"{API}/orders", params={"customer_id": user, "limit": 1}).json()["next_cursor"]
    res = client.get(f"{API}/orders", params={"customer_id": user, "direction": "asc", "after": cursor})
    assert res.status_code == 400 and res.json()["error"]["code"] == "invalid_cursor"


def test_detail_after_checkout_and_webhook(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    buyer = make_user(db, email="buyer@orders-api.test", name="Bea Buyer")
    product, price = make_product(db, license=True, amount_cents=4900, name="Keyed Tool")
    (key,) = add_keys(db, product, 1)
    login(shop, db, buyer)
    add_to_cart(shop, price)
    number = checkout(shop)["order_number"]
    assert send_webhook(shop, fake, "payment_intent.succeeded", intent_object(db, number)).status_code == 200
    run_jobs(db, kinds={"process_webhook"})
    order = order_row(db, number)
    payment_id = db.execute(text("SELECT id FROM payments WHERE order_id = :o"), {"o": order.id}).scalar_one()
    make_refund(db, payment_id, amount_cents=1000, created_at=T0 + timedelta(days=365))
    login_admin(shop, db)

    res = shop.get(f"{API}/orders/{order.id}")
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["number"] == number and d["status"] == "paid"
    assert d["customer"]["email"] == "buyer@orders-api.test"
    assert d["billing_address"]["city"] == "Springfield"
    (item,) = d["items"]
    assert (item["product_name"], item["unit_amount_cents"], item["quantity"]) == ("Keyed Tool", 4900, 1)
    (payment,) = d["payments"]
    assert payment["status"] == "succeeded" and payment["amount_cents"] == d["total_cents"]
    (refund,) = d["refunds"]
    assert refund["amount_cents"] == 1000 and refund["payment_id"] == payment["id"]
    (lk,) = d["license_keys"]
    assert lk["key"] == key and lk["order_item_id"] == item["id"] and lk["revoked_at"] is None

    timeline = d["timeline"]
    actions = [(e["source"], e["action"]) for e in timeline]
    assert actions[0] == ("order", "order.created")
    assert ("payment", "payment.created") in actions
    assert ("webhook", "payment_intent.succeeded") in actions
    assert ("audit", "payment.succeeded") in actions
    assert ("audit", "order.paid") in actions
    assert actions[-1] == ("refund", "refund.created")  # dated a year later
    assert [e["at"] for e in timeline] == sorted(e["at"] for e in timeline)
    paid = next(e for e in timeline if e["action"] == "order.paid")
    assert paid["detail"]["after"]["status"] == "paid" and paid["entity_id"] == order.id
    hook = next(e for e in timeline if e["source"] == "webhook")
    assert hook["detail"]["object_id"] == payment["provider_payment_id"] and hook["detail"]["processed_at"]


def test_detail_timeline_excludes_other_orders(client: TestClient, db: Session) -> None:
    from app import audit

    user = make_user(db)
    mine = make_order(db, user)
    theirs = make_order(db, user)
    _, intent = make_payment(db, mine)
    other_payment, other_intent = make_payment(db, theirs)
    audit.record(db, action="order.note", entity_type="order", entity_id=theirs)
    audit.record(db, action="payment.note", entity_type="payment", entity_id=other_payment)
    audit.record(db, action="order.mine", entity_type="order", entity_id=mine)
    db.execute(
        text(
            "INSERT INTO webhook_events (provider, event_id, type, payload) VALUES"
            " ('stripe', 'evt_mine', 'payment_intent.processing', CAST(:a AS jsonb)),"
            " ('stripe', 'evt_theirs', 'payment_intent.processing', CAST(:b AS jsonb))"
        ),
        {
            "a": f'{{"data": {{"object": {{"id": "{intent}"}}}}}}',
            "b": f'{{"data": {{"object": {{"id": "{other_intent}"}}}}}}',
        },
    )
    login_admin(client, db)
    actions = [e["action"] for e in client.get(f"{API}/orders/{mine}").json()["timeline"]]
    assert "order.mine" in actions and "payment_intent.processing" in actions
    assert "order.note" not in actions and "payment.note" not in actions
    assert actions.count("payment_intent.processing") == 1


def test_detail_timeline_includes_provider_refund_webhooks(client: TestClient, db: Session) -> None:
    """refund.* events carry the refund's re_... id and charge.refunded the charge's ch_... id,
    not the PaymentIntent id; both belong on the timeline where admins debug a refund."""
    from app import audit

    user = make_user(db)
    order = make_order(db, user, status="partially_refunded")
    payment, _ = make_payment(db, order)
    make_refund(db, payment, amount_cents=500, status="failed", provider_refund_id="re_timeline_1")
    audit.record(
        db,
        action="payment.refund_reported",
        entity_type="payment",
        entity_id=payment,
        after={"amount_refunded_cents": 500, "charge_id": "ch_timeline_1"},
    )
    updated = make_webhook_event(
        db, type="refund.updated", object_id="re_timeline_1", received_at=T0 + timedelta(minutes=2)
    )
    failed = make_webhook_event(
        db, type="refund.failed", object_id="re_timeline_1", received_at=T0 + timedelta(minutes=3)
    )
    charge = make_webhook_event(
        db, type="charge.refunded", object_id="ch_timeline_1", received_at=T0 + timedelta(minutes=1)
    )
    make_webhook_event(db, type="refund.updated", object_id="re_someone_else")
    login_admin(client, db)

    timeline = client.get(f"{API}/orders/{order}").json()["timeline"]
    hooks = [(e["entity_id"], e["action"], e["detail"]["object_id"]) for e in timeline if e["source"] == "webhook"]
    assert hooks == [
        (charge, "charge.refunded", "ch_timeline_1"),
        (updated, "refund.updated", "re_timeline_1"),
        (failed, "refund.failed", "re_timeline_1"),
    ]


def test_timeline_object_ids_skips_refunds_without_a_provider_id() -> None:
    from app.services.admin_ops import timeline_object_ids

    payments = [{"provider_payment_id": "pi_1"}]
    refunds = [{"provider_refund_id": None}, {"provider_refund_id": "re_1"}]
    audit_rows = [
        {"action": "payment.refund_reported", "after": {"charge_id": "ch_1"}},
        {"action": "payment.refund_reported", "after": {"charge_id": "ch_1"}},
        {"action": "order.paid", "after": {"charge_id": "ch_ignored"}},
        {"action": "payment.refund_reported", "after": None},
    ]
    assert timeline_object_ids(payments, refunds, audit_rows) == ["pi_1", "re_1", "ch_1"]


def test_detail_404(client: TestClient, db: Session) -> None:
    login_admin(client, db)
    res = client.get(f"{API}/orders/999999999")
    assert res.status_code == 404 and res.json()["error"]["code"] == "order_not_found"
