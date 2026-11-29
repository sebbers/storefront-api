"""Admin subscriptions API: list with filters, detail with history, cancel, retry now."""

from collections.abc import Iterator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import FrozenClock
from tests.factories.subscriptions import (
    T0,
    api_overrides,
    emails,
    jobs_of,
    login_at,
    make_recurring,
    make_subscription,
    make_user,
    paid_order,
    sub_events,
    sub_row,
)

BASE = "/api/v1/admin/subscriptions"
NOW = T0 + timedelta(days=3)


@pytest.fixture
def clock() -> FrozenClock:
    return FrozenClock(NOW)


@pytest.fixture
def api(client: TestClient, clock: FrozenClock) -> Iterator[TestClient]:
    with api_overrides(client, clock=clock):
        yield client


@pytest.fixture
def admin(api: TestClient, db: Session, clock: FrozenClock) -> int:
    uid = make_user(db, role="admin")
    login_at(api, db, uid, clock.now())
    return uid


def a_sub(db: Session, **kw: object) -> int:
    user = make_user(db)
    _, price = make_recurring(db, name="Studio")
    return make_subscription(db, user, price, period_start=T0, **kw)  # type: ignore[arg-type]


def audits(db: Session, action: str, sid: int) -> list[object]:
    return list(
        db.execute(
            text("SELECT * FROM audit_log WHERE action = :a AND entity_type = 'subscription' AND entity_id = :id"),
            {"a": action, "id": sid},
        ).all()
    )


def test_anonymous_is_401_and_customers_are_403(api: TestClient, db: Session, clock: FrozenClock) -> None:
    assert api.get(BASE).status_code == 401
    login_at(api, db, make_user(db), clock.now())
    assert api.get(BASE).status_code == 403
    assert api.post(f"{BASE}/1/retry").status_code == 403


def test_list_filters_by_status_and_pages_by_cursor(api: TestClient, db: Session, admin: int) -> None:
    active = [a_sub(db) for _ in range(3)]
    past_due = a_sub(db, status="past_due", next_retry_at=NOW)
    res = api.get(BASE, params={"limit": 2})
    assert res.status_code == 200, res.text
    page1 = res.json()
    assert [s["id"] for s in page1["items"]] == [past_due, active[2]]
    page2 = api.get(BASE, params={"limit": 2, "after": page1["next_cursor"]}).json()
    assert [s["id"] for s in page2["items"]][:2] == [active[1], active[0]]
    only = api.get(BASE, params={"status": "past_due"}).json()
    assert [s["id"] for s in only["items"]] == [past_due] and only["next_cursor"] is None
    item = only["items"][0]
    assert item["user_email"].endswith("@example.com") and item["retry_count"] == 0
    assert item["next_retry_at"] is not None


def test_list_rejects_bad_filters(api: TestClient, admin: int) -> None:
    assert api.get(BASE, params={"status": "bogus"}).status_code == 422
    res = api.get(BASE, params={"after": "not-a-cursor"})
    assert res.status_code == 400 and res.json()["error"]["code"] == "invalid_cursor"


def test_detail_includes_events_and_renewal_orders(api: TestClient, db: Session, admin: int) -> None:
    user = make_user(db)
    _, price = make_recurring(db)
    order_id = paid_order(db, user, [(price, 1)], paid_at=T0)
    sid = db.execute(text("SELECT id FROM subscriptions WHERE user_id = :u"), {"u": user}).scalar_one()
    res = api.get(f"{BASE}/{sid}")
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["id"] == sid and body["user_id"] == user
    assert [(e["from_status"], e["to_status"], e["reason"], e["order_id"]) for e in body["events"]] == [
        (None, "active", "started", order_id)
    ]
    assert body["renewal_orders"] == []


def test_detail_404(api: TestClient, admin: int) -> None:
    res = api.get(f"{BASE}/999999999")
    assert res.status_code == 404 and res.json()["error"]["code"] == "subscription_not_found"


def test_cancel_at_period_end(api: TestClient, db: Session, admin: int) -> None:
    sid = a_sub(db)
    res = api.post(f"{BASE}/{sid}/cancel", json={"at_period_end": True})
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "active" and res.json()["cancel_at_period_end"] is True
    assert res.json()["events"][-1]["reason"] == "cancel_requested:admin"
    (audit,) = audits(db, "subscription.cancel_at_period_end", sid)
    assert audit.actor_id == admin  # type: ignore[attr-defined]
    assert emails(db, "subscription_canceled") == []


def test_cancel_now_ends_it_emails_and_audits(api: TestClient, db: Session, admin: int) -> None:
    sid = a_sub(db)
    res = api.post(f"{BASE}/{sid}/cancel", json={"at_period_end": False})
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["status"] == "canceled" and body["next_charge_at"] is None
    row = sub_row(db, sid)
    assert (row.status, row.ended_at, row.canceled_at) == ("canceled", NOW, NOW)
    last = sub_events(db, sid)[-1]
    assert (last.from_status, last.to_status, last.reason) == ("active", "canceled", "admin_canceled")
    (audit,) = audits(db, "subscription.canceled", sid)
    assert audit.actor_id == admin  # type: ignore[attr-defined]
    (mail,) = emails(db, "subscription_canceled")
    assert mail.payload["context"]["reason"] == "admin_canceled"


def test_cancel_an_ended_subscription_is_409(api: TestClient, db: Session, admin: int) -> None:
    sid = a_sub(db, status="canceled")
    for at_period_end in (True, False):
        res = api.post(f"{BASE}/{sid}/cancel", json={"at_period_end": at_period_end})
        assert res.status_code == 409 and res.json()["error"]["code"] == "subscription_ended"


def test_cancel_validates_the_body(api: TestClient, db: Session, admin: int) -> None:
    sid = a_sub(db)
    assert api.post(f"{BASE}/{sid}/cancel", json={}).status_code == 422
    assert api.post(f"{BASE}/999999999/cancel", json={"at_period_end": True}).status_code == 404


def test_retry_queues_an_immediate_retry_and_audits(api: TestClient, db: Session, admin: int) -> None:
    sid = a_sub(db, status="past_due", retry_count=2, next_retry_at=NOW + timedelta(days=2))
    res = api.post(f"{BASE}/{sid}/retry")
    assert res.status_code == 202, res.text
    (job,) = jobs_of(db, "renew_subscription")
    assert job.payload == {"subscription_id": sid, "retry_count": 2} and job.run_at == NOW
    (audit,) = audits(db, "subscription.retry_requested", sid)
    assert audit.actor_id == admin and audit.after["job_id"] == job.id  # type: ignore[attr-defined]


def test_retry_a_subscription_that_is_not_past_due_is_409(api: TestClient, db: Session, admin: int) -> None:
    sid = a_sub(db)
    res = api.post(f"{BASE}/{sid}/retry")
    assert res.status_code == 409 and res.json()["error"]["code"] == "subscription_not_past_due"
    assert api.post(f"{BASE}/999999999/retry").status_code == 404


def test_openapi_operation_ids_and_tags(client: TestClient) -> None:
    paths = client.get("/api/v1/openapi.json").json()["paths"]
    ops = {
        m["operationId"]: m["tags"]
        for p, item in paths.items()
        if p.startswith("/api/v1/admin/subscriptions")
        for m in item.values()
    }
    assert set(ops) == {
        "listAdminSubscriptions",
        "getAdminSubscription",
        "cancelAdminSubscription",
        "retryAdminSubscription",
    }
    assert all(tags == ["admin"] for tags in ops.values())
