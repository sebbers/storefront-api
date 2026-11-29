"""C7: a worker that dies mid-job. The job is claimed again after its lease expires, and the
rerun neither double-charges nor double-assigns."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import text

from app.auth.sessions import CurrentUser
from app.clock import FrozenClock
from app.db import new_session
from app.errors import AppError
from app.jobs import queue, worker
from app.jobs.registry import get_handler
from app.payments.fake import FakeProvider
from app.payments.provider import PaymentIntent
from app.repositories import carts as carts_repo
from app.schemas.common import Address
from app.services import checkout as checkout_service
from app.services import idempotency
from tests.factories import make_product, make_user
from tests.factories.commerce import add_keys, committed_order, make_fake


def counts() -> dict[str, Any]:
    with new_session() as s:
        return {
            "status": s.execute(text("SELECT status FROM orders")).scalar_one(),
            "keys": s.execute(text("SELECT count(*) FROM license_keys WHERE order_item_id IS NOT NULL")).scalar_one(),
            "receipts": s.execute(
                text("SELECT count(*) FROM jobs WHERE kind = 'send_email' AND payload->>'template' = 'receipt'")
            ).scalar_one(),
            "paid_audits": s.execute(text("SELECT count(*) FROM audit_log WHERE action = 'order.paid'")).scalar_one(),
            "job": tuple(s.execute(text("SELECT status, attempts FROM jobs WHERE kind = 'process_webhook'")).one()),
        }


def paid_order_setup() -> FakeProvider:
    fake = make_fake()
    with new_session() as s:
        product, price = make_product(s, license=True)
        add_keys(s, product, 5)
        s.commit()
    committed_order(fake, price_id=price)
    return fake


def test_c7_worker_dies_before_finishing_job_is_rerun_once(committed_db: None) -> None:
    paid_order_setup()
    clock = FrozenClock(datetime.now(UTC) + timedelta(seconds=1))
    with new_session() as s:
        (job,) = queue.claim(s, "worker-1", now=clock.now(), lease_seconds=60)
    assert job.kind == "process_webhook"
    # worker-1 dies here: no handler run, no complete. Nothing else can take the job yet.
    assert worker.run_one("worker-2", clock) is False

    clock.advance(seconds=61)
    assert worker.run_one("worker-2", clock) is True
    after = counts()
    assert after["status"] == "paid" and after["keys"] == 1 and after["receipts"] == 1
    assert after["job"] == ("succeeded", 2)


def test_c7_worker_dies_after_its_work_committed_rerun_is_a_no_op(committed_db: None) -> None:
    paid_order_setup()
    clock = FrozenClock(datetime.now(UTC) + timedelta(seconds=1))
    with new_session() as s:
        (job,) = queue.claim(s, "worker-1", now=clock.now(), lease_seconds=60)
        handler = get_handler(job.kind)
        assert handler is not None
        handler(s, job.payload, clock)
        s.commit()  # the work is durable, but worker-1 dies before queue.complete
    first = counts()
    assert first["status"] == "paid" and first["keys"] == 1

    clock.advance(seconds=61)
    assert worker.run_one("worker-2", clock) is True
    after = counts()
    assert (after["keys"], after["receipts"], after["paid_audits"]) == (1, 1, 1)
    assert after["job"] == ("succeeded", 2)
    with new_session() as s:  # worker-1 waking up late can't complete a job it lost
        assert queue.complete(s, job.id, "worker-1", now=clock.now()) is False


class DiesAfterCreatingIntent(FakeProvider):
    """Creates the PaymentIntent at the provider, then the process 'dies' before we store it."""

    die = True

    def create_payment_intent(self, **kwargs: Any) -> PaymentIntent:
        intent = super().create_payment_intent(**kwargs)
        if self.die:
            self.die = False
            raise ProcessKilled
        return intent


class ProcessKilled(BaseException):
    """Stands in for SIGKILL: nothing after it runs in that request."""


def test_c7_checkout_retry_after_crash_does_not_double_charge(
    committed_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = DiesAfterCreatingIntent(webhook_secret=make_fake().webhook_secret)
    with new_session() as s:
        _, price = make_product(s, amount_cents=2500)
        user_id = make_user(s)
        cart = carts_repo.get_or_create_user_cart(s, user_id)
        carts_repo.add_item(s, cart.id, price, 1)
        s.commit()
    user = CurrentUser(user_id, "x@example.com", "X", "customer", True, 0)
    clock = FrozenClock(datetime.now(UTC))

    def attempt() -> Any:
        with new_session() as s:
            return checkout_service.create_checkout(
                s, fake, user, idempotency_key="c7-checkout-key", address=Address(), now=clock.now()
            )

    # A real crash never reaches the except/abandon path: the key is left in_progress with
    # the order committed and checkpointed, and no payments row.
    with monkeypatch.context() as m:
        m.setattr(idempotency, "abandon", lambda session, started: None)
        with pytest.raises(ProcessKilled):
            attempt()
    with new_session() as s:
        key = s.execute(text("SELECT status, response_body FROM idempotency_keys")).one()
        assert key.status == "in_progress" and key.response_body["checkpoint"]["order_id"]
        assert not key.response_body.get("resumable")
        assert s.execute(text("SELECT status FROM carts WHERE user_id = :u"), {"u": user_id}).scalar_one() == (
            "converted"
        )

    # While the dead request's lease runs, a retry is told to wait (never a second order).
    with pytest.raises(AppError) as exc:
        attempt()
    assert exc.value.code == "request_in_progress"

    # After the lease, the retry claims the key and resumes the same order.
    clock.advance(seconds=int(idempotency.LEASE.total_seconds()) + 1)
    result = attempt()
    assert result.status_code == 201 and result.body["client_secret"]
    assert fake.count("payment_intent") == 1  # same idempotency key "order:<id>:pi": one intent
    with new_session() as s:
        assert s.execute(text("SELECT count(*) FROM orders")).scalar_one() == 1
        assert s.execute(text("SELECT count(*) FROM payments")).scalar_one() == 1
        assert s.execute(text("SELECT status FROM idempotency_keys")).scalar_one() == "completed"
    assert attempt().replayed  # and from now on the key replays
