"""Ledger posting under real concurrency: separate connections, started together by a
threading.Barrier, each holding its transaction open until all have done their work."""

import threading
from collections.abc import Callable

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import new_session
from app.services import ledger, reconciliation
from tests.factories import make_user
from tests.factories.ledger import DAY, make_order, make_payment


def race(work: list[Callable[[Session], object]]) -> list[BaseException]:
    start = threading.Barrier(len(work), timeout=30)
    before_commit = threading.Barrier(len(work), timeout=30)
    errors: list[BaseException] = []

    def run(fn: Callable[[Session], object]) -> None:
        try:
            with new_session() as s:
                start.wait()
                fn(s)
                before_commit.wait()
                s.commit()
        except BaseException as exc:
            errors.append(exc)
            start.abort()
            before_commit.abort()

    threads = [threading.Thread(target=run, args=(fn,)) for fn in work]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    return errors


def committed_payments(amounts: list[int], *, provider: str = "fake") -> list[int]:
    with new_session() as s:
        user = make_user(s)
        ids = [
            make_payment(s, make_order(s, user, net_cents=a, tax_cents=a // 10), a + a // 10, provider=provider)
            for a in amounts
        ]
        s.commit()
    return ids


def count(sql: str) -> int:
    with new_session() as s:
        return int(s.execute(text(sql)).scalar_one())


def test_same_payment_posted_twice_at_once_posts_once(committed_db: None) -> None:
    (payment,) = committed_payments([1000])
    results: list[int | None] = []
    work = [lambda s: results.append(ledger.post_payment(s, payment)) for _ in range(2)]
    # The second insert waits on the first's uncommitted row in UNIQUE (source_type, source_id),
    # so it can't reach the barrier before the first commits: only the start barrier is shared.
    start = threading.Barrier(2, timeout=30)
    errors: list[BaseException] = []

    def run(fn: Callable[[Session], object]) -> None:
        try:
            with new_session() as s:
                start.wait()
                fn(s)
                s.commit()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(fn,)) for fn in work]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert errors == []
    assert len(results) == 2 and None in results
    assert sum(1 for r in results if r is not None) == 1
    assert count("SELECT count(*) FROM ledger_transactions") == 1
    assert count("SELECT sum(amount_cents) FROM ledger_entries") == 0


def test_first_postings_to_new_accounts_overlap_without_waiting(committed_db: None) -> None:
    """Both transactions need accounts that don't exist yet and stay open until both have
    posted. If account creation happened inside the posting transaction, the second would wait
    on the first's uncommitted account row and the barrier would time out."""
    a, b = committed_payments([1000, 2000], provider="stripe")
    assert count("SELECT count(*) FROM ledger_accounts") == 0

    errors = race([lambda s: ledger.post_payment(s, a), lambda s: ledger.post_payment(s, b)])

    assert errors == []
    assert count("SELECT count(*) FROM ledger_transactions") == 2
    assert count("SELECT count(*) FROM ledger_accounts WHERE code = 'cash:stripe'") == 1
    assert count("SELECT count(*) FROM ledger_accounts") == 3  # cash, revenue:checkout, tax payable
    assert count("SELECT sum(amount_cents) FROM ledger_entries") == 0


def test_backfill_racing_live_posting_posts_each_payment_once(committed_db: None) -> None:
    payments = committed_payments([100, 200, 300])
    with new_session() as s:  # accounts exist, so neither side creates any during the race
        ledger.post_payment(s, committed_payments([50])[0])
        s.commit()
    start = threading.Barrier(2, timeout=30)
    errors: list[BaseException] = []

    def live() -> None:
        try:
            with new_session() as s:
                start.wait()
                for p in reversed(payments):
                    ledger.post_payment(s, p)
                    s.commit()
        except BaseException as exc:
            errors.append(exc)

    def backfill() -> None:
        try:
            with new_session() as s:
                start.wait()
                ledger.backfill(s, actor_id=None)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=live), threading.Thread(target=backfill)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert errors == []
    assert count("SELECT count(*) FROM ledger_transactions") == 4
    assert (
        count("SELECT count(*) FROM (SELECT source_id FROM ledger_transactions GROUP BY 1 HAVING count(*) > 1) d") == 0
    )
    assert count("SELECT sum(amount_cents) FROM ledger_entries") == 0


def test_two_reconciliations_of_one_day_leave_one_run(committed_db: None) -> None:
    committed_payments([1000])  # unposted: the day is mismatched
    start = threading.Barrier(2, timeout=30)
    errors: list[BaseException] = []

    def run() -> None:
        try:
            with new_session() as s:
                start.wait()
                reconciliation.reconcile(s, DAY.date(), now=DAY)
                s.commit()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert errors == []
    assert count("SELECT count(*) FROM reconciliation_runs") == 1
    assert count("SELECT count(*) FROM reconciliation_runs WHERE status = 'mismatched'") == 1
