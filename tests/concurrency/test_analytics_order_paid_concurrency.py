"""Two deliveries of "order.paid" for the same order, in parallel transactions, record one
order_paid event. No advisory lock any more: the INSERT ... ON CONFLICT on the unique partial
index events_order_paid_once (migration 0009) makes the later deliveries wait for the first
one's commit and then insert nothing, without raising a unique violation."""

import threading
import time
from datetime import UTC, datetime

from sqlalchemy import text

from app import events
from app.db import new_session, transaction
from tests.factories import make_user
from tests.factories.analytics import make_paid_order

THREADS = 4
NOW = datetime(2026, 3, 10, 12, tzinfo=UTC)


def test_concurrent_order_paid_deliveries_record_one_event(committed_db: None) -> None:
    with transaction() as s:
        uid = make_user(s)
        order_id = make_paid_order(s, uid, total_cents=2500, paid_at=NOW)

    barrier = threading.Barrier(THREADS)
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        session = new_session()
        try:
            session.execute(text("SELECT 1"))
            barrier.wait(timeout=10)
            events.emit(session, "order.paid", order_id=order_id, user_id=uid)
            # Hold the transaction open so every delivery's check overlaps the others.
            time.sleep(0.2)
            session.commit()
        except BaseException as exc:
            with lock:
                errors.append(exc)
        finally:
            session.close()

    threads = [threading.Thread(target=worker) for _ in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert errors == []
    with new_session() as s:
        count = s.execute(text("SELECT count(*) FROM events WHERE name = 'order_paid'")).scalar_one()
    assert count == 1
