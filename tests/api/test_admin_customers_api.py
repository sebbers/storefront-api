"""Admin customers: list + search, detail, revoke sessions, grant a product."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.sessions import SESSION_COOKIE, create_session
from tests.factories import make_product, make_user
from tests.factories.commerce import add_keys, emails
from tests.factories.ops import audit_rows, login_admin, make_order

API = "/api/v1/admin"


def make_subscription(db: Session, user_id: int, product_id: int, price_id: int, *, status: str = "active") -> int:
    now = datetime.now(UTC)
    return int(
        db.execute(
            text(
                """
                INSERT INTO subscriptions (user_id, product_id, price_id, status, current_period_start,
                                           current_period_end, anchor_day, ended_at)
                VALUES (:u, :p, :pr, :s, :start, :end, 1, CASE WHEN :s = 'canceled' THEN CAST(:end AS timestamptz) END)
                RETURNING id
                """
            ),
            {"u": user_id, "p": product_id, "pr": price_id, "s": status, "start": now, "end": now + timedelta(days=30)},
        ).scalar_one()
    )


def make_payment_method(db: Session, user_id: int, *, last4: str, default: bool = False, detached: bool = False) -> int:
    return int(
        db.execute(
            text(
                """
                INSERT INTO payment_methods (user_id, provider, provider_payment_method_id, brand, last4,
                                             exp_month, exp_year, is_default, detached_at)
                VALUES (:u, 'fake', :pm, 'visa', :l4, 12, 2030, :d, CASE WHEN :x THEN now() END)
                RETURNING id
                """
            ),
            {"u": user_id, "pm": f"pm_{user_id}_{last4}", "l4": last4, "d": default, "x": detached},
        ).scalar_one()
    )


# ---------------------------------------------------------------- list


def test_list_and_search(client: TestClient, db: Session) -> None:
    carol = make_user(db, email="carol@cust-api.test", name="Carol Danvers")
    make_order(db, carol, total_cents=2500)
    make_order(db, carol, total_cents=1500, status="failed")
    make_user(db, email="dave@cust-api.test", name="Dave Lister")
    login_admin(client, db)

    res = client.get(f"{API}/customers", params={"q": "carol"})
    assert res.status_code == 200, res.text
    (c,) = res.json()["items"]
    assert c == {
        "id": carol,
        "email": "carol@cust-api.test",
        "name": "Carol Danvers",
        "role": "customer",
        "email_verified": True,
        "created_at": c["created_at"],
        "orders_count": 2,
        "total_spent_cents": 2500,
        "currency": "USD",
    }
    res = client.get(f"{API}/customers", params={"q": "cust-api.test", "limit": 1})
    body = res.json()
    assert len(body["items"]) == 1 and body["next_cursor"]
    rest = client.get(f"{API}/customers", params={"q": "cust-api.test", "after": body["next_cursor"]}).json()
    assert {x["id"] for x in body["items"] + rest["items"]} >= {carol}
    assert len(body["items"] + rest["items"]) == 2


def test_list_rejects_bad_cursor(client: TestClient, db: Session) -> None:
    login_admin(client, db)
    res = client.get(f"{API}/customers", params={"after": "garbage"})
    assert res.status_code == 400 and res.json()["error"]["code"] == "invalid_cursor"


# ---------------------------------------------------------------- detail


def test_detail(client: TestClient, db: Session) -> None:
    user = make_user(db, email="erin@cust-api.test", name="Erin Detail")
    product, price = make_product(db, kind="recurring", interval="month", name="Pro Plan")
    sub = make_subscription(db, user, product, price)
    order_ids = [make_order(db, user) for _ in range(22)]
    now = datetime.now(UTC)
    create_session(db, user, now=now, ip="203.0.113.9", user_agent="Firefox")
    create_session(db, user, now=now - timedelta(days=31))  # expired
    create_session(db, user, now=now)
    db.execute(text("UPDATE sessions SET revoked_at = now() WHERE id = (SELECT max(id) FROM sessions)"))
    default_pm = make_payment_method(db, user, last4="4242", default=True)
    make_payment_method(db, user, last4="0000", detached=True)
    other_pm = make_payment_method(db, user, last4="1111")
    login_admin(client, db)

    res = client.get(f"{API}/customers/{user}")
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["email"] == "erin@cust-api.test" and d["orders_count"] == 22
    assert len(d["recent_orders"]) == 20
    assert [o["id"] for o in d["recent_orders"]] == sorted(order_ids, reverse=True)[:20]
    (s,) = d["subscriptions"]
    assert (s["id"], s["product_name"], s["status"]) == (sub, "Pro Plan", "active")
    (session,) = d["active_sessions"]
    assert session["ip"] == "203.0.113.9" and session["user_agent"] == "Firefox"
    assert [m["id"] for m in d["payment_methods"]] == [default_pm, other_pm]
    assert d["payment_methods"][0]["last4"] == "4242" and d["payment_methods"][0]["is_default"] is True


def test_detail_404(client: TestClient, db: Session) -> None:
    login_admin(client, db)
    res = client.get(f"{API}/customers/999999999")
    assert res.status_code == 404 and res.json()["error"]["code"] == "customer_not_found"


# ---------------------------------------------------------------- revoke sessions


def test_revoke_sessions_signs_the_customer_out_everywhere(client: TestClient, db: Session) -> None:
    user = make_user(db)
    now = datetime.now(UTC)
    tokens = [create_session(db, user, now=now) for _ in range(3)]
    admin = login_admin(client, db)

    res = client.post(f"{API}/customers/{user}/sessions/revoke")
    assert res.status_code == 200, res.text
    assert res.json() == {"revoked": 3}
    live = db.execute(
        text("SELECT count(*) FROM sessions WHERE user_id = :u AND revoked_at IS NULL"), {"u": user}
    ).scalar_one()
    assert live == 0
    (row,) = audit_rows(db, "customer.sessions_revoked")
    assert (row.actor_id, row.entity_type, row.entity_id, row.after) == (admin, "user", user, {"revoked": 3})

    # The revoked cookie no longer works.
    admin_cookie = client.cookies.get(SESSION_COOKIE)
    client.cookies.set(SESSION_COOKIE, tokens[0])
    assert client.get("/api/v1/auth/me").status_code == 401
    client.cookies.set(SESSION_COOKIE, admin_cookie or "")

    again = client.post(f"{API}/customers/{user}/sessions/revoke")
    assert again.json() == {"revoked": 0}


def test_revoke_sessions_404(client: TestClient, db: Session) -> None:
    login_admin(client, db)
    res = client.post(f"{API}/customers/999999999/sessions/revoke")
    assert res.status_code == 404
    assert audit_rows(db, "customer.sessions_revoked") == []


# ---------------------------------------------------------------- grant


def test_grant_creates_a_paid_zero_redemption_order_and_delivers(client: TestClient, db: Session) -> None:
    user = make_user(db, email="frank@cust-api.test")
    product, price = make_product(db, license=True, amount_cents=9900, name="Granted Tool")
    db.execute(text("UPDATE products SET download_url = 'https://dl.example.com/tool' WHERE id = :p"), {"p": product})
    (key,) = add_keys(db, product, 1)
    admin = login_admin(client, db)

    res = client.post(f"{API}/customers/{user}/grant", json={"price_id": price})
    assert res.status_code == 201, res.text
    d = res.json()
    assert (d["kind"], d["status"], d["total_cents"], d["subtotal_cents"]) == ("redemption", "paid", 0, 0)
    assert d["customer"]["id"] == user and d["paid_at"] is not None
    (item,) = d["items"]
    assert item["product_id"] == product and item["price_id"] == price
    assert item["product_name"] == "Granted Tool" and item["price_kind"] == "one_time"
    assert (item["unit_amount_cents"], item["quantity"], item["line_total_cents"]) == (0, 1, 0)
    assert item["delivers_license_key"] is True and item["download_url"] == "https://dl.example.com/tool"
    assert [k["key"] for k in d["license_keys"]] == [key]
    assert d["payments"] == []

    (grant,) = audit_rows(db, "customer.grant")
    assert (grant.actor_id, grant.entity_type, grant.entity_id) == (admin, "order", d["id"])
    assert grant.after["price_id"] == price and grant.after["user_id"] == user
    assert [e.entity_id for e in audit_rows(db, "order.paid")] == [d["id"]]
    assert [e["action"] for e in d["timeline"] if e["source"] == "audit"] == ["customer.grant", "order.paid"]
    (receipt,) = emails(db, "receipt")
    assert receipt.payload["to"] == "frank@cust-api.test"

    # The snapshot does not follow later catalog edits (C9).
    db.execute(text("UPDATE products SET name = 'Renamed', download_url = NULL WHERE id = :p"), {"p": product})
    item = client.get(f"{API}/orders/{d['id']}").json()["items"][0]
    assert item["product_name"] == "Granted Tool" and item["download_url"] == "https://dl.example.com/tool"


def test_grant_with_an_empty_key_pool_still_pays_and_flags_shortage(client: TestClient, db: Session) -> None:
    user = make_user(db)
    _, price = make_product(db, license=True)
    login_admin(client, db)
    res = client.post(f"{API}/customers/{user}/grant", json={"price_id": price})
    assert res.status_code == 201 and res.json()["status"] == "paid"
    assert res.json()["license_keys"] == []
    shortage = db.execute(text("SELECT count(*) FROM jobs WHERE kind = 'license_key_shortage'")).scalar_one()
    assert shortage == 1


def _grant_counts(db: Session, user: int) -> tuple[int, int, int]:
    orders = db.execute(text("SELECT count(*) FROM orders WHERE user_id = :u"), {"u": user}).scalar_one()
    return orders, len(audit_rows(db, "customer.grant")), len(emails(db, "receipt"))


def test_grant_recurring_price_is_refused_while_nothing_starts_the_subscription(
    client: TestClient, db: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without an order.paid subscriber that starts the subscription, a recurring grant would
    be a paid 0 order (and a receipt) that delivers nothing, repeatable forever. (The
    subscriptions track's subscriber is removed here to keep this guard tested.)"""
    from app import events
    from app.handlers import subscriptions as subscription_handlers

    monkeypatch.setitem(
        events._subscribers,
        "order.paid",
        [f for f in events.subscribers("order.paid") if f is not subscription_handlers.start_or_renew_on_order_paid],
    )
    user = make_user(db)
    _, price = make_product(db, kind="recurring", interval="month")
    login_admin(client, db)
    res = client.post(f"{API}/customers/{user}/grant", json={"price_id": price})
    assert res.status_code == 409, res.text
    assert res.json()["error"] == {
        "code": "recurring_grant_unsupported",
        "message": res.json()["error"]["message"],
        "field": "price_id",
    }
    assert _grant_counts(db, user) == (0, 0, 0)


def test_grant_recurring_price_starts_a_subscription(client: TestClient, db: Session) -> None:
    """Seam ops <-> subscriptions: the subscriptions track's real order.paid subscriber starts
    the subscription for the granted (kind='redemption', $0, no payment) order in the same
    transaction, so the grant goes through and the customer has a live subscription."""
    user = make_user(db)
    product, price = make_product(db, kind="recurring", interval="month")
    login_admin(client, db)
    res = client.post(f"{API}/customers/{user}/grant", json={"price_id": price})
    assert res.status_code == 201, res.text
    assert res.json()["items"][0]["price_kind"] == "recurring"
    live = db.execute(
        text(
            "SELECT count(*) FROM subscriptions WHERE user_id = :u AND product_id = :p"
            " AND status IN ('trialing', 'active', 'past_due')"
        ),
        {"u": user, "p": product},
    ).scalar_one()
    assert live == 1
    sub = db.execute(
        text("SELECT status, payment_method_id FROM subscriptions WHERE user_id = :u AND product_id = :p"),
        {"u": user, "p": product},
    ).one()
    assert (sub.status, sub.payment_method_id) == ("active", None)  # a grant has no card
    # Now the live subscription blocks a second grant.
    again = client.post(f"{API}/customers/{user}/grant", json={"price_id": price})
    assert again.status_code == 409 and again.json()["error"]["code"] == "subscription_exists"


@pytest.mark.parametrize("state", ["price_deactivated", "product_archived", "product_draft"])
def test_grant_refuses_a_price_no_longer_on_sale(client: TestClient, db: Session, state: str) -> None:
    user = make_user(db)
    product, price = make_product(db, license=True)
    add_keys(db, product, 1)
    if state == "price_deactivated":
        db.execute(text("UPDATE prices SET active = false WHERE id = :p"), {"p": price})
    else:
        status = "archived" if state == "product_archived" else "draft"
        db.execute(text("UPDATE products SET status = :s WHERE id = :p"), {"s": status, "p": product})
    login_admin(client, db)
    res = client.post(f"{API}/customers/{user}/grant", json={"price_id": price})
    assert res.status_code == 409, res.text
    assert (res.json()["error"]["code"], res.json()["error"]["field"]) == ("price_inactive", "price_id")
    assert _grant_counts(db, user) == (0, 0, 0)
    assigned = db.execute(text("SELECT count(*) FROM license_keys WHERE order_item_id IS NOT NULL")).scalar_one()
    assert assigned == 0


def test_grant_refuses_a_second_live_subscription(client: TestClient, db: Session) -> None:
    user = make_user(db)
    product, price = make_product(db, kind="recurring", interval="month")
    make_subscription(db, user, product, price)
    login_admin(client, db)
    res = client.post(f"{API}/customers/{user}/grant", json={"price_id": price})
    assert res.status_code == 409 and res.json()["error"]["code"] == "subscription_exists"
    assert audit_rows(db, "customer.grant") == []


def test_grant_with_idempotency_key_returns_the_same_order(client: TestClient, db: Session) -> None:
    user = make_user(db)
    _, price = make_product(db)
    _, other_price = make_product(db)
    login_admin(client, db)
    headers = {"Idempotency-Key": "grant-key-0001"}
    first = client.post(f"{API}/customers/{user}/grant", json={"price_id": price}, headers=headers)
    second = client.post(f"{API}/customers/{user}/grant", json={"price_id": price}, headers=headers)
    assert first.status_code == 201 and second.status_code == 201
    assert first.json()["id"] == second.json()["id"]
    count = db.execute(text("SELECT count(*) FROM orders WHERE user_id = :u"), {"u": user}).scalar_one()
    assert count == 1
    assert len(audit_rows(db, "customer.grant")) == 1

    reused = client.post(f"{API}/customers/{user}/grant", json={"price_id": other_price}, headers=headers)
    assert reused.status_code == 422 and reused.json()["error"]["code"] == "idempotency_key_reused"
    short = client.post(f"{API}/customers/{user}/grant", json={"price_id": price}, headers={"Idempotency-Key": "x"})
    assert short.status_code == 400 and short.json()["error"]["code"] == "idempotency_key_invalid"


def test_grant_without_key_twice_grants_twice(client: TestClient, db: Session) -> None:
    user = make_user(db)
    _, price = make_product(db)
    login_admin(client, db)
    a = client.post(f"{API}/customers/{user}/grant", json={"price_id": price}).json()
    b = client.post(f"{API}/customers/{user}/grant", json={"price_id": price}).json()
    assert a["id"] != b["id"] and a["number"] != b["number"]


@pytest.mark.parametrize("missing", ["customer", "price"])
def test_grant_404s(client: TestClient, db: Session, missing: str) -> None:
    user = make_user(db)
    _, price = make_product(db)
    login_admin(client, db)
    path_user = 999999999 if missing == "customer" else user
    body_price = 999999999 if missing == "price" else price
    res = client.post(f"{API}/customers/{path_user}/grant", json={"price_id": body_price})
    assert res.status_code == 404 and res.json()["error"]["code"] == f"{missing}_not_found"
    assert db.execute(text("SELECT count(*) FROM orders WHERE kind = 'redemption'")).scalar_one() == 0


def test_grant_validates_body(client: TestClient, db: Session) -> None:
    login_admin(client, db)
    res = client.post(f"{API}/customers/{make_user(db)}/grant", json={})
    assert res.status_code == 422 and res.json()["error"]["field"] == "price_id"
