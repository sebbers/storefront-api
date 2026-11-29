"""Posting payments and refunds through the domain events, against real Postgres."""

from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, text
from sqlalchemy.orm import Session

from app.db import get_engine
from app.events import emit
from app.repositories import ledger as ledger_repo
from app.services import ledger
from tests.factories import login, make_product, make_user
from tests.factories.commerce import (
    add_to_cart,
    checkout,
    intent_object,
    make_fake,
    order_row,
    payment_row,
    provider_override,
    run_jobs,
    send_webhook,
)
from tests.factories.ledger import (
    DAY,
    audits,
    check_balances_now,
    entries,
    make_order,
    make_payment,
    make_refund,
    pay,
    refund,
    transaction_count,
)

TAX = "liability:sales_tax_payable"


@pytest.fixture
def user(db: Session) -> int:
    return make_user(db)


def test_checkout_payment_posts_cash_revenue_and_tax(db: Session, user: int) -> None:
    order = make_order(db, user, net_cents=10_000, tax_cents=725)
    payment = pay(db, order, 10_725, provider="stripe")
    assert entries(db, "payment", payment) == {"cash:stripe": 10_725, "revenue:checkout": -10_000, TAX: -725}
    check_balances_now(db)
    tx = db.execute(
        text(
            "SELECT occurred_at, description FROM ledger_transactions WHERE source_type = 'payment' AND source_id = :p"
        ),
        {"p": payment},
    ).one()
    assert tx.occurred_at == DAY  # the payment's succeeded time, not the posting time
    assert "checkout" in tx.description


@pytest.mark.parametrize(
    ("kind", "price_kinds", "revenue"),
    [
        ("checkout", ["recurring"], "revenue:subscriptions"),
        ("checkout", ["recurring", "one_time"], "revenue:checkout"),
        ("renewal", ["recurring"], "revenue:subscriptions"),
        ("invoice", ["usage"], "revenue:usage"),
    ],
)
def test_revenue_account_follows_the_order_kind(
    db: Session, user: int, kind: str, price_kinds: list[str], revenue: str
) -> None:
    order = make_order(db, user, net_cents=2000, tax_cents=150, kind=kind, price_kinds=price_kinds)
    payment = pay(db, order, 2150)
    assert entries(db, "payment", payment) == {"cash:fake": 2150, revenue: -2000, TAX: -150}
    check_balances_now(db)


def test_untaxed_payment_has_no_tax_entry(db: Session, user: int) -> None:
    payment = pay(db, make_order(db, user, net_cents=4900), 4900)
    assert entries(db, "payment", payment) == {"cash:fake": 4900, "revenue:checkout": -4900}


def test_redelivered_payment_event_posts_nothing_new(db: Session, user: int) -> None:
    order = make_order(db, user, net_cents=1000, tax_cents=80)
    payment = pay(db, order, 1080)
    for _ in range(3):
        emit(db, "payment.succeeded", payment_id=payment, order_id=order)
    assert transaction_count(db, "payment") == 1
    assert db.execute(text("SELECT count(*) FROM ledger_entries")).scalar_one() == 3
    assert ledger.post_payment(db, payment) is None


def test_payment_amount_differs_from_order_goes_to_suspense_and_is_audited(db: Session, user: int) -> None:
    order = make_order(db, user, net_cents=1000, tax_cents=80)
    payment = pay(db, order, 1000)
    assert entries(db, "payment", payment) == {"cash:fake": 1000, "revenue:checkout": -1000, TAX: -80, "suspense": 80}
    check_balances_now(db)
    (row,) = audits(db, "ledger.suspense_posted")
    assert row.entity_id == payment
    assert row.after["suspense_cents"] == 80 and row.after["order_total_cents"] == 1080


def test_matching_payment_writes_no_suspense_audit(db: Session, user: int) -> None:
    pay(db, make_order(db, user, net_cents=1000), 1000)
    assert audits(db, "ledger.suspense_posted") == []


def test_refund_debits_refunds_and_tax_by_share(db: Session, user: int) -> None:
    order = make_order(db, user, net_cents=10_000, tax_cents=725)
    payment = pay(db, order, 10_725, provider="stripe")
    refund_id = refund(db, payment, 5000)
    assert entries(db, "refund", refund_id) == {"cash:stripe": -5000, "refunds": 4662, TAX: 338}
    check_balances_now(db)


def test_partial_refunds_that_add_up_to_the_order_reverse_the_tax_exactly(db: Session, user: int) -> None:
    order = make_order(db, user, net_cents=1000, tax_cents=7)
    payment = pay(db, order, 1007)
    refunds = [refund(db, payment, amount) for amount in (333, 333, 333, 8)]
    totals: dict[str, int] = {}
    for r in refunds:
        for code, cents in entries(db, "refund", r).items():
            totals[code] = totals.get(code, 0) + cents
    assert totals == {"cash:fake": -1007, "refunds": 1000, TAX: 7}
    check_balances_now(db)


def test_redelivered_refund_event_posts_once(db: Session, user: int) -> None:
    order = make_order(db, user, net_cents=1000)
    payment = pay(db, order, 1000)
    refund_id = refund(db, payment, 400)
    emit(db, "refund.succeeded", refund_id=refund_id, payment_id=payment, order_id=order, amount_cents=400)
    assert transaction_count(db, "refund") == 1


def test_refund_event_amount_disagreeing_with_the_row_is_audited(db: Session, user: int) -> None:
    order = make_order(db, user, net_cents=1000)
    payment = pay(db, order, 1000)
    refund_id = refund(db, payment, 400, reported_cents=450)
    assert entries(db, "refund", refund_id) == {"cash:fake": -400, "refunds": 400}  # the row wins
    (row,) = audits(db, "ledger.refund_amount_mismatch")
    assert row.after == {"transaction_id": row.after["transaction_id"], "refund_cents": 400, "reported_cents": 450}


def test_posting_an_unknown_payment_raises_so_the_event_rolls_back(db: Session) -> None:
    with pytest.raises(LookupError):
        emit(db, "payment.succeeded", payment_id=999_999_999, order_id=1)
    with pytest.raises(LookupError):
        emit(db, "refund.succeeded", refund_id=999_999_999, payment_id=1, order_id=1, amount_cents=1)


def test_chart_accounts_are_created_once(db: Session, user: int) -> None:
    pay(db, make_order(db, user, net_cents=1000, tax_cents=10), 1010, provider="stripe")
    pay(db, make_order(db, user, net_cents=2000, tax_cents=20), 2020, provider="stripe")
    counts = dict(
        db.execute(
            text("SELECT code, count(*) FROM ledger_accounts WHERE code IN ('cash:stripe', :tax) GROUP BY code"),
            {"tax": TAX},
        ).all()
    )
    assert counts == {"cash:stripe": 1, TAX: 1}
    types = dict(db.execute(text("SELECT code, type FROM ledger_accounts")).all())
    assert types["cash:stripe"] == "asset" and types[TAX] == "liability"


def test_backfill_posts_history_once(db: Session, user: int) -> None:
    order = make_order(db, user, net_cents=1000, tax_cents=50)
    old_payment = make_payment(db, order, 1050)
    make_payment(db, make_order(db, user, net_cents=500), 500, status="failed")
    db.execute(
        text("INSERT INTO refunds (payment_id, amount_cents, status) VALUES (:p, 100, 'succeeded')"),
        {"p": old_payment},
    )
    first = ledger.backfill(db, actor_id=None)
    assert (first.payments_posted, first.refunds_posted) == (1, 1)
    assert entries(db, "payment", old_payment) == {"cash:fake": 1050, "revenue:checkout": -1000, TAX: -50}
    second = ledger.backfill(db, actor_id=None)
    assert (second.payments_posted, second.refunds_posted, second.transaction_ids) == (0, 0, [])
    assert len(audits(db, "ledger.backfill")) == 2
    check_balances_now(db)


def test_c1_webhook_flow_posts_the_payment_once(client: TestClient, db: Session) -> None:
    """End to end: checkout, payment_intent.succeeded delivered twice, the job run twice."""
    fake = make_fake()
    with provider_override(client, fake) as shop:
        login(shop, db, make_user(db))
        _, price = make_product(db, amount_cents=4900)
        add_to_cart(shop, price)
        number = checkout(shop)["order_number"]
        obj = intent_object(db, number)
        send_webhook(shop, fake, "payment_intent.succeeded", obj, event_id="evt_ledger_1")
        run_jobs(db)
        send_webhook(shop, fake, "payment_intent.succeeded", obj, event_id="evt_ledger_1")
        send_webhook(shop, fake, "payment_intent.succeeded", obj, event_id="evt_ledger_2")
        run_jobs(db)

    order = order_row(db, number)
    payment = payment_row(db, order.id)
    assert order.status == "paid"
    assert transaction_count(db, "payment") == 1
    cash = entries(db, "payment", payment.id)
    assert cash["cash:fake"] == order.total_cents
    assert sum(cash.values()) == 0
    check_balances_now(db)


def test_a_payment_that_has_not_succeeded_is_not_posted_and_the_event_rolls_back(db: Session, user: int) -> None:
    """An event that runs ahead of its row (payment.succeeded emitted before the status flip)
    must not book cash that hasn't arrived: posting raises, so the emitter rolls back."""
    order = make_order(db, user, net_cents=1000)
    payment = make_payment(db, order, 1000, status="processing")
    with pytest.raises(ledger.SourceNotSucceeded) as exc:
        emit(db, "payment.succeeded", payment_id=payment, order_id=order)
    assert (exc.value.source_type, exc.value.source_id, exc.value.status) == ("payment", payment, "processing")
    assert isinstance(exc.value, ValueError)
    assert transaction_count(db) == 0


@pytest.mark.parametrize("status", ["pending", "failed"])
def test_a_refund_that_has_not_succeeded_is_not_posted_and_the_event_rolls_back(
    db: Session, user: int, status: str
) -> None:
    order = make_order(db, user, net_cents=1000)
    payment = pay(db, order, 1000)
    refund_id = make_refund(db, payment, 400, status=status)
    with pytest.raises(ledger.SourceNotSucceeded):
        emit(db, "refund.succeeded", refund_id=refund_id, payment_id=payment, order_id=order, amount_cents=400)
    assert transaction_count(db, "refund") == 0
    assert entries(db, "refund", refund_id) == {}


def test_backfill_skips_bad_sources_and_posts_the_rest(db: Session, user: int, monkeypatch: pytest.MonkeyPatch) -> None:
    """One bad historical row must not stop the backfill. Two kinds of failure: a rule that
    raises before anything is written (ValueError), and one that raises after the transaction
    header was inserted (LookupError), which the per-source savepoint must undo."""
    good = make_payment(db, make_order(db, user, net_cents=1000), 1000)
    no_rule = make_payment(db, make_order(db, user, net_cents=2000, kind="invoice", price_kinds=["usage"]), 2000)
    half_written = make_payment(db, make_order(db, user, net_cents=777), 777)
    good_refund = make_refund(db, good, 100)

    real_rule, real_insert = ledger.revenue_account, ledger_repo.insert_entries

    def rule(order_kind: str, price_kinds: Any) -> str:
        if order_kind == "invoice":
            raise ValueError("no revenue account for invoices (simulated)")
        return real_rule(order_kind, price_kinds)

    def insert_entries(session: Session, tx_id: int, rows: list[ledger_repo.EntryIn]) -> None:
        if any(r.amount_cents == 777 for r in rows):
            raise LookupError("account vanished mid-posting (simulated)")
        real_insert(session, tx_id, rows)

    monkeypatch.setattr(ledger, "revenue_account", rule)
    monkeypatch.setattr(ledger_repo, "insert_entries", insert_entries)
    result = ledger.backfill(db, actor_id=None)

    assert (result.payments_posted, result.refunds_posted) == (1, 1)
    assert {(f.source_type, f.source_id) for f in result.failed} == {("payment", no_rule), ("payment", half_written)}
    assert any("simulated" in f.error for f in result.failed)
    assert entries(db, "payment", good) == {"cash:fake": 1000, "revenue:checkout": -1000}
    assert entries(db, "refund", good_refund) == {"cash:fake": -100, "refunds": 100}
    assert transaction_count(db) == 2  # no header left behind for the half-written one
    check_balances_now(db)
    (row,) = audits(db, "ledger.backfill")
    assert {f["source_id"] for f in row.after["failed"]} == {no_rule, half_written}

    monkeypatch.undo()
    again = ledger.backfill(db, actor_id=None)  # the cause is fixed: the rerun posts the rest
    assert (again.payments_posted, again.refunds_posted, again.failed) == (2, 0, [])
    assert entries(db, "payment", half_written) == {"cash:fake": 777, "revenue:checkout": -777}
    check_balances_now(db)


def test_backfill_commits_in_batches_each_audited(db: Session, user: int) -> None:
    payments = [make_payment(db, make_order(db, user, net_cents=100 * (i + 1)), 100 * (i + 1)) for i in range(5)]
    result = ledger.backfill(db, actor_id=None, batch_size=2)
    assert result.payments_posted == 5 and len(result.transaction_ids) == 5
    rows = audits(db, "ledger.backfill")
    assert [r.after["batch"] for r in rows] == [1, 2, 3]
    assert [len(r.after["transaction_ids"]) for r in rows] == [2, 2, 1]
    assert all(entries(db, "payment", p) for p in payments)


def test_account_balances_sql_has_only_the_filters_given(db: Session, user: int) -> None:
    """No `:x IS NULL OR ...` predicates (they defeat indexes): without as_of the trial balance
    doesn't touch ledger_transactions at all, and with it the filter is a plain range."""
    pay(db, make_order(db, user, net_cents=1000), 1000)
    statements: list[str] = []

    def capture(conn: Any, cursor: Any, statement: str, *args: Any) -> None:
        statements.append(statement)

    event.listen(get_engine(), "before_cursor_execute", capture)
    try:
        everything = ledger_repo.account_balances(db)
        no_filter = statements.pop()
        as_of = ledger_repo.account_balances(db, as_of=DAY + timedelta(hours=1), currency="USD")
        with_filter = statements.pop()
        none_yet = ledger_repo.account_balances(db, as_of=DAY - timedelta(days=1))
    finally:
        event.remove(get_engine(), "before_cursor_execute", capture)

    assert "ledger_transactions" not in no_filter and "IS NULL" not in no_filter
    assert "t.occurred_at <= " in with_filter and "IS NULL" not in with_filter
    assert "created_at" not in with_filter
    cash = {a.code: a.balance_cents for a in everything}["cash:fake"]
    assert cash == {a.code: a.balance_cents for a in as_of}["cash:fake"] == 1000
    assert {a.code: a.balance_cents for a in none_yet}["cash:fake"] == 0
