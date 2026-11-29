"""The database guards the ledger: a transaction that doesn't balance can't commit, and entries
can't be changed or deleted. These go around the service on purpose."""

from collections.abc import Iterator

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from app.db import new_session
from tests.factories import make_user
from tests.factories.ledger import DAY, check_balances_now, make_order, pay


def _accounts(s: Session) -> tuple[int, int]:
    s.execute(
        text(
            "INSERT INTO ledger_accounts (code, name, type) VALUES ('cash:test', 'Cash', 'asset'),"
            " ('revenue:test', 'Revenue', 'revenue') ON CONFLICT (code) DO NOTHING"
        )
    )
    ids = dict(
        s.execute(text("SELECT code, id FROM ledger_accounts WHERE code IN ('cash:test', 'revenue:test')")).all()
    )
    return int(ids["cash:test"]), int(ids["revenue:test"])


def _transaction(s: Session, source_id: int) -> int:
    return int(
        s.execute(
            text(
                "INSERT INTO ledger_transactions (description, source_type, source_id, occurred_at)"
                " VALUES ('test', 'manual', :id, :at) RETURNING id"
            ),
            {"id": source_id, "at": DAY},
        ).scalar_one()
    )


def _entry(s: Session, tx: int, account: int, cents: int) -> None:
    s.execute(
        text("INSERT INTO ledger_entries (transaction_id, account_id, amount_cents) VALUES (:t, :a, :c)"),
        {"t": tx, "a": account, "c": cents},
    )


@pytest.fixture
def committed(committed_db: None) -> Iterator[Session]:
    with new_session() as s:
        yield s


def test_unbalanced_transaction_is_rejected_at_commit(committed: Session) -> None:
    cash, revenue = _accounts(committed)
    committed.commit()
    tx = _transaction(committed, 1)
    _entry(committed, tx, cash, 1000)
    _entry(committed, tx, revenue, -999)  # each insert is fine on its own: the check is deferred
    with pytest.raises(IntegrityError, match="does not balance"):
        committed.commit()
    committed.rollback()
    assert committed.execute(text("SELECT count(*) FROM ledger_transactions")).scalar_one() == 0


def test_balanced_transaction_commits_even_if_unbalanced_midway(committed: Session) -> None:
    cash, revenue = _accounts(committed)
    tx = _transaction(committed, 2)
    _entry(committed, tx, cash, 1000)
    _entry(committed, tx, revenue, -600)
    _entry(committed, tx, revenue, -400)
    committed.commit()
    assert committed.execute(text("SELECT sum(amount_cents) FROM ledger_entries")).scalar_one() == 0


def test_unbalanced_insert_rejected_when_checked_in_a_test_transaction(db: Session) -> None:
    cash, _ = _accounts(db)
    tx = _transaction(db, 3)
    _entry(db, tx, cash, 500)
    with pytest.raises(IntegrityError, match="does not balance"):
        check_balances_now(db)


def test_zero_entries_are_rejected(db: Session) -> None:
    cash, _ = _accounts(db)
    tx = _transaction(db, 4)
    with pytest.raises(IntegrityError):
        _entry(db, tx, cash, 0)


def test_entries_cannot_be_updated(db: Session) -> None:
    payment = pay(db, make_order(db, make_user(db), net_cents=1000), 1000)
    with pytest.raises(DBAPIError, match="append-only"):
        db.execute(
            text(
                "UPDATE ledger_entries SET amount_cents = amount_cents * 2 WHERE transaction_id ="
                " (SELECT id FROM ledger_transactions WHERE source_type = 'payment' AND source_id = :p)"
            ),
            {"p": payment},
        )


def test_entries_cannot_be_deleted(db: Session) -> None:
    pay(db, make_order(db, make_user(db), net_cents=1000), 1000)
    with pytest.raises(DBAPIError, match="append-only"):
        db.execute(text("DELETE FROM ledger_entries"))


def test_a_transaction_with_entries_cannot_be_deleted(db: Session) -> None:
    pay(db, make_order(db, make_user(db), net_cents=1000), 1000)
    with pytest.raises(DBAPIError, match="append-only"):  # migration 0010's header trigger
        db.execute(text("DELETE FROM ledger_transactions"))


def test_transaction_headers_cannot_be_updated(db: Session) -> None:
    pay(db, make_order(db, make_user(db), net_cents=1000), 1000)
    with pytest.raises(DBAPIError, match="append-only"):
        db.execute(text("UPDATE ledger_transactions SET occurred_at = occurred_at - interval '1 day'"))


def test_one_transaction_per_source(db: Session) -> None:
    _transaction(db, 5)
    with pytest.raises(IntegrityError):
        _transaction(db, 5)
