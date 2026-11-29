"""Refund webhooks: charge.refunded and refund events reconcile by provider_refund_id.

Refunds made in the provider's dashboard get rows of their own; pending ones are settled; a
webhook after our own API call changes nothing."""

from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import events
from app.auth.sessions import CurrentUser
from app.payments.fake import FakeProvider
from app.payments.provider import RefundResult
from app.services import refunds
from tests.factories import make_user
from tests.factories.commerce import (
    charge_refunded,
    emails,
    make_fake,
    paid_order,
    provider_override,
    refund_object,
    refund_row,
    run_jobs,
    send_webhook,
)

NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)


@pytest.fixture
def fake() -> FakeProvider:
    return make_fake()


@pytest.fixture
def shop(client: TestClient, fake: FakeProvider) -> Iterator[TestClient]:
    with provider_override(client, fake) as c:
        yield c


@pytest.fixture
def admin(db: Session) -> CurrentUser:
    uid = make_user(db, role="admin")
    return CurrentUser(uid, "admin@example.com", "Admin", "admin", True, 0)


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    seen: list[tuple[str, dict[str, Any]]] = []
    for name in ("refund.succeeded", "order.refunded"):
        current = list(events._subscribers[name])
        monkeypatch.setitem(
            events._subscribers, name, [*current, lambda session, _n=name, **data: seen.append((_n, data))]
        )
    return seen


def deliver(shop: TestClient, db: Session, fake: FakeProvider, event_type: str, obj: dict[str, Any]) -> None:
    assert send_webhook(shop, fake, event_type, obj).status_code == 200
    run_jobs(db, kinds={"process_webhook"})


def status_of(db: Session, order_id: int) -> str:
    return str(db.execute(text("SELECT status FROM orders WHERE id = :id"), {"id": order_id}).scalar_one())


def all_refunds(db: Session) -> list[Any]:
    return list(db.execute(text("SELECT * FROM refunds ORDER BY id")).all())


def test_dashboard_refund_gets_a_row_and_moves_the_order(
    shop: TestClient, db: Session, fake: FakeProvider, emitted: list[tuple[str, dict[str, Any]]]
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000, license=True, keys=1)

    deliver(
        shop,
        db,
        fake,
        "charge.refunded",
        charge_refunded(
            db, order.id, refund_object(db, order.id, refund_id="re_dash_1", amount=5000, reason="duplicate")
        ),
    )

    (row,) = all_refunds(db)
    assert (row.provider_refund_id, row.amount_cents, row.status, row.created_by) == (
        "re_dash_1",
        5000,
        "succeeded",
        None,
    )
    assert row.reason == "Refunded at the provider (duplicate)"
    assert status_of(db, order.id) == "refunded"
    assert db.execute(text("SELECT count(*) FROM license_keys WHERE revoked_at IS NOT NULL")).scalar_one() == 1
    assert [e for e, _ in emitted] == ["refund.succeeded", "order.refunded"]
    assert emitted[1][1] == {"order_id": order.id, "fully": True}
    assert len(emails(db, "refund")) == 1
    actions = db.execute(text("SELECT action FROM audit_log WHERE entity_type = 'refund' ORDER BY id")).scalars().all()
    assert actions == ["refund.recorded_from_provider", "refund.succeeded"]


def test_charge_refunded_lists_every_refund_and_redelivery_changes_nothing(
    shop: TestClient, db: Session, fake: FakeProvider, emitted: list[tuple[str, dict[str, Any]]]
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    first = refund_object(db, order.id, refund_id="re_a", amount=1000)
    deliver(shop, db, fake, "charge.refunded", charge_refunded(db, order.id, first))
    assert status_of(db, order.id) == "partially_refunded"

    second = refund_object(db, order.id, refund_id="re_b", amount=1500)
    for _ in range(2):  # the list grows; the second delivery is a fresh event with the same list
        deliver(shop, db, fake, "charge.refunded", charge_refunded(db, order.id, first, second))

    assert [(r.provider_refund_id, r.amount_cents, r.status) for r in all_refunds(db)] == [
        ("re_a", 1000, "succeeded"),
        ("re_b", 1500, "succeeded"),
    ]
    assert status_of(db, order.id) == "partially_refunded"
    assert len([e for e, _ in emitted if e == "refund.succeeded"]) == 2 and len(emails(db, "refund")) == 2


def test_webhook_after_our_own_refund_changes_nothing(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser, emitted: list[tuple[str, dict[str, Any]]]
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    body = refunds.create_refund(
        db, fake, admin, order_id=order.id, amount_cents=2000, reason="", idempotency_key="refund-ours-1", now=NOW
    ).body
    audit_before = db.execute(text("SELECT count(*) FROM audit_log")).scalar_one()

    obj = refund_object(
        db, order.id, refund_id=body["provider_refund_id"], amount=2000, metadata={"refund_id": str(body["id"])}
    )
    deliver(shop, db, fake, "charge.refunded", charge_refunded(db, order.id, obj))
    deliver(shop, db, fake, "charge.refund.updated", obj)

    assert len(all_refunds(db)) == 1 and refund_row(db, body["id"]).status == "succeeded"
    assert status_of(db, order.id) == "partially_refunded"
    assert len(emitted) == 2 and len(emails(db, "refund")) == 1
    assert db.execute(text("SELECT count(*) FROM audit_log")).scalar_one() == audit_before


def test_webhook_that_beats_our_second_transaction_is_matched_by_metadata(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The provider's webhook can arrive between provider.refund and our transaction 2. It
    carries our refund id in metadata (StripeProvider sets it from the idempotency key)."""
    order = paid_order(shop, db, fake, amount_cents=5000)
    real_refund = fake.refund

    def refund_and_webhook(**kwargs: Any) -> RefundResult:
        result = real_refund(**kwargs)
        refund_id = kwargs["idempotency_key"].split(":")[1]
        obj = refund_object(
            db, order.id, refund_id=result.id, amount=kwargs["amount_cents"], metadata={"refund_id": refund_id}
        )
        deliver(shop, db, fake, "refund.updated", obj)
        return result

    monkeypatch.setattr(fake, "refund", refund_and_webhook)
    body = refunds.create_refund(
        db, fake, admin, order_id=order.id, amount_cents=5000, reason="", idempotency_key="refund-race-1", now=NOW
    ).body

    (row,) = all_refunds(db)
    assert row.id == body["id"] and row.status == "succeeded" and row.provider_refund_id == body["provider_refund_id"]
    assert row.created_by == admin.id
    assert status_of(db, order.id) == "refunded" and len(emails(db, "refund")) == 1


def test_unmatched_webhook_row_retires_our_duplicate(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without metadata, the early webhook records the refund as one made at the provider; our
    transaction 2 then retires its own row so the money is counted once."""
    order = paid_order(shop, db, fake, amount_cents=5000)
    real_refund = fake.refund

    def refund_and_bare_webhook(**kwargs: Any) -> RefundResult:
        result = real_refund(**kwargs)
        deliver(
            shop,
            db,
            fake,
            "refund.created",
            refund_object(db, order.id, refund_id=result.id, amount=kwargs["amount_cents"]),
        )
        return result

    monkeypatch.setattr(fake, "refund", refund_and_bare_webhook)
    from app.errors import AppError

    with pytest.raises(AppError):  # our row is retired as failed; the admin sees why
        refunds.create_refund(
            db, fake, admin, order_id=order.id, amount_cents=2000, reason="", idempotency_key="refund-dupe-1", now=NOW
        )

    ours, theirs = all_refunds(db)
    assert ours.status == "failed" and "recorded as refund" in ours.failure_message
    assert theirs.status == "succeeded" and theirs.amount_cents == 2000
    listing = refunds.list_refunds(db, order.id)
    assert (listing.refunded_cents, listing.remaining_cents) == (2000, 3000)
    assert status_of(db, order.id) == "partially_refunded"


def test_pending_refund_is_settled_by_its_webhook(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    monkeypatch.setattr(fake, "refund", lambda **kw: RefundResult("re_slow", "pending"))
    body = refunds.create_refund(
        db, fake, admin, order_id=order.id, amount_cents=5000, reason="", idempotency_key="refund-slow-1", now=NOW
    ).body
    assert body["status"] == "pending" and status_of(db, order.id) == "paid"

    deliver(shop, db, fake, "charge.refund.updated", refund_object(db, order.id, refund_id="re_slow", amount=5000))

    assert refund_row(db, body["id"]).status == "succeeded" and status_of(db, order.id) == "refunded"


def test_pending_refund_that_fails_frees_the_amount(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    monkeypatch.setattr(fake, "refund", lambda **kw: RefundResult("re_doomed", "pending"))
    body = refunds.create_refund(
        db, fake, admin, order_id=order.id, amount_cents=5000, reason="", idempotency_key="refund-doomed-1", now=NOW
    ).body

    deliver(
        shop,
        db,
        fake,
        "refund.failed",
        refund_object(
            db, order.id, refund_id="re_doomed", amount=5000, status="failed", failure_reason="lost_or_stolen_card"
        ),
    )

    row = refund_row(db, body["id"])
    assert row.status == "failed" and row.failure_message == "lost_or_stolen_card"
    assert status_of(db, order.id) == "paid" and refunds.list_refunds(db, order.id).remaining_cents == 5000
    assert emails(db, "refund") == []


def test_failed_refund_we_never_knew_records_nothing(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    deliver(
        shop, db, fake, "refund.updated", refund_object(db, order.id, refund_id="re_x", amount=100, status="failed")
    )
    assert all_refunds(db) == [] and status_of(db, order.id) == "paid"


def test_refund_for_unknown_payment_is_dropped(shop: TestClient, db: Session, fake: FakeProvider) -> None:
    obj = {"id": "re_ghost", "object": "refund", "amount": 100, "status": "succeeded", "payment_intent": "pi_nobody"}
    deliver(shop, db, fake, "refund.created", obj)
    assert all_refunds(db) == []
    assert db.execute(text("SELECT processed_at FROM webhook_events")).scalar_one() is not None


def test_amount_mismatch_with_our_refund_is_flagged(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    monkeypatch.setattr(fake, "refund", lambda **kw: RefundResult("re_odd", "pending"))
    refunds.create_refund(
        db, fake, admin, order_id=order.id, amount_cents=1000, reason="", idempotency_key="refund-odd-1", now=NOW
    )
    deliver(shop, db, fake, "refund.updated", refund_object(db, order.id, refund_id="re_odd", amount=999))
    note = db.execute(text("SELECT last_error FROM webhook_events ORDER BY id DESC LIMIT 1")).scalar_one()
    assert note.startswith("needs_review: provider refund 999")


def test_dashboard_refund_on_a_canceled_order_is_kept_and_flagged(
    shop: TestClient, db: Session, fake: FakeProvider
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    db.execute(text("UPDATE orders SET status = 'canceled', paid_at = NULL WHERE id = :id"), {"id": order.id})
    deliver(shop, db, fake, "refund.created", refund_object(db, order.id, refund_id="re_odd_order", amount=500))
    (row,) = all_refunds(db)
    assert row.status == "succeeded" and status_of(db, order.id) == "canceled"
    flagged = db.execute(text("SELECT after FROM audit_log WHERE action = 'order.needs_review'")).scalar_one()
    assert flagged["reason"] == "refund_on_unpaid_order"
