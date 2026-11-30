"""C6: two workers can't both renew the same subscription. Real parallel sessions released
together by a threading.Barrier; plus a worker that dies between charging and recording."""

import threading
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text

from app.clock import FrozenClock
from app.db import new_session
from app.jobs import queue, worker
from app.jobs.registry import get_handler
from app.payments.fake import FakeProvider
from app.services import renewals
from app.services import subscriptions as service
from tests.factories.subscriptions import (
    T0,
    add_card,
    fake_provider,
    make_recurring,
    make_subscription,
    make_user,
    use_provider,
)

FEB_28 = datetime(2031, 2, 28, 12, tzinfo=UTC)
MAR_31 = datetime(2031, 3, 31, 12, tzinfo=UTC)


class ThreadSafeFake(FakeProvider):
    """Stripe serialises requests that share an idempotency key; the in-memory fake needs a
    lock to do the same when two threads call it at once."""

    _lock = threading.Lock()

    def _once(self, op: str, key: str, make: Any) -> Any:
        with self._lock:
            return super()._once(op, key, make)


def make_fake() -> ThreadSafeFake:
    return ThreadSafeFake(webhook_secret=fake_provider().webhook_secret)


def due_subscription() -> int:
    with new_session() as s:
        user = make_user(s)
        card = add_card(s, user)
        _, price = make_recurring(s, amount_cents=1500)
        sid = make_subscription(s, user, price, period_start=T0, anchor_day=31, payment_method_id=card)
        s.commit()
    return sid


def state(sid: int) -> dict[str, Any]:
    with new_session() as s:
        return {
            "period_end": s.execute(
                text("SELECT current_period_end FROM subscriptions WHERE id = :id"), {"id": sid}
            ).scalar_one(),
            "status": s.execute(text("SELECT status FROM subscriptions WHERE id = :id"), {"id": sid}).scalar_one(),
            "orders": s.execute(text("SELECT count(*) FROM orders WHERE kind = 'renewal'")).scalar_one(),
            "paid": s.execute(
                text("SELECT count(*) FROM orders WHERE kind = 'renewal' AND status = 'paid'")
            ).scalar_one(),
            "payments": s.execute(text("SELECT count(*) FROM payments")).scalar_one(),
            "renewed_events": s.execute(
                text("SELECT count(*) FROM subscription_events WHERE subscription_id = :id AND reason = 'renewed'"),
                {"id": sid},
            ).scalar_one(),
            "receipts": s.execute(
                text(
                    "SELECT count(*) FROM jobs WHERE kind = 'send_email'"
                    " AND payload->>'template' IN ('receipt', 'renewal_receipt')"
                )
            ).scalar_one(),
            "paid_audits": s.execute(text("SELECT count(*) FROM audit_log WHERE action = 'order.paid'")).scalar_one(),
        }


def assert_renewed_once(sid: int, fake: FakeProvider) -> None:
    after = state(sid)
    assert after["period_end"] == MAR_31 and after["status"] == "active"
    assert (after["orders"], after["paid"], after["payments"]) == (1, 1, 1)
    assert (after["renewed_events"], after["receipts"], after["paid_audits"]) == (1, 1, 1)
    assert fake.count("charge") == 1


def race(n: int, fn: Callable[[int], Any]) -> list[Any]:
    barrier = threading.Barrier(n)
    results: list[Any] = [None] * n
    errors: list[BaseException] = []

    def run(i: int) -> None:
        try:
            barrier.wait(timeout=10)
            results[i] = fn(i)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not errors, errors
    return results


def test_c6_two_workers_renewing_the_same_subscription_charge_and_extend_once(committed_db: None) -> None:
    sid = due_subscription()
    fake = make_fake()

    def renew(_: int) -> str:
        with new_session() as s:
            return renewals.renew_subscription(s, fake, sid, now=FEB_28 + timedelta(minutes=1), period_end=FEB_28)

    outcomes = race(2, renew)
    assert "renewed" in outcomes and set(outcomes) <= {"renewed", "not_due"}
    assert_renewed_once(sid, fake)


def test_c6_scheduler_on_two_workers_enqueues_one_renewal(committed_db: None) -> None:
    sid = due_subscription()

    def schedule(_: int) -> int:
        with new_session() as s:
            n = service.schedule(s, now=FEB_28 + timedelta(minutes=1)).renewals
            s.commit()
            return n

    assert sorted(race(2, schedule)) == [0, 1]
    with new_session() as s:
        keys = s.execute(text("SELECT dedupe_key FROM jobs WHERE kind = 'renew_subscription'")).scalars().all()
    assert keys == [f"renew:{sid}:{FEB_28.isoformat()}"]


def test_c6_two_workers_on_two_jobs_for_the_same_period_renew_once(
    committed_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Even with two separate jobs for the same subscription (the deduped renewal plus, say, a
    stray one), the row lock and the re-check in the job make the second a no-op."""
    sid = due_subscription()
    fake = make_fake()
    use_provider(monkeypatch, fake)
    with new_session() as s:
        service.schedule(s, now=FEB_28)
        queue.enqueue(s, "renew_subscription", {"subscription_id": sid}, run_at=FEB_28)
        s.commit()
    clock = FrozenClock(FEB_28 + timedelta(minutes=1))
    ran = race(2, lambda i: worker.run_one(f"worker-{i}", clock))
    assert ran == [True, True]
    assert_renewed_once(sid, fake)
    with new_session() as s:
        statuses = s.execute(text("SELECT status FROM jobs WHERE kind = 'renew_subscription'")).scalars().all()
    assert statuses == ["succeeded", "succeeded"]


class ProcessKilled(BaseException):
    """Stands in for SIGKILL: nothing after it runs in that worker."""


def test_c6_worker_dies_between_charging_and_recording_retry_does_not_double_charge(
    committed_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    sid = due_subscription()
    fake = make_fake()
    use_provider(monkeypatch, fake)
    clock = FrozenClock(FEB_28 + timedelta(minutes=1))
    with new_session() as s:
        service.schedule(s, now=clock.now())
        s.commit()

    real_record = renewals.record_charge
    with monkeypatch.context() as m:
        m.setattr(renewals, "record_charge", lambda *a, **k: (_ for _ in ()).throw(ProcessKilled()))
        with new_session() as s:
            (job,) = queue.claim(s, "worker-1", now=clock.now(), lease_seconds=60)
            handler = get_handler(job.kind)
            assert handler is not None
            with pytest.raises(ProcessKilled):
                handler(s, job.payload, clock)  # charged at the provider, then the process died
    assert fake.count("charge") == 1
    with new_session() as s:
        assert s.execute(text("SELECT count(*) FROM payments")).scalar_one() == 0
        assert s.execute(text("SELECT status FROM orders WHERE kind = 'renewal'")).scalar_one() == "pending"
    assert renewals.record_charge is real_record

    assert worker.run_one("worker-2", clock) is False  # the lease still holds
    clock.advance(seconds=61)
    assert worker.run_one("worker-2", clock) is True
    assert_renewed_once(sid, fake)
    (key,) = [k for (op, k) in fake._by_key if op == "charge"]
    with new_session() as s:
        order_id = s.execute(text("SELECT id FROM orders WHERE kind = 'renewal'")).scalar_one()
        assert s.execute(text("SELECT status, attempts FROM jobs WHERE id = :id"), {"id": job.id}).one() == (
            "succeeded",
            2,
        )
        attempt_id = s.execute(text("SELECT id FROM charge_attempts WHERE order_id = :o"), {"o": order_id}).scalar_one()
    assert key == f"order:{order_id}:attempt:{attempt_id}"
    charges = [c for c in fake.calls if c[0] == "charge_off_session"]
    assert len(charges) == 2  # called twice, with the same idempotency key: charged once
