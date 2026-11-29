"""C4: two admins refunding the same payment at the same moment can never refund more than
was paid. Each refund runs the real service in its own connection; a barrier releases them
together, and the payment row lock serializes their checks."""

import threading
import time
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import text

from app.auth.sessions import CurrentUser
from app.db import new_session
from app.errors import AppError
from app.repositories import refunds as refunds_repo
from app.services import refunds, webhooks
from tests.factories import make_product, make_user
from tests.factories.commerce import committed_order, make_fake


def paid_committed_order(amount_cents: int) -> int:
    fake = make_fake()
    with new_session() as s:
        _, price = make_product(s, amount_cents=amount_cents)
        s.commit()
    order_id, event_id = committed_order(fake, price_id=price)
    with new_session() as s:
        webhooks.process(s, event_id, payment_provider="fake", now=datetime.now(UTC))
        s.commit()
        assert s.execute(text("SELECT status FROM orders WHERE id = :id"), {"id": order_id}).scalar_one() == "paid"
    return order_id


def admins(n: int) -> list[CurrentUser]:
    with new_session() as s:
        ids = [make_user(s, role="admin") for _ in range(n)]
        s.commit()
    return [CurrentUser(i, f"admin{i}@example.com", "Admin", "admin", True, 0) for i in ids]


@pytest.fixture(autouse=True)
def slow_remaining_check(monkeypatch: pytest.MonkeyPatch) -> None:
    """Widen the race window: after reading what is already refunded, wait before inserting.
    Without the payment row lock both admins would read the same total and both insert."""
    real = refunds_repo.committed_cents

    def slow(session: Any, payment_id: int) -> int:
        value = real(session, payment_id)
        time.sleep(0.2)
        return value

    monkeypatch.setattr(refunds_repo, "committed_cents", slow)


def race(order_id: int, requests: list[tuple[CurrentUser, int]]) -> tuple[list[dict[str, Any]], list[AppError]]:
    fake = make_fake()  # the provider's own over-refund check doesn't know this payment: ours must hold
    start = threading.Barrier(len(requests), timeout=30)
    ok: list[dict[str, Any]] = []
    rejected: list[AppError] = []
    unexpected: list[BaseException] = []

    def worker(i: int, admin: CurrentUser, amount: int) -> None:
        try:
            with new_session() as s:
                start.wait()
                result = refunds.create_refund(
                    s,
                    fake,
                    admin,
                    order_id=order_id,
                    amount_cents=amount,
                    reason=f"admin {i}",
                    idempotency_key=f"c4-refund-{i}-{admin.id}",
                    now=datetime.now(UTC),
                )
                ok.append(result.body)
        except AppError as exc:
            rejected.append(exc)
        except BaseException as exc:
            unexpected.append(exc)
            start.abort()

    threads = [threading.Thread(target=worker, args=(i, a, amt)) for i, (a, amt) in enumerate(requests)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert unexpected == []
    return ok, rejected


def test_c4_two_admins_refunding_at_once_never_exceed_the_payment(committed_db: None) -> None:
    order_id = paid_committed_order(5000)
    a, b = admins(2)

    ok, rejected = race(order_id, [(a, 3000), (b, 3000)])

    assert len(ok) == 1 and len(rejected) == 1
    assert rejected[0].code == "refund_exceeds_remaining"
    with new_session() as s:
        total = s.execute(
            text("SELECT coalesce(sum(amount_cents), 0) FROM refunds WHERE status <> 'failed'")
        ).scalar_one()
        assert total == 3000
        assert s.execute(text("SELECT status FROM orders WHERE id = :id"), {"id": order_id}).scalar_one() == (
            "partially_refunded"
        )


def test_c4_two_full_refunds_at_once_refund_once(committed_db: None) -> None:
    order_id = paid_committed_order(5000)
    a, b = admins(2)

    ok, rejected = race(order_id, [(a, 5000), (b, 5000)])

    assert len(ok) == 1 and [e.code for e in rejected] == ["refund_exceeds_remaining"]
    with new_session() as s:
        assert s.execute(text("SELECT count(*) FROM refunds")).scalar_one() == 1
        assert s.execute(text("SELECT status FROM orders WHERE id = :id"), {"id": order_id}).scalar_one() == "refunded"
        assert s.execute(text("SELECT count(*) FROM jobs WHERE payload->>'template' = 'refund'")).scalar_one() == 1


def test_c4_many_admins_exactly_fill_the_payment(committed_db: None) -> None:
    order_id = paid_committed_order(5000)
    team = admins(6)

    ok, rejected = race(order_id, [(admin, 1000) for admin in team])

    assert len(ok) == 5 and len(rejected) == 1
    with new_session() as s:
        total = s.execute(text("SELECT sum(amount_cents) FROM refunds WHERE status = 'succeeded'")).scalar_one()
        assert total == 5000
        assert s.execute(text("SELECT status FROM orders WHERE id = :id"), {"id": order_id}).scalar_one() == "refunded"
