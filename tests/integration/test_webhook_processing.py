"""process_webhook: payment and order state, fulfilment, failures, refunds, unknown events."""

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import events
from app.clock import SystemClock
from app.jobs import queue
from app.jobs.registry import get_handler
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
    payment_row,
    provider_override,
    run_jobs,
    send_webhook,
)


@pytest.fixture
def fake() -> FakeProvider:
    return make_fake()


@pytest.fixture
def shop(client: TestClient, fake: FakeProvider) -> Iterator[TestClient]:
    with provider_override(client, fake) as c:
        yield c


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    seen: list[tuple[str, dict[str, Any]]] = []
    for name in ("order.paid", "payment.succeeded"):
        current = list(events._subscribers[name])
        monkeypatch.setitem(
            events._subscribers, name, [*current, lambda session, _n=name, **data: seen.append((_n, data))]
        )
    return seen


def buy(shop: TestClient, db: Session, *lines: tuple[int, int]) -> str:
    login(shop, db, make_user(db, email=f"buyer{len(lines)}-{lines[0][0]}@example.com", name="Ada"))
    for price, qty in lines:
        add_to_cart(shop, price, qty)
    return str(checkout(shop)["order_number"])


def deliver(
    shop: TestClient,
    db: Session,
    fake: FakeProvider,
    event_type: str,
    number: str,
    *,
    created: int | None = None,
    **extra: Any,
) -> None:
    res = send_webhook(shop, fake, event_type, intent_object(db, number, **extra), created=created)
    assert res.status_code == 200
    run_jobs(db, kinds={"process_webhook"})


def test_succeeded_pays_and_fulfils(
    shop: TestClient, db: Session, fake: FakeProvider, emitted: list[tuple[str, dict[str, Any]]]
) -> None:
    product, price = make_product(db, name="Editor Pro", license=True, amount_cents=4900)
    db.execute(text("UPDATE products SET download_url = 'https://dl.example.com/editor' WHERE id = :p"), {"p": product})
    _, plain = make_product(db, name="Theme Pack", amount_cents=1000)
    keys = add_keys(db, product, 3)
    number = buy(shop, db, (price, 2), (plain, 1))

    deliver(shop, db, fake, "payment_intent.succeeded", number)

    order = order_row(db, number)
    payment = payment_row(db, order.id)
    assert order.status == "paid" and order.paid_at is not None
    assert payment.status == "succeeded"
    assigned = db.execute(
        text(
            "SELECT lk.key FROM license_keys lk JOIN order_items oi ON oi.id = lk.order_item_id"
            " WHERE oi.order_id = :o ORDER BY lk.id"
        ),
        {"o": order.id},
    ).scalars()
    assert list(assigned) == keys[:2]  # quantity 2 -> 2 keys, oldest first

    actions = db.execute(text("SELECT action FROM audit_log ORDER BY id")).scalars().all()
    assert "payment.succeeded" in actions and "order.paid" in actions
    assert [name for name, _ in emitted] == ["payment.succeeded", "order.paid"]
    assert emitted[1][1] == {"order_id": order.id, "user_id": order.user_id}

    (receipt,) = emails(db, "receipt")
    assert receipt.dedupe_key == f"email:receipt:{order.id}"
    ctx = receipt.payload["context"]
    assert ctx["order_number"] == number and ctx["total_cents"] == 10800
    assert sorted(k["key"] for k in ctx["license_keys"]) == sorted(keys[:2])
    assert ctx["downloads"] == [{"product_name": "Editor Pro", "url": "https://dl.example.com/editor"}]
    assert ctx["keys_pending"] is False

    event = db.execute(text("SELECT processed_at, attempts FROM webhook_events")).one()
    assert event.processed_at is not None and event.attempts == 1
    assert jobs_of(db, "license_key_shortage") == []


def test_pool_runs_out_order_still_paid_and_admin_alerted(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    make_user(db, role="admin", email="owner@example.com")
    product, price = make_product(db, name="Editor Pro", license=True, amount_cents=4900)
    (only,) = add_keys(db, product, 1)
    number = buy(shop, db, (price, 3))

    deliver(shop, db, fake, "payment_intent.succeeded", number)

    order = order_row(db, number)
    assert order.status == "paid"
    assigned = db.execute(text("SELECT key FROM license_keys WHERE order_item_id IS NOT NULL")).scalars().all()
    assert assigned == [only]
    (shortage,) = jobs_of(db, "license_key_shortage")
    assert shortage.dedupe_key == f"license_key_shortage:{order.id}"
    assert sum(i["missing"] for i in shortage.payload["items"]) == 2
    (receipt,) = emails(db, "receipt")
    assert receipt.payload["context"]["keys_pending"] is True

    run_jobs(db, kinds={"license_key_shortage"})
    (alert,) = emails(db, "license_key_shortage")
    assert alert.payload["to"] == "owner@example.com"
    assert alert.payload["context"]["order_number"] == number


def test_failed_then_retry_then_succeeded(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    number = buy(shop, db, (make_product(db, amount_cents=2000)[1], 1))
    error = {"code": "card_declined", "message": "Your card was declined."}
    deliver(shop, db, fake, "payment_intent.payment_failed", number, created=1_000, last_payment_error=error)
    order = order_row(db, number)
    payment = payment_row(db, order.id)
    assert order.status == "failed"
    assert (payment.status, payment.failure_code, payment.failure_message) == (
        "failed",
        "card_declined",
        "Your card was declined.",
    )

    deliver(shop, db, fake, "payment_intent.processing", number, created=1_010)  # a new card, later
    assert order_row(db, number).status == "pending"
    assert payment_row(db, order.id).status == "processing"

    deliver(shop, db, fake, "payment_intent.succeeded", number, created=1_020)
    assert order_row(db, number).status == "paid"
    assert payment_row(db, order.id).status == "succeeded"


def test_succeeded_directly_after_failure(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    number = buy(shop, db, (make_product(db)[1], 1))
    deliver(shop, db, fake, "payment_intent.payment_failed", number)
    deliver(shop, db, fake, "payment_intent.succeeded", number)
    assert order_row(db, number).status == "paid"


def test_requires_action_updates_payment_only(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    number = buy(shop, db, (make_product(db)[1], 1))
    deliver(shop, db, fake, "payment_intent.processing", number)
    deliver(shop, db, fake, "payment_intent.requires_action", number)  # stale after processing: ignored
    order = order_row(db, number)
    assert payment_row(db, order.id).status == "processing" and order.status == "pending"


def test_charge_refunded_is_recorded_without_state_change(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    number = buy(shop, db, (make_product(db, amount_cents=3000)[1], 1))
    deliver(shop, db, fake, "payment_intent.succeeded", number)
    order = order_row(db, number)
    payment = payment_row(db, order.id)
    charge = {"id": "ch_1", "object": "charge", "payment_intent": payment.provider_payment_id, "amount_refunded": 3000}
    assert send_webhook(shop, fake, "charge.refunded", charge).status_code == 200
    run_jobs(db, kinds={"process_webhook"})
    assert payment_row(db, order.id).status == "succeeded" and order_row(db, number).status == "paid"
    after = db.execute(text("SELECT after FROM audit_log WHERE action = 'payment.refund_reported'")).scalar_one()
    assert after == {"amount_refunded_cents": 3000, "charge_id": "ch_1"}


def test_unknown_event_types_are_marked_processed(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    send_webhook(shop, fake, "customer.created", {"id": "cus_1"})
    run_jobs(db, kinds={"process_webhook"})
    assert db.execute(text("SELECT processed_at FROM webhook_events")).scalar_one() is not None


def test_event_for_unknown_payment_is_dropped(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    send_webhook(shop, fake, "payment_intent.succeeded", {"id": "pi_not_ours", "amount": 100, "metadata": {}})
    run_jobs(db, kinds={"process_webhook"})
    assert db.execute(text("SELECT processed_at FROM webhook_events")).scalar_one() is not None
    assert db.execute(text("SELECT count(*) FROM payments")).scalar_one() == 0


def test_missing_payment_row_recovered_from_metadata(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    """Checkout created the intent but crashed before storing the payment row."""
    number = buy(shop, db, (make_product(db, amount_cents=2500)[1], 1))
    order = order_row(db, number)
    obj = intent_object(db, number)
    db.execute(text("DELETE FROM payments WHERE order_id = :o"), {"o": order.id})
    send_webhook(shop, fake, "payment_intent.succeeded", obj)
    run_jobs(db, kinds={"process_webhook"})
    assert order_row(db, number).status == "paid"
    payment = payment_row(db, order.id)
    assert (payment.status, payment.amount_cents, payment.provider_payment_id) == ("succeeded", 2500, obj["id"])


def test_discount_redemption_recorded_on_payment(
    shop: TestClient, db: Session, fake: FakeProvider, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.services import discounts

    calls: list[dict[str, int]] = []
    monkeypatch.setattr(discounts, "record_redemption", lambda session, **kw: calls.append(kw) or True)
    number = buy(shop, db, (make_product(db, amount_cents=2500)[1], 1))
    order = order_row(db, number)
    discount_id = db.execute(
        text("INSERT INTO discounts (code, kind, amount_off_cents) VALUES ('FIVE', 'amount', 500) RETURNING id")
    ).scalar_one()
    db.execute(text("UPDATE orders SET discount_id = :d WHERE id = :o"), {"d": discount_id, "o": order.id})
    deliver(shop, db, fake, "payment_intent.succeeded", number)
    assert calls == [{"discount_id": discount_id, "user_id": order.user_id, "order_id": order.id}]


def test_succeeded_for_canceled_payment_is_flagged_not_retried(
    shop: TestClient, db: Session, fake: FakeProvider
) -> None:
    """Money arriving for a canceled payment is not silently accepted, and it doesn't loop the
    job until it goes dead either: it is processed once, flagged for review in the audit log
    and on the webhook event, and the order stays canceled with no keys handed out."""
    product_id, price_id = make_product(db)
    add_keys(db, product_id, 1)
    number = buy(shop, db, (price_id, 1))
    db.execute(text("UPDATE orders SET status = 'canceled' WHERE number = :n"), {"n": number})
    db.execute(text("UPDATE payments SET status = 'canceled'"))
    send_webhook(shop, fake, "payment_intent.succeeded", intent_object(db, number))
    (job,) = queue.claim(db, "w", now=datetime.now(UTC))
    handler = get_handler("process_webhook")
    assert handler is not None
    handler(db, job.payload, SystemClock())  # no exception: nothing to retry
    event = db.execute(text("SELECT processed_at, attempts, last_error FROM webhook_events")).one()
    assert event.processed_at is not None and event.attempts == 1
    assert event.last_error == "needs_review: illegal_transition"
    order = order_row(db, number)
    assert order.status == "canceled"
    assert payment_row(db, order.id).status == "canceled"
    review = db.execute(
        text("SELECT after FROM audit_log WHERE action = 'payment.needs_review' AND entity_type = 'payment'")
    ).scalar_one()
    assert review["reason"] == "illegal_transition" and review["from_status"] == "canceled"
    assert db.execute(text("SELECT count(*) FROM license_keys WHERE order_item_id IS NOT NULL")).scalar_one() == 0


def _reviews(db: Session) -> list[Any]:
    return list(
        db.execute(text("SELECT after FROM audit_log WHERE action = 'payment.needs_review' ORDER BY id")).scalars()
    )


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        # The payment row disagrees with the order (an intent edited in the dashboard).
        ("UPDATE payments SET amount_cents = 100", "amount_mismatch"),
        ("UPDATE payments SET currency = 'EUR'", "amount_mismatch"),
    ],
)
def test_succeeded_with_wrong_amount_does_not_fulfil(
    shop: TestClient, db: Session, fake: FakeProvider, change: str, reason: str
) -> None:
    product_id, price_id = make_product(db, amount_cents=2500)
    add_keys(db, product_id, 1)
    number = buy(shop, db, (price_id, 1))
    db.execute(text(change))
    deliver(shop, db, fake, "payment_intent.succeeded", number)
    order = order_row(db, number)
    assert order.status == "pending" and order.paid_at is None
    assert payment_row(db, order.id).status == "succeeded"  # the provider's truth is recorded
    assert db.execute(text("SELECT count(*) FROM license_keys WHERE order_item_id IS NOT NULL")).scalar_one() == 0
    assert emails(db, "receipt") == []
    (review,) = _reviews(db)
    assert review["reason"] == reason and review["order_id"] == order.id
    assert db.execute(text("SELECT last_error FROM webhook_events")).scalar_one() == f"needs_review: {reason}"


def test_succeeded_event_amount_must_match_order(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    number = buy(shop, db, (make_product(db, amount_cents=2500)[1], 1))
    deliver(shop, db, fake, "payment_intent.succeeded", number, amount=2500, amount_received=1200)
    assert order_row(db, number).status == "pending"
    (review,) = _reviews(db)
    assert "event amount 1200" in review["mismatch"]


def test_recovered_payment_row_with_wrong_amount_is_flagged(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    """A missing payments row is rebuilt from the event, but an intent for another amount
    (e.g. 'order:<id>:pi' reused by another database on a shared test account) pays nothing."""
    number = buy(shop, db, (make_product(db, amount_cents=2500)[1], 1))
    order = order_row(db, number)
    obj = intent_object(db, number, amount=999)
    db.execute(text("DELETE FROM payments WHERE order_id = :o"), {"o": order.id})
    send_webhook(shop, fake, "payment_intent.succeeded", obj)
    run_jobs(db, kinds={"process_webhook"})
    assert order_row(db, number).status == "pending"
    assert payment_row(db, order.id).amount_cents == 999
    assert _reviews(db)[0]["reason"] == "amount_mismatch"


def test_canceled_intent_cancels_pending_order(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    number = buy(shop, db, (make_product(db)[1], 1))
    deliver(shop, db, fake, "payment_intent.canceled", number)
    order = order_row(db, number)
    assert order.status == "canceled" and payment_row(db, order.id).status == "canceled"
    assert (
        db.execute(
            text("SELECT count(*) FROM audit_log WHERE action = 'order.canceled' AND entity_id = :o"), {"o": order.id}
        ).scalar_one()
        == 1
    )


def test_canceled_intent_leaves_failed_order_failed(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    number = buy(shop, db, (make_product(db)[1], 1))
    deliver(shop, db, fake, "payment_intent.payment_failed", number, created=1_000)
    deliver(shop, db, fake, "payment_intent.canceled", number, created=1_100)
    order = order_row(db, number)
    assert order.status == "failed" and payment_row(db, order.id).status == "canceled"


def test_succeeded_for_canceled_order_is_flagged(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    """An admin canceled the order but the customer's payment still went through."""
    number = buy(shop, db, (make_product(db)[1], 1))
    db.execute(text("UPDATE orders SET status = 'canceled' WHERE number = :n"), {"n": number})
    deliver(shop, db, fake, "payment_intent.succeeded", number)
    order = order_row(db, number)
    assert order.status == "canceled" and payment_row(db, order.id).status == "succeeded"
    assert _reviews(db)[0]["reason"] == "paid_after_cancel"
