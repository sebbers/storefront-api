"""Admin webhook inbox: list with filters, payload viewer, replay (idempotent processing)."""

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
    emails,
    intent_object,
    jobs_of,
    make_fake,
    order_row,
    provider_override,
    run_jobs,
    send_webhook,
)
from tests.factories.ops import T0, audit_rows, login_admin, make_webhook_event

API = "/api/v1/admin"


@pytest.fixture
def fake() -> FakeProvider:
    return make_fake()


@pytest.fixture
def shop(client: TestClient, fake: FakeProvider) -> Iterator[TestClient]:
    with provider_override(client, fake) as c:
        yield c


def test_list_filters_and_paginates(client: TestClient, db: Session) -> None:
    processed = make_webhook_event(db, processed_at=T0, received_at=T0)
    failed = make_webhook_event(db, last_error="boom", received_at=T0 + timedelta(minutes=1))
    pending = make_webhook_event(db, type="charge.refunded", received_at=T0 + timedelta(minutes=2))
    reviewed = make_webhook_event(db, processed_at=T0, last_error="needs_review: x", received_at=T0 - timedelta(1))
    login_admin(client, db)

    def ids(**params: object) -> list[int]:
        res = client.get(f"{API}/webhook-events", params={"limit": 100, **params})
        assert res.status_code == 200, res.text
        return [e["id"] for e in res.json()["items"]]

    assert ids() == [pending, failed, processed, reviewed]
    assert ids(status="processed") == [processed, reviewed]
    assert ids(status="failed") == [failed]
    assert ids(status="pending") == [pending]
    assert ids(type="charge.refunded") == [pending]
    assert ids(provider="paypal") == []

    page = client.get(f"{API}/webhook-events", params={"limit": 3}).json()
    assert [e["id"] for e in page["items"]] == [pending, failed, processed]
    rest = client.get(f"{API}/webhook-events", params={"limit": 3, "after": page["next_cursor"]}).json()
    assert [e["id"] for e in rest["items"]] == [reviewed] and rest["next_cursor"] is None

    first = page["items"][1]
    assert first["status"] == "failed" and first["last_error"] == "boom" and first["object_id"].startswith("pi_")
    assert "payload" not in first


def test_list_rejects_unknown_status(client: TestClient, db: Session) -> None:
    login_admin(client, db)
    assert client.get(f"{API}/webhook-events", params={"status": "done"}).status_code == 422


def test_detail_has_full_payload(client: TestClient, db: Session) -> None:
    payload = {"id": "evt_x", "type": "payment_intent.succeeded", "data": {"object": {"id": "pi_x", "amount": 4900}}}
    event = make_webhook_event(db, payload=payload)
    login_admin(client, db)
    res = client.get(f"{API}/webhook-events/{event}")
    assert res.status_code == 200, res.text
    d = res.json()
    assert d["payload"] == payload and d["object_id"] == "pi_x" and d["replays"] == 0 and d["status"] == "pending"


def test_detail_and_replay_404(client: TestClient, db: Session) -> None:
    login_admin(client, db)
    assert client.get(f"{API}/webhook-events/999999999").json()["error"]["code"] == "webhook_event_not_found"
    res = client.post(f"{API}/webhook-events/999999999/replay")
    assert res.status_code == 404
    assert jobs_of(db, "process_webhook") == []


def test_replay_enqueues_with_numbered_dedupe_keys(client: TestClient, db: Session) -> None:
    event = make_webhook_event(db, last_error="boom")
    admin = login_admin(client, db)
    first = client.post(f"{API}/webhook-events/{event}/replay")
    second = client.post(f"{API}/webhook-events/{event}/replay")
    assert first.status_code == 202 and second.status_code == 202
    assert first.json()["replay"] == 1 and second.json()["replay"] == 2
    assert first.json()["dedupe_key"] == f"webhook-replay:{event}:1"
    jobs = jobs_of(db, "process_webhook")
    assert [j.dedupe_key for j in jobs] == [f"webhook-replay:{event}:1", f"webhook-replay:{event}:2"]
    assert all(j.payload == {"webhook_event_id": event} and j.status == "queued" for j in jobs)
    assert [j.id for j in jobs] == [first.json()["job_id"], second.json()["job_id"]]
    rows = audit_rows(db, "webhook_event.replay")
    assert [(r.actor_id, r.entity_type, r.entity_id) for r in rows] == [(admin, "webhook_event", event)] * 2
    assert rows[0].before["status"] == "failed"
    assert client.get(f"{API}/webhook-events/{event}").json()["replays"] == 2


def test_replay_idempotency_failed_event_is_fulfilled_once(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    """The original job died; the admin replays the event twice. The order is paid, keyed and
    receipted exactly once."""
    product, price = make_product(db, license=True, amount_cents=4900)
    add_keys(db, product, 3)
    login(shop, db, make_user(db))
    add_to_cart(shop, price)
    number = checkout(shop)["order_number"]
    send_webhook(shop, fake, "payment_intent.succeeded", intent_object(db, number))
    event = db.execute(text("SELECT id FROM webhook_events")).scalar_one()
    db.execute(text("UPDATE jobs SET status = 'dead', last_error = 'boom' WHERE kind = 'process_webhook'"))
    db.execute(text("UPDATE webhook_events SET attempts = 5, last_error = 'boom' WHERE id = :id"), {"id": event})
    login_admin(shop, db)

    assert shop.get(f"{API}/webhook-events/{event}").json()["status"] == "failed"
    for _ in range(2):
        assert shop.post(f"{API}/webhook-events/{event}/replay").status_code == 202
    assert run_jobs(db, kinds={"process_webhook"}) == 2

    order = order_row(db, number)
    assert order.status == "paid"
    keys = db.execute(
        text(
            "SELECT count(*) FROM license_keys lk JOIN order_items oi ON oi.id = lk.order_item_id"
            " WHERE oi.order_id = :o"
        ),
        {"o": order.id},
    ).scalar_one()
    assert keys == 1
    assert len(emails(db, "receipt")) == 1
    assert [r.entity_id for r in audit_rows(db, "order.paid")] == [order.id]
    d = shop.get(f"{API}/webhook-events/{event}").json()
    assert d["status"] == "processed" and d["last_error"] is None

    # Replaying an already processed event changes nothing either.
    assert shop.post(f"{API}/webhook-events/{event}/replay").json()["replay"] == 3
    before = db.execute(text("SELECT processed_at, attempts FROM webhook_events WHERE id = :id"), {"id": event}).one()
    assert run_jobs(db, kinds={"process_webhook"}) == 1
    after = db.execute(text("SELECT processed_at, attempts FROM webhook_events WHERE id = :id"), {"id": event}).one()
    assert before == after
    assert len(emails(db, "receipt")) == 1 and len(audit_rows(db, "order.paid")) == 1
