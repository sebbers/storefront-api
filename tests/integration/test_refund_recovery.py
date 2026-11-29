"""Refund outcomes that contradict what we recorded, and refunds nobody finished.

- A provider error we took as final, while the provider made the refund anyway: the succeeded
  webhook must move our row to succeeded (with every side effect) and flag it, never leave the
  books at $0 refunded so a second refund goes through.
- A refund that bounces after it succeeded: flagged (once), the reason kept on the row.
- A pending refund left by a transient error that nobody retried: the periodic job retries it
  with the same provider key while the provider honours it, and flags older ones.
"""

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app import events
from app.auth.sessions import CurrentUser
from app.clock import FrozenClock
from app.errors import AppError
from app.handlers import payments as payment_handlers
from app.jobs.registry import get_handler, periodic_jobs
from app.payments.fake import FakeProvider
from app.payments.provider import ProviderError, RefundResult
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
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeProvider:
    f = make_fake()
    monkeypatch.setattr(payment_handlers, "get_provider", lambda: f)
    return f


@pytest.fixture
def shop(client: TestClient, fake: FakeProvider) -> Iterator[TestClient]:
    with provider_override(client, fake) as c:
        yield c


@pytest.fixture
def admin(db: Session) -> CurrentUser:
    uid = make_user(db, role="admin", email="admin@example.com", name="Ada Admin")
    return CurrentUser(uid, "admin@example.com", "Ada Admin", "admin", True, 0)


@pytest.fixture
def emitted(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    seen: list[tuple[str, dict[str, Any]]] = []
    for name in ("refund.succeeded", "order.refunded"):
        current = list(events._subscribers[name])
        monkeypatch.setitem(
            events._subscribers, name, [*current, lambda session, _n=name, **data: seen.append((_n, data))]
        )
    return seen


def refund(
    db: Session, fake: FakeProvider, admin: CurrentUser, order_id: int, amount: int, *, key: str, now: datetime = NOW
) -> refunds.RefundRequestResult:
    return refunds.create_refund(
        db,
        fake,
        admin,
        order_id=order_id,
        amount_cents=amount,
        reason="Customer asked",
        idempotency_key=key,
        now=now,
    )


def deliver(shop: TestClient, db: Session, fake: FakeProvider, event_type: str, obj: dict[str, Any]) -> None:
    assert send_webhook(shop, fake, event_type, obj).status_code == 200
    run_jobs(db, kinds={"process_webhook"})


def status_of(db: Session, order_id: int) -> str:
    return str(db.execute(text("SELECT status FROM orders WHERE id = :id"), {"id": order_id}).scalar_one())


def last_note(db: Session) -> str | None:
    return db.execute(text("SELECT last_error FROM webhook_events ORDER BY id DESC LIMIT 1")).scalar()


def review_reasons(db: Session) -> list[str]:
    return list(
        db.execute(
            text("SELECT after->>'reason' FROM audit_log WHERE action = 'refund.needs_review' ORDER BY id")
        ).scalars()
    )


def failed_refund(db: Session, fake: FakeProvider, admin: CurrentUser, order_id: int, amount: int) -> int:
    """An admin refund the provider answered with a non-transient error: recorded failed."""
    fake.fail_next = ProviderError("charge_disputed", "The charge is disputed")
    with pytest.raises(AppError) as exc:
        refund(db, fake, admin, order_id, amount, key=f"failing-{order_id}-{amount}")
    assert exc.value.code == "refund_failed"
    (row_id,) = db.execute(text("SELECT id FROM refunds WHERE status = 'failed' ORDER BY id DESC LIMIT 1")).one()
    return int(row_id)


# --- failed -> succeeded --------------------------------------------------------------------


def test_succeeded_webhook_for_a_refund_we_recorded_failed_books_it_and_flags_it(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser, emitted: list[tuple[str, dict[str, Any]]]
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000, license=True, keys=1)
    refund_id = failed_refund(db, fake, admin, order.id, 5000)
    assert refunds.list_refunds(db, order.id).remaining_cents == 5000

    obj = refund_object(db, order.id, refund_id="re_late_1", amount=5000, metadata={"refund_id": str(refund_id)})
    deliver(shop, db, fake, "charge.refunded", charge_refunded(db, order.id, obj))

    row = refund_row(db, refund_id)
    assert (row.status, row.provider_refund_id, row.failure_message) == ("succeeded", "re_late_1", None)
    assert db.execute(text("SELECT count(*) FROM refunds")).scalar_one() == 1
    assert status_of(db, order.id) == "refunded"
    assert db.execute(text("SELECT count(*) FROM license_keys WHERE revoked_at IS NOT NULL")).scalar_one() == 1
    assert [e for e, _ in emitted] == ["refund.succeeded", "order.refunded"]
    assert len(emails(db, "refund")) == 1
    assert review_reasons(db) == ["succeeded_after_failed"]
    assert last_note(db) == f"needs_review: refund {refund_id} succeeded_after_failed"

    # Nothing is left, so the customer can't be refunded twice.
    listing = refunds.list_refunds(db, order.id)
    assert (listing.refunded_cents, listing.remaining_cents) == (5000, 0)
    with pytest.raises(AppError) as exc:
        refund(db, fake, admin, order.id, 5000, key="second-try")
    assert exc.value.code in ("refund_exceeds_remaining", "order_not_refundable")

    # A redelivery (refund.updated for the same refund) changes nothing more.
    deliver(shop, db, fake, "refund.updated", obj)
    assert review_reasons(db) == ["succeeded_after_failed"] and len(emails(db, "refund")) == 1


def test_late_success_after_the_amount_was_refunded_again_is_flagged_as_over_payment(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    refund_id = failed_refund(db, fake, admin, order.id, 5000)
    assert refund(db, fake, admin, order.id, 5000, key="redo-full-refund").body["status"] == "succeeded"

    obj = refund_object(db, order.id, refund_id="re_late_2", amount=5000, metadata={"refund_id": str(refund_id)})
    deliver(shop, db, fake, "refund.updated", obj)

    assert refund_row(db, refund_id).status == "succeeded"  # the money did go back: twice
    assert review_reasons(db) == ["succeeded_after_failed_over_payment"]
    assert "over_payment" in (last_note(db) or "")
    assert status_of(db, order.id) == "refunded"


def test_idempotency_key_in_use_keeps_the_refund_pending(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    for code in ("idempotency_key_in_use", "IdempotencyError"):
        fake.fail_next = ProviderError(code, "Another request with this key is in progress")
        with pytest.raises(AppError) as exc:
            refund(db, fake, admin, order.id, 1000, key=f"in-use-{code}")
        assert exc.value.code == "payment_provider_error"
    rows = db.execute(text("SELECT status FROM refunds ORDER BY id")).scalars().all()
    assert rows == ["pending", "pending"]
    assert refunds.list_refunds(db, order.id).remaining_cents == 3000


# --- succeeded -> failed --------------------------------------------------------------------


def test_refund_that_fails_after_it_succeeded_is_flagged_once(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    body = refund(db, fake, admin, order.id, 5000, key="bounce-refund-key").body
    assert status_of(db, order.id) == "refunded"

    obj = refund_object(
        db,
        order.id,
        refund_id=body["provider_refund_id"],
        amount=5000,
        status="failed",
        failure_reason="expired_or_canceled_card",
    )
    deliver(shop, db, fake, "refund.failed", obj)

    row = refund_row(db, body["id"])
    assert row.status == "succeeded"
    assert row.failure_message == "provider reported failed after success: expired_or_canceled_card"
    assert review_reasons(db) == ["failed_after_succeeded"]
    assert last_note(db) == f"needs_review: refund {body['id']} failed_after_succeeded"
    assert status_of(db, order.id) == "refunded"

    deliver(shop, db, fake, "charge.refund.updated", obj)  # the same news again
    assert review_reasons(db) == ["failed_after_succeeded"]
    assert last_note(db) == f"needs_review: refund {body['id']} failed_after_succeeded"


def test_settle_flags_a_late_failure_but_keeps_the_books(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    body = refund(db, fake, admin, order.id, 2000, key="settle-late").body
    refund_after, note = refunds.settle_with_note(
        db, refund_id=body["id"], status="failed", provider_refund_id=None, actor=None, now=NOW, failure_message="lost"
    )
    assert refund_after.status == "succeeded" and note is not None
    assert review_reasons(db) == ["failed_after_succeeded"]
    assert db.execute(text("SELECT count(*) FROM audit_log WHERE action = 'refund.succeeded'")).scalar_one() == 1


# --- stale pending refunds ------------------------------------------------------------------


def transient_pending(db: Session, fake: FakeProvider, admin: CurrentUser, order_id: int, amount: int) -> int:
    fake.fail_next = ProviderError("APIConnectionError", "Network down")
    with pytest.raises(AppError):
        refund(db, fake, admin, order_id, amount, key=f"abandoned-{order_id}-{amount}")
    return int(
        db.execute(text("SELECT id FROM refunds WHERE status = 'pending' ORDER BY id DESC LIMIT 1")).scalar_one()
    )


def test_abandoned_pending_refund_is_retried_with_its_own_provider_key(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser, emitted: list[tuple[str, dict[str, Any]]]
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    refund_id = transient_pending(db, fake, admin, order.id, 2000)

    # Too fresh: the admin may still be retrying.
    assert refunds.retry_stale_pending(db, fake, now=NOW + timedelta(minutes=1)) == refunds.StaleSweep()
    assert refund_row(db, refund_id).status == "pending"

    sweep = refunds.retry_stale_pending(db, fake, now=NOW + timedelta(minutes=10))
    assert sweep == refunds.StaleSweep(retried=1)
    row = refund_row(db, refund_id)
    assert row.status == "succeeded" and row.provider_refund_id is not None
    keys = [c[1]["idempotency_key"] for c in fake.calls if c[0] == "refund"]
    assert keys == [f"refund:{refund_id}"] * 2  # the admin's failed call, then the job's, same key
    assert fake.count("refund") == 1
    assert status_of(db, order.id) == "partially_refunded"
    assert [e for e, _ in emitted] == ["refund.succeeded", "order.refunded"]

    # The admin's late retry with the same key resumes the settled row.
    again = refund(db, fake, admin, order.id, 2000, key=f"abandoned-{order.id}-2000")
    assert again.body["id"] == refund_id and again.body["status"] == "succeeded"
    assert fake.count("refund") == 1


def test_retry_that_hits_another_transient_error_stays_pending(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    refund_id = transient_pending(db, fake, admin, order.id, 2000)
    fake.fail_next = ProviderError("rate_limit", "Slow down")
    sweep = refunds.retry_stale_pending(db, fake, now=NOW + timedelta(minutes=10))
    assert sweep == refunds.StaleSweep(still_pending=1)
    assert refund_row(db, refund_id).status == "pending"
    assert refunds.retry_stale_pending(db, fake, now=NOW + timedelta(minutes=20)).retried == 1
    assert refund_row(db, refund_id).status == "succeeded"


def test_pending_refund_past_the_provider_key_window_is_flagged_not_retried(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    refund_id = transient_pending(db, fake, admin, order.id, 2000)

    calls_before = len(fake.calls)
    later = NOW + timedelta(hours=30)
    assert refunds.retry_stale_pending(db, fake, now=later) == refunds.StaleSweep(flagged=1)
    row = refund_row(db, refund_id)
    assert row.status == "pending"  # still reserved: whether it reached the provider is unknown
    assert row.failure_message == "needs_review: stale_pending_no_answer"
    assert fake.calls[calls_before:] == []
    assert review_reasons(db) == ["stale_pending_no_answer"]
    # Flagged once.
    assert refunds.retry_stale_pending(db, fake, now=later + timedelta(hours=1)) == refunds.StaleSweep()
    assert review_reasons(db) == ["stale_pending_no_answer"]

    # Its webhook may still come: it settles normally and clears the note.
    obj = refund_object(db, order.id, refund_id="re_finally", amount=2000, metadata={"refund_id": str(refund_id)})
    deliver(shop, db, fake, "refund.updated", obj)
    row = refund_row(db, refund_id)
    assert (row.status, row.failure_message) == ("succeeded", None)


def test_pending_at_the_provider_waits_for_its_webhook_then_is_flagged(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser, monkeypatch: pytest.MonkeyPatch
) -> None:
    order = paid_order(shop, db, fake, amount_cents=5000)
    monkeypatch.setattr(fake, "refund", lambda **kw: RefundResult("re_async_9", "pending"))
    body = refund(db, fake, admin, order.id, 5000, key="async-refund-key").body
    assert body["status"] == "pending"
    calls: list[Any] = []
    monkeypatch.setattr(fake, "refund", lambda **kw: calls.append(kw) or RefundResult("re_async_9", "pending"))

    assert refunds.retry_stale_pending(db, fake, now=NOW + timedelta(hours=2)) == refunds.StaleSweep()
    assert calls == []
    assert refunds.retry_stale_pending(db, fake, now=NOW + timedelta(hours=25)) == refunds.StaleSweep(flagged=1)
    assert review_reasons(db) == ["stale_pending_no_webhook"]
    assert refund_row(db, body["id"]).provider_refund_id == "re_async_9"


def test_retry_pending_is_a_registered_periodic_job(
    shop: TestClient, db: Session, fake: FakeProvider, admin: CurrentUser
) -> None:
    assert "refunds_retry_pending" in {p.kind for p in periodic_jobs()}
    order = paid_order(shop, db, fake, amount_cents=5000)
    refund_id = transient_pending(db, fake, admin, order.id, 1000)
    handler = get_handler("refunds_retry_pending")
    assert handler is not None
    handler(db, {"bucket": 1}, FrozenClock(NOW + timedelta(minutes=10)))
    assert refund_row(db, refund_id).status == "succeeded"
