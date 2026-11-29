"""Two invoice runs for the same period at the same moment (two workers, or the scheduler and
an admin), each in its own connections (threading.Barrier). UNIQUE (user_id, period_start,
period_end) plus the invoice row lock give one invoice per customer; `invoice_id IS NULL`
attaches each event once; the per-invoice charge lock and the order-derived idempotency key
give one charge per invoice."""

import threading
from datetime import UTC, datetime

from sqlalchemy import text

from app.db import new_session
from app.domain.tiers import Period
from app.services import invoicing
from tests.factories import make_user
from tests.factories.commerce import make_fake
from tests.factories.usage import add_card, add_event, make_meter

OCT = Period(2026, 10)
NOW = datetime(2026, 11, 1, 2, 0, tzinfo=UTC)
CUSTOMERS = 4


def test_two_concurrent_invoice_runs_bill_and_charge_each_customer_once(committed_db: None) -> None:
    with new_session() as s:
        meter = make_meter(s, key="api.calls", tiers=[{"up_to": None, "unit_cents": 3}])
        users = []
        for n in range(CUSTOMERS):
            uid = make_user(s)
            add_card(s, uid, f"pm_card_visa_{n}")  # any id but the failing ones succeeds in FakeProvider
            for day in (3, 17, 28):
                add_event(s, uid, meter, 100 * (n + 1), datetime(2026, 10, day, tzinfo=UTC))
            users.append(uid)
        s.commit()

    fake = make_fake()
    start = threading.Barrier(2, timeout=30)
    summaries: list[invoicing.RunSummary] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        with new_session() as s:
            start.wait()
            try:
                summary = invoicing.run(s, fake, period=OCT, now=NOW)
                with lock:
                    summaries.append(summary)
            except BaseException as exc:
                with lock:
                    errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert errors == []
    assert sum(s.invoices_created for s in summaries) == CUSTOMERS
    assert sum(s.charged for s in summaries) == CUSTOMERS
    assert fake.count("charge") == CUSTOMERS
    assert len([c for c in fake.calls if c[0] == "charge_off_session"]) == CUSTOMERS

    with new_session() as s:
        rows = s.execute(
            text(
                """
                SELECT i.user_id, i.status, i.subtotal_cents,
                       (SELECT count(*) FROM payments p WHERE p.order_id = i.order_id) AS payments,
                       (SELECT count(*) FROM usage_events e WHERE e.invoice_id = i.id) AS events
                  FROM invoices i ORDER BY i.user_id
                """
            )
        ).all()
        unbilled = s.execute(text("SELECT count(*) FROM usage_events WHERE invoice_id IS NULL")).scalar_one()
    assert [(r.user_id, r.status, r.payments, r.events) for r in rows] == [(u, "paid", 1, 3) for u in users]
    assert [r.subtotal_cents for r in rows] == [3 * 300 * (n + 1) for n in range(CUSTOMERS)]
    assert unbilled == 0
