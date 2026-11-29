"""The double-entry ledger and its reconciliation runs. SQL only.

Sign convention (see docs/decisions/0006-ledger.md): `ledger_entries.amount_cents` is positive
for a debit and negative for a credit, and the entries of one transaction sum to zero. Postgres
enforces both rules: a deferred constraint trigger checks the sum at COMMIT, and another
trigger rejects every UPDATE and DELETE on entries (a correction would be a new, reversing
transaction; see the ADR for what exists today).
"""

import json
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from sqlalchemy import Row, text
from sqlalchemy.orm import Session

# ---------------------------------------------------------------- accounts


@dataclass(frozen=True)
class AccountSpec:
    code: str
    name: str
    type: str


@dataclass(frozen=True)
class AccountBalance:
    id: int
    code: str
    name: str
    type: str
    currency: str
    debits_cents: int  # sum of positive entries
    credits_cents: int  # sum of negative entries, as a positive number
    balance_cents: int  # debits - credits (debit-positive)


def account_ids(session: Session, codes: list[str]) -> dict[str, int]:
    rows = session.execute(
        text("SELECT code, id FROM ledger_accounts WHERE code = ANY(:codes)"), {"codes": codes}
    ).all()
    return {r.code: int(r.id) for r in rows}


def ensure_accounts(session: Session, specs: list[AccountSpec]) -> dict[str, int]:
    """Ids for these account codes, creating the missing ones. Creation is idempotent
    (ON CONFLICT (code) DO NOTHING), so two transactions creating the same account at once
    both end up with the one row."""
    codes = [s.code for s in specs]
    found = account_ids(session, codes)
    missing = [s for s in specs if s.code not in found]
    if missing:
        session.execute(
            text(
                """
                INSERT INTO ledger_accounts (code, name, type)
                SELECT * FROM unnest(CAST(:codes AS text[]), CAST(:names AS text[]), CAST(:types AS text[]))
                ON CONFLICT (code) DO NOTHING
                """
            ),
            {
                "codes": [s.code for s in missing],
                "names": [s.name for s in missing],
                "types": [s.type for s in missing],
            },
        )
        found = account_ids(session, codes)
    return found


def account_balances(
    session: Session,
    *,
    as_of: datetime | None = None,
    known_at: datetime | None = None,
    currency: str | None = None,
) -> list[AccountBalance]:
    """Every account with its totals. One row per (account, currency); an account with no
    entries gets one zero row in `currency` (or USD).

    `as_of` counts transactions that occurred at or before it (by `occurred_at`, the time the
    money moved); `known_at` counts only those posted (`created_at`) at or before it, so
    `as_of=X, known_at=X` reproduces the trial balance as it could be read at X even after a
    backfill posted older history. Each filter is added to the SQL only when it is given: with
    neither, the entries are summed per account without touching ledger_transactions, and a
    given filter is a plain range predicate an index can serve (no `:x IS NULL OR ...`)."""
    where: list[str] = []
    params: dict[str, Any] = {"default_currency": currency or "USD"}
    join = ""
    if as_of is not None or known_at is not None:
        join = "JOIN ledger_transactions t ON t.id = le.transaction_id"
    if as_of is not None:
        where.append("t.occurred_at <= :as_of")
        params["as_of"] = as_of
    if known_at is not None:
        where.append("t.created_at <= :known_at")
        params["known_at"] = known_at
    if currency is not None:
        where.append("le.currency = :currency")
        params["currency"] = currency
    # Only these constant fragments are spliced in; every value is a bound parameter.
    filters = f"WHERE {' AND '.join(where)}" if where else ""
    rows = session.execute(
        text(
            f"""
            SELECT a.id, a.code, a.name, a.type,
                   coalesce(e.currency, :default_currency) AS currency,
                   coalesce(e.debits, 0) AS debits,
                   coalesce(e.credits, 0) AS credits,
                   coalesce(e.balance, 0) AS balance
              FROM ledger_accounts a
              LEFT JOIN (
                    SELECT le.account_id, le.currency,
                           sum(le.amount_cents) FILTER (WHERE le.amount_cents > 0) AS debits,
                           -sum(le.amount_cents) FILTER (WHERE le.amount_cents < 0) AS credits,
                           sum(le.amount_cents) AS balance
                      FROM ledger_entries le
                      {join}
                      {filters}
                     GROUP BY le.account_id, le.currency
                   ) e ON e.account_id = a.id
             ORDER BY a.code, currency
            """
        ),
        params,
    ).all()
    return [
        AccountBalance(
            id=int(r.id),
            code=r.code,
            name=r.name,
            type=r.type,
            currency=str(r.currency).strip(),
            debits_cents=int(r.debits),
            credits_cents=int(r.credits),
            balance_cents=int(r.balance),
        )
        for r in rows
    ]


# ---------------------------------------------------------------- transactions


@dataclass(frozen=True)
class EntryIn:
    account_id: int
    amount_cents: int
    currency: str


@dataclass(frozen=True)
class Entry:
    id: int
    transaction_id: int
    account_code: str
    account_name: str
    amount_cents: int
    currency: str


@dataclass(frozen=True)
class Transaction:
    id: int
    description: str
    source_type: str
    source_id: int
    occurred_at: datetime
    created_at: datetime


def insert_transaction(
    session: Session, *, description: str, source_type: str, source_id: int, occurred_at: datetime
) -> int | None:
    """The new transaction's id, or None if this source was already posted (redelivery)."""
    row = session.execute(
        text(
            """
            INSERT INTO ledger_transactions (description, source_type, source_id, occurred_at)
            VALUES (:description, :source_type, :source_id, :occurred_at)
            ON CONFLICT (source_type, source_id) DO NOTHING
            RETURNING id
            """
        ),
        {"description": description, "source_type": source_type, "source_id": source_id, "occurred_at": occurred_at},
    ).scalar()
    return int(row) if row is not None else None


def insert_entries(session: Session, transaction_id: int, entries: list[EntryIn]) -> None:
    session.execute(
        text(
            """
            INSERT INTO ledger_entries (transaction_id, account_id, amount_cents, currency)
            SELECT :tx, * FROM unnest(CAST(:accounts AS bigint[]), CAST(:amounts AS bigint[]),
                                      CAST(:currencies AS text[]))
            """
        ),
        {
            "tx": transaction_id,
            "accounts": [e.account_id for e in entries],
            "amounts": [e.amount_cents for e in entries],
            "currencies": [e.currency for e in entries],
        },
    )


def transaction_for_source(session: Session, source_type: str, source_id: int) -> Transaction | None:
    row = session.execute(
        text(
            "SELECT id, description, source_type, source_id, occurred_at, created_at FROM ledger_transactions"
            " WHERE source_type = :t AND source_id = :id"
        ),
        {"t": source_type, "id": source_id},
    ).one_or_none()
    return _transaction(row) if row is not None else None


def _transaction(r: Row[Any]) -> Transaction:
    return Transaction(
        id=int(r.id),
        description=r.description,
        source_type=r.source_type,
        source_id=int(r.source_id),
        occurred_at=r.occurred_at,
        created_at=r.created_at,
    )


def list_transactions(
    session: Session, *, source_type: str | None, before_id: int | None, limit: int
) -> list[Transaction]:
    """Newest first, keyset on id."""
    rows = session.execute(
        text(
            """
            SELECT id, description, source_type, source_id, occurred_at, created_at
              FROM ledger_transactions
             WHERE (CAST(:source_type AS text) IS NULL OR source_type = :source_type)
               AND (CAST(:before AS bigint) IS NULL OR id < :before)
             ORDER BY id DESC
             LIMIT :limit
            """
        ),
        {"source_type": source_type, "before": before_id, "limit": limit},
    ).all()
    return [_transaction(r) for r in rows]


def entries_for(session: Session, transaction_ids: list[int]) -> list[Entry]:
    rows = session.execute(
        text(
            """
            SELECT e.id, e.transaction_id, a.code, a.name, e.amount_cents, e.currency
              FROM ledger_entries e JOIN ledger_accounts a ON a.id = e.account_id
             WHERE e.transaction_id = ANY(:ids)
             ORDER BY e.transaction_id, e.id
            """
        ),
        {"ids": transaction_ids},
    ).all()
    return [
        Entry(
            id=int(r.id),
            transaction_id=int(r.transaction_id),
            account_code=r.code,
            account_name=r.name,
            amount_cents=int(r.amount_cents),
            currency=str(r.currency).strip(),
        )
        for r in rows
    ]


# ---------------------------------------------------------------- sources (payments, refunds)


@dataclass(frozen=True)
class PaymentSource:
    id: int
    order_id: int
    provider: str
    amount_cents: int
    currency: str
    status: str
    at: datetime  # when it last changed status: the succeeded time for a succeeded payment


@dataclass(frozen=True)
class RefundSource:
    id: int
    payment_id: int
    order_id: int
    provider: str
    amount_cents: int
    currency: str
    status: str
    at: datetime


def payment_source(session: Session, payment_id: int) -> PaymentSource | None:
    row = session.execute(
        text("SELECT id, order_id, provider, amount_cents, currency, status, updated_at FROM payments WHERE id = :id"),
        {"id": payment_id},
    ).one_or_none()
    if row is None:
        return None
    return PaymentSource(
        id=int(row.id),
        order_id=int(row.order_id),
        provider=row.provider,
        amount_cents=int(row.amount_cents),
        currency=str(row.currency).strip(),
        status=row.status,
        at=row.updated_at,
    )


def refund_source(session: Session, refund_id: int) -> RefundSource | None:
    row = session.execute(
        text(
            """
            SELECT r.id, r.payment_id, p.order_id, p.provider, r.amount_cents, p.currency, r.status, r.updated_at
              FROM refunds r JOIN payments p ON p.id = r.payment_id
             WHERE r.id = :id
            """
        ),
        {"id": refund_id},
    ).one_or_none()
    if row is None:
        return None
    return RefundSource(
        id=int(row.id),
        payment_id=int(row.payment_id),
        order_id=int(row.order_id),
        provider=row.provider,
        amount_cents=int(row.amount_cents),
        currency=str(row.currency).strip(),
        status=row.status,
        at=row.updated_at,
    )


def order_price_kinds(session: Session, order_id: int) -> list[str]:
    return [
        str(k)
        for k in session.execute(
            text("SELECT price_kind FROM order_items WHERE order_id = :id ORDER BY id"), {"id": order_id}
        ).scalars()
    ]


def posted_refunds_cents(session: Session, order_id: int, *, exclude_refund_id: int) -> int:
    """How much of this order's refunds the ledger already holds (the basis for splitting the
    next refund cumulatively)."""
    return int(
        session.execute(
            text(
                """
                SELECT coalesce(sum(r.amount_cents), 0)
                  FROM ledger_transactions t
                  JOIN refunds r ON r.id = t.source_id
                  JOIN payments p ON p.id = r.payment_id
                 WHERE t.source_type = 'refund' AND p.order_id = :order_id AND r.id <> :exclude
                """
            ),
            {"order_id": order_id, "exclude": exclude_refund_id},
        ).scalar_one()
    )


def unposted_payment_ids(session: Session) -> list[int]:
    """Succeeded payments with no ledger transaction, oldest first."""
    return [
        int(i)
        for i in session.execute(
            text(
                """
                SELECT p.id FROM payments p
                 WHERE p.status = 'succeeded'
                   AND NOT EXISTS (SELECT 1 FROM ledger_transactions t
                                    WHERE t.source_type = 'payment' AND t.source_id = p.id)
                 ORDER BY p.updated_at, p.id
                """
            )
        ).scalars()
    ]


def unposted_refund_ids(session: Session) -> list[int]:
    return [
        int(i)
        for i in session.execute(
            text(
                """
                SELECT r.id FROM refunds r
                 WHERE r.status = 'succeeded'
                   AND NOT EXISTS (SELECT 1 FROM ledger_transactions t
                                    WHERE t.source_type = 'refund' AND t.source_id = r.id)
                 ORDER BY r.updated_at, r.id
                """
            )
        ).scalars()
    ]


# ---------------------------------------------------------------- reconciliation reads


@dataclass(frozen=True)
class CashSource:
    """A succeeded payment (cash in, positive) or refund (cash out, negative)."""

    source_type: str
    source_id: int
    provider: str
    cash_cents: int
    at: datetime


@dataclass(frozen=True)
class Posting:
    """A ledger transaction, its net cash movement per provider, and the state of its source."""

    transaction_id: int
    source_type: str
    source_id: int
    occurred_at: datetime
    cash_cents: dict[str, int]  # provider -> net debit to cash:<provider>
    source_status: str | None  # None: the source row doesn't exist (or isn't a payment/refund)
    source_at: datetime | None


def reconciliation_snapshot(
    session: Session, *, start: datetime, end: datetime
) -> tuple[list[CashSource], list[Posting]]:
    """The day's succeeded payments and refunds, and the ledger transactions to compare them
    with, read in ONE statement so both come from the same snapshot.

    Two statements under READ COMMITTED would each see their own snapshot: a webhook that
    commits between them shows up as a source with no posting (or a posting with no source),
    a false mismatch that audits and emails every admin.

    Sources: payments and refunds that succeeded in [start, end), by their last status change.
    Postings: transactions that occurred in [start, end), plus the ones for those sources
    whatever day they occurred on, each with its net cash movement per provider and its
    source's current state. The two halves are a UNION rather than one `range OR key IN (...)`
    predicate, so the key half uses UNIQUE (source_type, source_id) and the range half can use
    an index on occurred_at."""
    rows = session.execute(
        text(
            """
            WITH src AS (
                SELECT CAST('payment' AS text) AS source_type, p.id AS source_id, p.provider,
                       p.amount_cents AS cash, p.updated_at AS at
                  FROM payments p
                 WHERE p.status = 'succeeded' AND p.updated_at >= :start AND p.updated_at < :end
                UNION ALL
                SELECT 'refund', r.id, p.provider, -r.amount_cents, r.updated_at
                  FROM refunds r JOIN payments p ON p.id = r.payment_id
                 WHERE r.status = 'succeeded' AND r.updated_at >= :start AND r.updated_at < :end
            ),
            tx AS (
                SELECT t.id FROM ledger_transactions t
                 WHERE t.occurred_at >= :start AND t.occurred_at < :end
                UNION
                SELECT t.id FROM src
                  JOIN ledger_transactions t ON t.source_type = src.source_type AND t.source_id = src.source_id
            )
            SELECT 'source' AS row_kind, source_type, source_id, provider, cash, at,
                   CAST(NULL AS bigint) AS transaction_id, CAST(NULL AS jsonb) AS cash_by_provider,
                   CAST(NULL AS text) AS source_status, CAST(NULL AS timestamptz) AS source_at
              FROM src
            UNION ALL
            SELECT 'posting', t.source_type, t.source_id, NULL, NULL, t.occurred_at,
                   t.id, coalesce(c.cash, '{}'::jsonb),
                   CASE t.source_type WHEN 'payment' THEN p.status WHEN 'refund' THEN r.status END,
                   CASE t.source_type WHEN 'payment' THEN p.updated_at WHEN 'refund' THEN r.updated_at END
              FROM tx
              JOIN ledger_transactions t ON t.id = tx.id
              LEFT JOIN payments p ON t.source_type = 'payment' AND p.id = t.source_id
              LEFT JOIN refunds r ON t.source_type = 'refund' AND r.id = t.source_id
              LEFT JOIN LATERAL (
                    SELECT jsonb_object_agg(x.provider, x.cents) AS cash
                      FROM (SELECT substr(a.code, 6) AS provider, sum(e.amount_cents) AS cents
                              FROM ledger_entries e JOIN ledger_accounts a ON a.id = e.account_id
                             WHERE e.transaction_id = t.id AND a.code LIKE 'cash:%'
                             GROUP BY 1) x
                   ) c ON true
            """
        ),
        {"start": start, "end": end},
    ).all()
    sources = sorted(
        (
            CashSource(r.source_type, int(r.source_id), r.provider, int(r.cash), r.at)
            for r in rows
            if r.row_kind == "source"
        ),
        key=lambda s: (s.at, s.source_type, s.source_id),
    )
    postings = sorted(
        (
            Posting(
                transaction_id=int(r.transaction_id),
                source_type=r.source_type,
                source_id=int(r.source_id),
                occurred_at=r.at,
                cash_cents={str(k): int(v) for k, v in (r.cash_by_provider or {}).items()},
                source_status=r.source_status,
                source_at=r.source_at,
            )
            for r in rows
            if r.row_kind == "posting"
        ),
        key=lambda p: p.transaction_id,
    )
    return sources, postings


# ---------------------------------------------------------------- reconciliation runs


@dataclass(frozen=True)
class Run:
    id: int
    run_date: date
    status: str
    summary: dict[str, Any]
    created_at: datetime


def _run(r: Row[Any]) -> Run:
    return Run(int(r.id), r.run_date, r.status, r.summary, r.created_at)


def upsert_run(session: Session, *, run_date: date, status: str, summary: dict[str, Any]) -> tuple[Run, str | None]:
    """Store the result for this date, replacing an earlier run of the same date. Returns the
    run and the status it had before (None for a first run)."""
    previous = session.execute(
        text("SELECT status FROM reconciliation_runs WHERE run_date = :d"), {"d": run_date}
    ).scalar()
    row = session.execute(
        text(
            """
            INSERT INTO reconciliation_runs (run_date, status, summary)
            VALUES (:d, :status, CAST(:summary AS jsonb))
            ON CONFLICT (run_date) DO UPDATE SET status = EXCLUDED.status, summary = EXCLUDED.summary
            RETURNING id, run_date, status, summary, created_at
            """
        ),
        {"d": run_date, "status": status, "summary": json.dumps(summary, default=str)},
    ).one()
    return _run(row), previous


def list_runs(session: Session, *, before: date | None, status: str | None, limit: int) -> list[Run]:
    rows = session.execute(
        text(
            """
            SELECT id, run_date, status, summary, created_at FROM reconciliation_runs
             WHERE (CAST(:before AS date) IS NULL OR run_date < :before)
               AND (CAST(:status AS text) IS NULL OR status = :status)
             ORDER BY run_date DESC
             LIMIT :limit
            """
        ),
        {"before": before, "status": status, "limit": limit},
    ).all()
    return [_run(r) for r in rows]


def admin_emails(session: Session) -> list[str]:
    return [
        str(e)
        for e in session.execute(text("SELECT email::text FROM users WHERE role = 'admin' ORDER BY id")).scalars()
    ]
