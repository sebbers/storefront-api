"""Commerce test helpers: provider override, carts, checkout, webhooks, running jobs in-session."""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from itertools import count
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.clock import Clock, FrozenClock
from app.jobs import queue
from app.jobs.registry import get_handler
from app.payments import get_provider
from app.payments.fake import FakeProvider

_seq = count(1)
ADDRESS = {"line1": "1 Main St", "city": "Springfield", "region": "CA", "postal_code": "94000", "country": "US"}


def make_fake() -> FakeProvider:
    """A fresh FakeProvider with the configured webhook secret, so the job handlers (which use
    app.payments.get_provider(), a FakeProvider named "fake" in tests) agree with it."""
    return FakeProvider(webhook_secret=get_provider().webhook_secret)  # type: ignore[attr-defined]


@contextmanager
def provider_override(client: TestClient, fake: FakeProvider) -> Iterator[TestClient]:
    """Install `fake` as the API's payment provider (override of app.payments.get_provider)."""
    client.app.dependency_overrides[get_provider] = lambda: fake  # type: ignore[attr-defined]
    try:
        yield client
    finally:
        client.app.dependency_overrides.pop(get_provider, None)  # type: ignore[attr-defined]


def mount_account_orders(client: TestClient) -> None:
    """Kept for older tests: router discovery mounts app/api/account/ now."""


def new_key() -> str:
    return f"checkout-{uuid.uuid4().hex}"


def add_keys(db: Session, product_id: int, n: int) -> list[str]:
    keys = [f"KEY-{product_id}-{next(_seq)}-{uuid.uuid4().hex[:8]}" for _ in range(n)]
    for k in keys:
        db.execute(text("INSERT INTO license_keys (product_id, key) VALUES (:p, :k)"), {"p": product_id, "k": k})
    return keys


def add_to_cart(client: TestClient, price_id: int, quantity: int = 1) -> dict[str, Any]:
    res = client.post("/api/v1/cart/items", json={"price_id": price_id, "quantity": quantity})
    assert res.status_code == 200, res.text
    body: dict[str, Any] = res.json()
    return body


def checkout(client: TestClient, key: str | None = None) -> dict[str, Any]:
    res = client.post(
        "/api/v1/checkout",
        json={"billing_address": ADDRESS},
        headers={"Idempotency-Key": key or new_key()},
    )
    assert res.status_code == 201, res.text
    body: dict[str, Any] = res.json()
    return body


def order_row(db: Session, number: str) -> Any:
    return db.execute(text("SELECT * FROM orders WHERE number = :n"), {"n": number}).one()


def payment_row(db: Session, order_id: int) -> Any:
    return db.execute(
        text("SELECT * FROM payments WHERE order_id = :o ORDER BY id DESC LIMIT 1"), {"o": order_id}
    ).one()


def intent_object(db: Session, number: str, **extra: Any) -> dict[str, Any]:
    order = order_row(db, number)
    payment = payment_row(db, order.id)
    return {
        "id": payment.provider_payment_id,
        "object": "payment_intent",
        "amount": int(payment.amount_cents),
        "currency": "usd",
        "metadata": {"order_id": str(order.id)},
        **extra,
    }


def send_webhook(
    client: TestClient,
    fake: FakeProvider,
    event_type: str,
    obj: dict[str, Any],
    event_id: str | None = None,
    *,
    created: int | None = None,
) -> Any:
    """Deliver a signed event. `created` is the provider's event time (Unix seconds), which
    every Stripe event carries; FakeProvider.signed_event defaults it to now."""
    body, signature = fake.signed_event(event_type, obj, event_id=event_id, created=created)
    return client.post(
        "/api/v1/webhooks/stripe",
        content=body,
        headers={"Stripe-Signature": signature, "Content-Type": "application/json"},
    )


def run_jobs(db: Session, *, kinds: set[str] | None = None, clock: Clock | None = None) -> int:
    """Run queued jobs in the test's own session (the worker opens its own connections, which
    can't see a rolled-back test's data). Jobs of other kinds are put back untouched. Returns
    how many ran."""
    clock = clock or FrozenClock(datetime.now(UTC))
    ran = 0
    for _ in range(20):
        progressed = False
        for job in queue.claim(db, "test-worker", now=clock.now(), limit=100):
            if kinds is not None and job.kind not in kinds:
                db.execute(
                    text(
                        "UPDATE jobs SET status = 'queued', locked_by = NULL, locked_until = NULL,"
                        " attempts = attempts - 1 WHERE id = :id"
                    ),
                    {"id": job.id},
                )
                continue
            handler = get_handler(job.kind)
            assert handler is not None, job.kind
            handler(db, job.payload, clock)
            assert queue.complete(db, job.id, "test-worker", now=clock.now())
            ran += 1
            progressed = True
        db.commit()
        if not progressed:
            break
    return ran


def jobs_of(db: Session, kind: str) -> list[Any]:
    return list(db.execute(text("SELECT * FROM jobs WHERE kind = :k ORDER BY id"), {"k": kind}).all())


def emails(db: Session, template: str) -> list[Any]:
    return list(
        db.execute(
            text("SELECT * FROM jobs WHERE kind = 'send_email' AND payload->>'template' = :t ORDER BY id"),
            {"t": template},
        ).all()
    )


# --- committed-data helpers for tests/concurrency (real transactions, no rollback fixture) ---


def committed_order(fake: FakeProvider, *, price_id: int, quantity: int = 1, key: str | None = None) -> tuple[int, int]:
    """A new user with a pending order for `price_id`, created through the real checkout
    service and committed. Returns (order_id, webhook_event_id of its succeeded event)."""
    from app.auth.sessions import CurrentUser
    from app.db import new_session
    from app.payments.provider import WebhookEvent
    from app.repositories import carts as carts_repo
    from app.schemas.common import Address
    from app.services import checkout as checkout_service
    from app.services import webhooks
    from tests.factories import make_user

    with new_session() as s:
        user_id = make_user(s)
        cart = carts_repo.get_or_create_user_cart(s, user_id)
        carts_repo.add_item(s, cart.id, price_id, quantity)
        s.commit()
        user = CurrentUser(user_id, f"u{user_id}@example.com", "Buyer", "customer", True, 0)
        result = checkout_service.create_checkout(
            s, fake, user, idempotency_key=key or new_key(), address=Address(), now=datetime.now(UTC)
        )
        order = s.execute(
            text(
                "SELECT o.id, p.provider_payment_id, o.total_cents FROM orders o JOIN payments p ON p.order_id = o.id"
                " WHERE o.number = :n"
            ),
            {"n": result.body["order_number"]},
        ).one()
        obj = {
            "id": order.provider_payment_id,
            "amount": int(order.total_cents),
            "metadata": {"order_id": str(order.id)},
        }
        event_id = f"evt_{uuid.uuid4().hex[:12]}"
        event = WebhookEvent(
            event_id,
            "payment_intent.succeeded",
            obj,
            {"id": event_id, "type": "payment_intent.succeeded", "data": {"object": obj}},
        )
        webhooks.receive(s, provider="stripe", event=event)
        stored = s.execute(text("SELECT id FROM webhook_events WHERE event_id = :e"), {"e": event_id}).scalar_one()
        return int(order.id), int(stored)


# --- refunds ---------------------------------------------------------------------------------


def paid_order(
    client: TestClient,
    db: Session,
    fake: FakeProvider,
    *,
    amount_cents: int = 5000,
    quantity: int = 1,
    license: bool = False,
    keys: int = 0,
) -> Any:
    """A new buyer's order, checked out and paid through the succeeded webhook. Leaves the
    buyer logged in. Returns the orders row."""
    from tests.factories import login, make_product, make_user

    login(client, db, make_user(db, name="Rita Refund"))
    product, price = make_product(db, license=license, amount_cents=amount_cents)
    if keys:
        add_keys(db, product, keys)
    add_to_cart(client, price, quantity)
    number = checkout(client)["order_number"]
    assert send_webhook(client, fake, "payment_intent.succeeded", intent_object(db, number)).status_code == 200
    run_jobs(db, kinds={"process_webhook"})
    order = order_row(db, number)
    assert order.status == "paid"
    return order


def refund_row(db: Session, refund_id: int) -> Any:
    return db.execute(text("SELECT * FROM refunds WHERE id = :id"), {"id": refund_id}).one()


def refund_object(
    db: Session, order_id: int, *, refund_id: str, amount: int, status: str = "succeeded", **extra: Any
) -> dict[str, Any]:
    """A provider refund object (as in charge.refunded's list or a refund.* event)."""
    payment = payment_row(db, order_id)
    return {
        "id": refund_id,
        "object": "refund",
        "amount": amount,
        "currency": "usd",
        "status": status,
        "payment_intent": payment.provider_payment_id,
        **extra,
    }


def charge_refunded(db: Session, order_id: int, *refunds: dict[str, Any]) -> dict[str, Any]:
    payment = payment_row(db, order_id)
    return {
        "id": "ch_test",
        "object": "charge",
        "payment_intent": payment.provider_payment_id,
        "amount": int(payment.amount_cents),
        "amount_refunded": sum(int(r["amount"]) for r in refunds if r["status"] == "succeeded"),
        "refunds": {"object": "list", "data": list(refunds)},
    }
