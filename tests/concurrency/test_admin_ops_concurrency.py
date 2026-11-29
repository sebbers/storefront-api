"""Admin actions racing each other, each in its own connection (threading.Barrier):
concurrent replays of one webhook event, the replayed jobs running at once, and two admins
retrying the same dead job."""

import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import new_session
from app.errors import AppError
from app.jobs import queue
from app.services import admin_ops, idempotency, webhooks
from tests.factories import make_product, make_user
from tests.factories.commerce import add_keys, committed_order, make_fake


def race(n: int, work: Callable[[Session], object]) -> tuple[list[object], list[BaseException]]:
    start = threading.Barrier(n, timeout=30)
    results: list[object] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            with new_session() as s:
                start.wait()
                out = work(s)
                s.commit()
            with lock:
                results.append(out)
        except BaseException as exc:
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    return results, errors


def scalar(sql: str, **params: object) -> object:
    with new_session() as s:
        return s.execute(text(sql), params).scalar_one()


def paid_order_setup() -> tuple[int, int]:
    """A pending order whose succeeded event is stored but whose original job is dead."""
    with new_session() as s:
        product, price = make_product(s, license=True, amount_cents=4900)
        add_keys(s, product, 3)
        s.commit()
    order_id, event_id = committed_order(make_fake(), price_id=price)
    with new_session() as s:
        s.execute(text("UPDATE jobs SET status = 'dead' WHERE kind = 'process_webhook'"))
        s.execute(text("UPDATE webhook_events SET last_error = 'boom' WHERE id = :id"), {"id": event_id})
        s.commit()
    return order_id, event_id


def test_concurrent_replays_get_distinct_numbers(committed_db: None) -> None:
    _, event_id = paid_order_setup()
    results, errors = race(4, lambda s: admin_ops.replay_webhook_event(s, event_id, actor_id=None))
    assert errors == []
    assert sorted(r.replay for r in results) == [1, 2, 3, 4]  # type: ignore[attr-defined]
    keys = scalar("SELECT array_agg(dedupe_key ORDER BY dedupe_key) FROM jobs WHERE dedupe_key LIKE 'webhook-replay:%'")
    assert keys == [f"webhook-replay:{event_id}:{n}" for n in (1, 2, 3, 4)]
    assert scalar("SELECT count(*) FROM audit_log WHERE action = 'webhook_event.replay'") == 4


def test_replayed_jobs_running_at_once_fulfil_once(committed_db: None) -> None:
    order_id, event_id = paid_order_setup()
    with new_session() as s:
        for _ in range(3):
            admin_ops.replay_webhook_event(s, event_id, actor_id=None)

    def process(s: Session) -> None:
        webhooks.process(s, event_id, payment_provider="fake", now=datetime.now(UTC))

    _, errors = race(3, process)
    assert errors == []
    assert scalar("SELECT status FROM orders WHERE id = :id", id=order_id) == "paid"
    assert (
        scalar(
            "SELECT count(*) FROM license_keys lk JOIN order_items oi ON oi.id = lk.order_item_id"
            " WHERE oi.order_id = :id",
            id=order_id,
        )
        == 1
    )
    assert scalar("SELECT count(*) FROM audit_log WHERE action = 'order.paid' AND entity_id = :id", id=order_id) == 1
    assert scalar("SELECT count(*) FROM jobs WHERE kind = 'send_email' AND payload->>'template' = 'receipt'") == 1


def test_two_admins_retry_the_same_dead_job(committed_db: None) -> None:
    with new_session() as s:
        job_id = queue.enqueue(s, "send_email", {"template": "x"})
        s.execute(text("UPDATE jobs SET status = 'dead', attempts = 5 WHERE id = :id"), {"id": job_id})
        s.commit()
    assert job_id is not None
    results, errors = race(2, lambda s: admin_ops.retry_job(s, job_id, actor_id=None))
    assert len(results) == 1 and len(errors) == 1
    assert isinstance(errors[0], AppError) and errors[0].code == "job_not_retryable"
    assert scalar("SELECT status FROM jobs WHERE id = :id", id=job_id) == "queued"
    assert scalar("SELECT count(*) FROM audit_log WHERE action = 'job.retry'") == 1


def test_grant_that_lost_its_idempotency_lease_rolls_back(committed_db: None, monkeypatch: pytest.MonkeyPatch) -> None:
    """A grant outlives its lease; a retry with the same key takes the row over and grants.
    The first must not commit its grant too: one key, one redemption order."""
    with new_session() as s:
        user = make_user(s)
        _, price = make_product(s)
        s.commit()
    now = datetime.now(UTC)
    key = "grant-lease-0001"
    first_started: list[idempotency.Started] = []
    real_begin, real_grant = idempotency.begin, admin_ops._grant
    first_granted = threading.Event()

    def begin(session: Session, **kw: Any) -> idempotency.Started | idempotency.Replay:
        out = real_begin(session, **kw)
        if threading.current_thread().name == "first" and isinstance(out, idempotency.Started):
            first_started.append(out)
        return out

    def slow_grant(session: Session, *args: Any, **kw: Any) -> int:
        order_id = real_grant(session, *args, **kw)
        if threading.current_thread().name == "first":
            first_granted.set()
            # Stall (past the lease) until the retry has claimed the key.
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                lease = scalar(
                    "SELECT response_body->>'lease' FROM idempotency_keys WHERE id = :id", id=first_started[0].record_id
                )
                if lease != first_started[0].lease:
                    break
                time.sleep(0.02)
        return order_id

    monkeypatch.setattr(idempotency, "begin", begin)
    monkeypatch.setattr(admin_ops, "_grant", slow_grant)
    outcomes: dict[str, object] = {}

    def run(at: datetime) -> None:
        try:
            with new_session() as s:
                outcomes[threading.current_thread().name] = admin_ops.grant_product(
                    s, user, price, actor_id=None, actor_scope="admin:1", now=at, idempotency_key=key
                ).id
        except BaseException as exc:
            outcomes[threading.current_thread().name] = exc

    first = threading.Thread(target=run, args=(now,), name="first")
    first.start()
    assert first_granted.wait(30)
    retry = threading.Thread(target=run, args=(now + idempotency.LEASE + timedelta(seconds=1),), name="retry")
    retry.start()
    first.join(60)
    retry.join(60)

    lost = outcomes["first"]
    assert isinstance(lost, AppError) and lost.code == "request_in_progress"
    assert isinstance(outcomes["retry"], int)
    assert scalar("SELECT count(*) FROM orders WHERE user_id = :u AND kind = 'redemption'", u=user) == 1
    assert scalar("SELECT count(*) FROM audit_log WHERE action = 'customer.grant'") == 1
    assert scalar("SELECT max(id) FROM orders WHERE user_id = :u", u=user) == outcomes["retry"]
    assert scalar("SELECT status FROM idempotency_keys WHERE key = :k", k=key) == "completed"
