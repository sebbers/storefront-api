"""End to end through the real worker: a payment whose ledger posting fails is not recorded
as paid. The webhook job's transaction rolls back as a whole (payment status, order, ledger),
the job is retried, and the retry pays the order and posts it once."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app.clock import FrozenClock
from app.db import new_session
from app.jobs import worker
from app.plugins import load_handlers
from app.services import ledger
from tests.factories import make_product
from tests.factories.commerce import committed_order, make_fake


def state(order_id: int) -> dict[str, object]:
    with new_session() as s:
        return {
            "order": s.execute(text("SELECT status FROM orders WHERE id = :id"), {"id": order_id}).scalar_one(),
            "payment": s.execute(
                text("SELECT status FROM payments WHERE order_id = :id"), {"id": order_id}
            ).scalar_one(),
            "postings": s.execute(text("SELECT count(*) FROM ledger_transactions")).scalar_one(),
            "job": tuple(s.execute(text("SELECT status, attempts FROM jobs WHERE kind = 'process_webhook'")).one()),
            "last_error": s.execute(text("SELECT last_error FROM jobs WHERE kind = 'process_webhook'")).scalar_one(),
        }


def test_a_failed_posting_rolls_the_payment_back_and_the_retry_posts_it(
    committed_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    load_handlers()
    with new_session() as s:
        _, price = make_product(s, amount_cents=4900)
        s.commit()
    order_id, _ = committed_order(make_fake(), price_id=price)
    before = state(order_id)
    clock = FrozenClock(datetime.now(UTC) + timedelta(seconds=1))

    def broken_rule(order_kind: str, price_kinds: object) -> str:
        raise ValueError("no revenue account for this order (simulated posting failure)")

    monkeypatch.setattr(ledger, "revenue_account", broken_rule)
    assert worker.run_one("worker-1", clock) is True

    failed = state(order_id)
    assert failed["order"] == before["order"] == "pending"
    assert failed["payment"] == before["payment"] != "succeeded"
    assert failed["postings"] == 0
    assert failed["job"] == ("queued", 1)
    assert "simulated posting failure" in str(failed["last_error"])

    monkeypatch.undo()
    clock.advance(seconds=3600)
    assert worker.run_one("worker-1", clock) is True

    after = state(order_id)
    assert (after["order"], after["payment"], after["postings"]) == ("paid", "succeeded", 1)
    assert after["job"] == ("succeeded", 2)
    with new_session() as s:
        total = s.execute(text("SELECT total_cents FROM orders WHERE id = :id"), {"id": order_id}).scalar_one()
        cash = s.execute(
            text(
                "SELECT sum(e.amount_cents) FROM ledger_entries e JOIN ledger_accounts a ON a.id = e.account_id"
                " WHERE a.code LIKE 'cash:%'"
            )
        ).scalar_one()
    assert cash == total
