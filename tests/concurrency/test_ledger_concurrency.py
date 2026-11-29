"""Ledger posting under real concurrency: separate connections, started together by a
threading.Barrier, each holding its transaction open until all have done their work."""

import threading
import time
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.db import new_session
from app.domain.money import Money
from app.services import ledger, reconciliation
from tests.factories import make_user
from tests.factories.ledger import DAY, entries, make_order, make_payment, make_refund, pay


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


def waiting_on_a_lock() -> int:
    """Other connections of this database currently blocked on a row or table lock."""
    return count(
        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
        " AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()"
    )


def test_concurrent_partial_refunds_on_one_order_split_from_each_others_basis(committed_db: None) -> None:
    """Two partial refunds of one order (net 1000, tax 7) posted by two transactions at once.
    The second must split cumulatively from the first, not from 0: otherwise each 333 refund
    rounds to 331 net + 2 tax on its own (662 / 4 together) instead of 661 / 5 for the 666
    refunded, and refunds adding up to the order would leave tax payable off by a cent.

    The first transaction posts and then holds its commit until the second is either blocked
    on the order lock (the fix) or has finished posting (the bug), so the outcome doesn't
    depend on timing."""
    with new_session() as s:
        order = make_order(s, make_user(s), net_cents=1000, tax_cents=7)
        payment = make_payment(s, order, 1007)
        ledger.post_payment(s, payment)
        r1, r2 = make_refund(s, payment, 333), make_refund(s, payment, 333)
        s.commit()

    both_started = threading.Barrier(2, timeout=30)
    second_done = threading.Event()
    errors: list[BaseException] = []

    def first() -> None:
        try:
            with new_session() as s:
                ledger.post_refund(s, r1)
                both_started.wait()
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and not second_done.is_set() and waiting_on_a_lock() == 0:
                    time.sleep(0.01)
                s.commit()
        except BaseException as exc:
            errors.append(exc)
            both_started.abort()

    def second() -> None:
        try:
            with new_session() as s:
                both_started.wait()
                ledger.post_refund(s, r2)
                s.commit()
        except BaseException as exc:
            errors.append(exc)
            both_started.abort()
        finally:
            second_done.set()

    threads = [threading.Thread(target=first), threading.Thread(target=second)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)

    assert errors == []
    net, tax = (m.cents for m in Money(666).allocate([1000, 7]))
    assert (net, tax) == (661, 5)
    with new_session() as s:
        first_split, second_split = entries(s, "refund", r1), entries(s, "refund", r2)
    assert first_split == {"cash:fake": -333, "refunds": 331, "liability:sales_tax_payable": 2}
    assert second_split == {"cash:fake": -333, "refunds": net - 331, "liability:sales_tax_payable": tax - 2}
    assert count("SELECT sum(amount_cents) FROM ledger_entries") == 0


def test_reconciliation_reads_sources_and_postings_from_one_snapshot(
    committed_db: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A webhook that pays and posts a payment commits right after reconciliation's first
    read. Reading sources and postings in two READ COMMITTED statements would see the posting
    without its payment (a false mismatch, audit and admin email); one statement sees
    neither, and the day is balanced."""
    with new_session() as s:
        user = make_user(s)
        pay(s, make_order(s, user, net_cents=1000, tax_cents=80), 1080)  # the day's earlier, settled business
        late_order = make_order(s, user, net_cents=2000)
        make_user(s, role="admin")
        s.commit()

    with new_session() as s:
        real_execute = s.execute
        calls = 0

        def execute(*args: Any, **kwargs: Any) -> Any:
            nonlocal calls
            result = real_execute(*args, **kwargs)
            calls += 1
            if calls == 1:  # a webhook job commits between this statement and the next
                with new_session() as webhook:
                    pay(webhook, late_order, 2000, at=DAY + timedelta(hours=1))
                    webhook.commit()
            return result

        monkeypatch.setattr(s, "execute", execute)
        run = reconciliation.reconcile(s, DAY.date(), now=DAY + timedelta(days=1))
        s.commit()

    assert run.status == "balanced", run.summary.mismatches
    assert run.summary.counts.model_dump() == {"payments": 1, "refunds": 0, "postings": 1}
    assert count("SELECT count(*) FROM ledger_transactions") == 2  # the late one is tomorrow's run's business
    assert count("SELECT count(*) FROM audit_log WHERE action = 'ledger.reconciliation_mismatched'") == 0
