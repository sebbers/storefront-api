"""Posting payments and refunds through the domain events, against real Postgres."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.events import emit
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
