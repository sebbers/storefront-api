"""Posting payments and refunds to the double-entry ledger, and the admin ledger reads.

Sign convention: an entry's amount_cents is positive for a debit and negative for a credit, and
every transaction's entries sum to zero (Postgres checks it at COMMIT). Assets (cash, suspense)
and the contra-revenue `refunds` account grow with debits; revenue and liabilities grow with
credits.

    payment of 10_725 for a checkout order (10_000 net + 725 tax):
        cash:stripe                   +10_725   (debit)
        revenue:checkout              -10_000   (credit)
        liability:sales_tax_payable      -725   (credit)

    refund of 5_000 on that order (split 10_000 : 725 with largest remainders):
        cash:stripe                    -5_000   (credit)
        refunds                        +4_662   (debit)
        liability:sales_tax_payable      +338   (debit)

Posting is idempotent: one transaction per source, inserted with ON CONFLICT (source_type,
source_id) DO NOTHING, so a redelivered event, a rerun job or the backfill posts nothing new.
Posting runs inside the event's transaction, so if it fails the payment or refund rolls back
with it and is retried: the ledger never silently misses money. Only a source whose row says
`succeeded` is posted; anything else raises (and so rolls the emitter back) rather than record
money that has not moved.

Refunds of one order are posted one at a time: post_refund locks the order row (FOR UPDATE)
before reading how much of the order the ledger has already refunded, so two partial refunds
committing at once can't both split from the same basis.

The pure builders (`payment_lines`, `refund_lines`, `revenue_account`) hold the accounting
rules and are unit tested without a database.
"""

from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, cast

import structlog
from sqlalchemy.orm import Session

from app import audit
from app.db import transaction
from app.domain.money import Money
from app.errors import AppError
from app.pagination import clamp_limit, decode_cursor, encode_cursor
from app.repositories import ledger as repo
from app.repositories import orders as orders_repo
from app.repositories.ledger import AccountSpec, EntryIn
from app.schemas.common import Page
from app.schemas.ledger import (
    AccountOut,
    AccountType,
    BackfillFailure,
    BackfillResult,
    EntryOut,
    TransactionOut,
    TrialBalanceLine,
    TrialBalanceOut,
)

log = structlog.get_logger()

CASH_PREFIX = "cash:"
REVENUE_CHECKOUT = "revenue:checkout"
REVENUE_SUBSCRIPTIONS = "revenue:subscriptions"
REVENUE_USAGE = "revenue:usage"
REFUNDS = "refunds"
TAX_PAYABLE = "liability:sales_tax_payable"
SUSPENSE = "suspense"

# The fixed chart of accounts. Cash accounts are per provider and created on first use.
CHART: dict[str, AccountSpec] = {
    s.code: s
    for s in (
        AccountSpec(REVENUE_CHECKOUT, "Revenue: one-time checkout", "revenue"),
        AccountSpec(REVENUE_SUBSCRIPTIONS, "Revenue: subscriptions", "revenue"),
        AccountSpec(REVENUE_USAGE, "Revenue: usage invoices", "revenue"),
        AccountSpec(REFUNDS, "Refunds (contra-revenue)", "revenue"),
        AccountSpec(TAX_PAYABLE, "Sales tax payable", "liability"),
        AccountSpec(SUSPENSE, "Suspense: amounts that don't match", "asset"),
    )
}
# Contra accounts carry the opposite normal balance to their type.
CONTRA = frozenset({REFUNDS})

Side = Literal["debit", "credit"]


class UnbalancedPosting(ValueError):
    pass


class SourceNotSucceeded(ValueError):
    """A payment or refund was handed to the ledger before its row says `succeeded`. Raised
    (not logged) so the emitting transaction rolls back instead of booking money that hasn't
    moved; the source is posted when its row and its event agree."""

    def __init__(self, source_type: str, source_id: int, status: str) -> None:
        super().__init__(f"{source_type} {source_id} is {status!r}, not 'succeeded': not posting it")
        self.source_type = source_type
        self.source_id = source_id
        self.status = status


BACKFILL_BATCH = 500


def cash_account(provider: str) -> str:
    return f"{CASH_PREFIX}{provider}"


def account_spec(code: str) -> AccountSpec:
    if code in CHART:
        return CHART[code]
    if code.startswith(CASH_PREFIX) and len(code) > len(CASH_PREFIX):
        provider = code[len(CASH_PREFIX) :]
        return AccountSpec(code, f"Cash held at {provider}", "asset")
    raise ValueError(f"unknown ledger account {code!r}")


def normal_side(code: str, account_type: str) -> Side:
    debit_normal = account_type in ("asset", "expense")
    if code in CONTRA:
        debit_normal = not debit_normal
    return "debit" if debit_normal else "credit"


# ---------------------------------------------------------------- pure posting rules


@dataclass(frozen=True)
class Line:
    account: str
    amount_cents: int  # positive = debit, negative = credit


def balanced(lines: Sequence[Line]) -> list[Line]:
    """Drop zero lines (the schema forbids them) and check the rest sum to zero."""
    kept = [line for line in lines if line.amount_cents != 0]
    total = sum(line.amount_cents for line in kept)
    if total != 0:
        raise UnbalancedPosting(f"posting is off by {total} cents: {kept}")
    if not kept:
        raise UnbalancedPosting("posting has no entries")
    return kept


def revenue_account(order_kind: str, price_kinds: Sequence[str]) -> str:
    """Which revenue account an order's sale credits."""
    if order_kind == "checkout":
        if price_kinds and all(k == "recurring" for k in price_kinds):
            return REVENUE_SUBSCRIPTIONS
        return REVENUE_CHECKOUT
    if order_kind == "renewal":
        return REVENUE_SUBSCRIPTIONS
    if order_kind == "invoice":
        return REVENUE_USAGE
    if order_kind == "redemption":  # normally free (no payment); if one is ever charged
        return REVENUE_CHECKOUT
    raise ValueError(f"unknown order kind {order_kind!r}")


def payment_lines(
    *, provider: str, payment_cents: int, order_total_cents: int, order_tax_cents: int, revenue: str
) -> list[Line]:
    """Debit cash by what was collected, credit revenue (net of tax) and tax payable by what
    the order says. A payment that doesn't match the order total puts the difference in
    suspense, so the books still balance and someone can look at it."""
    if payment_cents <= 0:
        raise ValueError("a payment moves a positive amount")
    net = order_total_cents - order_tax_cents
    return balanced(
        [
            Line(cash_account(provider), payment_cents),
            Line(revenue, -net),
            Line(TAX_PAYABLE, -order_tax_cents),
            Line(SUSPENSE, order_total_cents - payment_cents),
        ]
    )


def refund_split(
    refund_cents: int, *, order_total_cents: int, order_tax_cents: int, already_refunded_cents: int = 0
) -> tuple[int, int]:
    """(net share, tax share) of a refund, in proportion to the order's net and tax. The
    shares always add up to the refund (largest-remainder allocation).

    The split is cumulative: allocate everything refunded so far including this refund, and
    subtract what the earlier refunds were allocated. Rounding then never drifts by more than
    a cent over many partial refunds, and refunds that add up to the order reverse its net and
    tax exactly. (Splitting each refund on its own could round up the tax share every time.)"""
    net = max(order_total_cents - order_tax_cents, 0)
    weights = [net, order_tax_cents]
    before = Money(already_refunded_cents).allocate(weights)
    after = Money(already_refunded_cents + refund_cents).allocate(weights)
    return after[0].cents - before[0].cents, after[1].cents - before[1].cents


def refund_lines(
    *, provider: str, refund_cents: int, order_total_cents: int, order_tax_cents: int, already_refunded_cents: int = 0
) -> list[Line]:
    if refund_cents <= 0:
        raise ValueError("a refund moves a positive amount")
    net_share, tax_share = refund_split(
        refund_cents,
        order_total_cents=order_total_cents,
        order_tax_cents=order_tax_cents,
        already_refunded_cents=already_refunded_cents,
    )
    return balanced(
        [
            Line(cash_account(provider), -refund_cents),
            Line(REFUNDS, net_share),
            Line(TAX_PAYABLE, tax_share),
        ]
    )


# ---------------------------------------------------------------- posting


def _account_ids(session: Session, codes: list[str]) -> dict[str, int]:
    """Ids of these accounts, creating missing ones in a short transaction of their own.

    Accounts are reference data, not part of any one posting. Creating one inside the posting
    transaction would leave an uncommitted row in the UNIQUE (code) index, and every other
    payment posting to the same new account would wait on it until that whole webhook job
    committed. Committed separately (ON CONFLICT DO NOTHING, so racing creators agree), the
    wait is a few milliseconds and only ever happens on first use."""
    ids = repo.account_ids(session, codes)
    missing = [code for code in codes if code not in ids]
    if missing:
        with transaction() as own:
            repo.ensure_accounts(own, [account_spec(code) for code in missing])
        ids = repo.account_ids(session, codes)
    return ids


def _post(
    session: Session,
    *,
    source_type: str,
    source_id: int,
    description: str,
    occurred_at: datetime,
    currency: str,
    lines: list[Line],
) -> int | None:
    """Insert one balanced transaction for this source, or nothing if it is already posted."""
    tx_id = repo.insert_transaction(
        session, description=description, source_type=source_type, source_id=source_id, occurred_at=occurred_at
    )
    if tx_id is None:
        log.info("ledger.already_posted", source_type=source_type, source_id=source_id)
        return None
    ids = _account_ids(session, [line.account for line in lines])
    repo.insert_entries(session, tx_id, [EntryIn(ids[line.account], line.amount_cents, currency) for line in lines])
    log.info("ledger.posted", source_type=source_type, source_id=source_id, transaction_id=tx_id)
    return tx_id


def post_payment(session: Session, payment_id: int) -> int | None:
    """Post a succeeded payment. Returns the new transaction id, or None if already posted."""
    payment = repo.payment_source(session, payment_id)
    if payment is None:
        raise LookupError(f"payment {payment_id} not found")
    if repo.transaction_for_source(session, "payment", payment_id) is not None:
        return None
    if payment.status != "succeeded":
        log.error("ledger.payment_not_succeeded", payment_id=payment_id, status=payment.status)
        raise SourceNotSucceeded("payment", payment_id, payment.status)
    order = orders_repo.get(session, payment.order_id)
    if order is None:
        raise LookupError(f"order {payment.order_id} not found")
    revenue = revenue_account(order.kind, repo.order_price_kinds(session, order.id))
    lines = payment_lines(
        provider=payment.provider,
        payment_cents=payment.amount_cents,
        order_total_cents=order.total_cents,
        order_tax_cents=order.tax_cents,
        revenue=revenue,
    )
    tx_id = _post(
        session,
        source_type="payment",
        source_id=payment.id,
        description=f"Payment {payment.id} for order {order.number} ({order.kind})",
        occurred_at=payment.at,
        currency=payment.currency,
        lines=lines,
    )
    if tx_id is not None and payment.amount_cents != order.total_cents:
        audit.record(
            session,
            action="ledger.suspense_posted",
            entity_type="payment",
            entity_id=payment.id,
            after={
                "transaction_id": tx_id,
                "order_id": order.id,
                "payment_cents": payment.amount_cents,
                "order_total_cents": order.total_cents,
                "suspense_cents": order.total_cents - payment.amount_cents,
            },
        )
        log.error(
            "ledger.suspense_posted",
            payment_id=payment.id,
            order_id=order.id,
            payment_cents=payment.amount_cents,
            order_total_cents=order.total_cents,
        )
    return tx_id


def post_refund(session: Session, refund_id: int, *, reported_amount_cents: int | None = None) -> int | None:
    """Post a succeeded refund. The refund row is the source of truth for the amount; if the
    event reported a different one, that is audited.

    The order row is locked first, so refunds of one order post one after another: the next
    one waits for the previous commit and then reads it in `posted_refunds_cents` (READ
    COMMITTED takes a fresh snapshot per statement), keeping the cumulative tax split exact."""
    refund = repo.refund_source(session, refund_id)
    if refund is None:
        raise LookupError(f"refund {refund_id} not found")
    order = orders_repo.lock(session, refund.order_id)
    if order is None:
        raise LookupError(f"order {refund.order_id} not found")
    if repo.transaction_for_source(session, "refund", refund_id) is not None:
        return None
    if refund.status != "succeeded":
        log.error("ledger.refund_not_succeeded", refund_id=refund_id, status=refund.status)
        raise SourceNotSucceeded("refund", refund_id, refund.status)
    lines = refund_lines(
        provider=refund.provider,
        refund_cents=refund.amount_cents,
        order_total_cents=order.total_cents,
        order_tax_cents=order.tax_cents,
        already_refunded_cents=repo.posted_refunds_cents(session, order.id, exclude_refund_id=refund.id),
    )
    tx_id = _post(
        session,
        source_type="refund",
        source_id=refund.id,
        description=f"Refund {refund.id} of payment {refund.payment_id} for order {order.number}",
        occurred_at=refund.at,
        currency=refund.currency,
        lines=lines,
    )
    if tx_id is not None and reported_amount_cents is not None and reported_amount_cents != refund.amount_cents:
        audit.record(
            session,
            action="ledger.refund_amount_mismatch",
            entity_type="refund",
            entity_id=refund.id,
            after={
                "transaction_id": tx_id,
                "refund_cents": refund.amount_cents,
                "reported_cents": reported_amount_cents,
            },
        )
        log.error(
            "ledger.refund_amount_mismatch",
            refund_id=refund.id,
            refund_cents=refund.amount_cents,
            reported_cents=reported_amount_cents,
        )
    return tx_id


def _chunks(items: list[tuple[str, int]], size: int) -> Iterator[list[tuple[str, int]]]:
    if not items:
        yield []
    for i in range(0, len(items), size):
        yield items[i : i + size]


def backfill(session: Session, *, actor_id: int | None, batch_size: int = BACKFILL_BATCH) -> BackfillResult:
    """Post every succeeded payment and refund that has no transaction yet. Idempotent: a
    second run (or one racing live posting) posts nothing twice.

    Each source posts inside its own savepoint, so one bad historical row (its order is
    missing, its order kind has no revenue account, it stopped being succeeded) is rolled back
    alone and reported in `failed` while the rest post. Work is committed every `batch_size`
    sources, each batch with its own audit row, so a long history is many short transactions
    (the deferred balance trigger checks each batch at its commit) and a crash keeps the
    batches already done; rerunning picks up the rest."""
    sources = [("payment", pid) for pid in repo.unposted_payment_ids(session)]
    sources += [("refund", rid) for rid in repo.unposted_refund_ids(session)]
    posters: dict[str, Callable[[Session, int], int | None]] = {"payment": post_payment, "refund": post_refund}
    payments_posted = refunds_posted = 0
    transaction_ids: list[int] = []
    failed: list[BackfillFailure] = []
    for batch_no, batch in enumerate(_chunks(sources, max(batch_size, 1)), start=1):
        batch_tx: list[int] = []
        batch_failed: list[BackfillFailure] = []
        for source_type, source_id in batch:
            try:
                with session.begin_nested():
                    tx_id = posters[source_type](session, source_id)
            except (LookupError, ValueError) as exc:
                log.error("ledger.backfill_failed", source_type=source_type, source_id=source_id, error=str(exc))
                batch_failed.append(BackfillFailure(source_type=source_type, source_id=source_id, error=str(exc)))
                continue
            if tx_id is None:
                continue
            batch_tx.append(tx_id)
            if source_type == "payment":
                payments_posted += 1
            else:
                refunds_posted += 1
        transaction_ids += batch_tx
        failed += batch_failed
        audit.record(
            session,
            action="ledger.backfill",
            entity_type="ledger",
            entity_id=None,
            actor_id=actor_id,
            after={
                "batch": batch_no,
                "transaction_ids": batch_tx,
                "failed": [f.model_dump() for f in batch_failed],
            },
        )
        session.commit()
    return BackfillResult(
        payments_posted=payments_posted,
        refunds_posted=refunds_posted,
        transaction_ids=transaction_ids,
        failed=failed,
    )


# ---------------------------------------------------------------- admin reads


def list_accounts(session: Session) -> list[AccountOut]:
    out = []
    for a in repo.account_balances(session):
        side = normal_side(a.code, a.type)
        out.append(
            AccountOut(
                id=a.id,
                code=a.code,
                name=a.name,
                type=cast(AccountType, a.type),
                normal_side=side,
                contra=a.code in CONTRA,
                currency=a.currency,
                debits_cents=a.debits_cents,
                credits_cents=a.credits_cents,
                balance_cents=a.balance_cents,
                normal_balance_cents=a.balance_cents if side == "debit" else -a.balance_cents,
            )
        )
    return out


def trial_balance(
    session: Session, *, as_of: datetime | None, known_at: datetime | None = None, now: datetime, currency: str
) -> TrialBalanceOut:
    """Each account's balance in the debit or credit column. In a correct ledger the columns
    are equal, because every transaction sums to zero.

    `as_of` is by `occurred_at` (when the money moved), so a backfill that posts older history
    restates past trial balances. `known_at` limits it to what had been posted by then
    (`created_at`), which reproduces a trial balance exactly as it read at that time. Without
    `as_of` every posted transaction counts (postings carry their source's past time, never a
    future one) and the result is reported as of `now`."""
    lines = []
    for a in repo.account_balances(session, as_of=as_of, known_at=known_at, currency=currency):
        if a.balance_cents == 0:
            continue
        lines.append(
            TrialBalanceLine(
                code=a.code,
                name=a.name,
                type=cast(AccountType, a.type),
                debit_cents=max(a.balance_cents, 0),
                credit_cents=max(-a.balance_cents, 0),
            )
        )
    debits = sum(line.debit_cents for line in lines)
    credits = sum(line.credit_cents for line in lines)
    return TrialBalanceOut(
        as_of=as_of or now,
        known_at=known_at,
        currency=currency,
        lines=lines,
        total_debits_cents=debits,
        total_credits_cents=credits,
        balanced=debits == credits,
    )


def list_transactions(
    session: Session, *, source_type: str | None, after: str | None, limit: int | None
) -> Page[TransactionOut]:
    size = clamp_limit(limit)
    cursor = decode_cursor(after)
    before_id: int | None = None
    if cursor is not None:
        if len(cursor) != 1 or not isinstance(cursor[0], int) or isinstance(cursor[0], bool):
            raise AppError("invalid_cursor", "The pagination cursor is invalid", field="after")
        before_id = cursor[0]
    rows = repo.list_transactions(session, source_type=source_type, before_id=before_id, limit=size + 1)
    page, more = rows[:size], len(rows) > size
    entries: dict[int, list[EntryOut]] = {}
    for e in repo.entries_for(session, [t.id for t in page]):
        entries.setdefault(e.transaction_id, []).append(
            EntryOut(
                id=e.id,
                account_code=e.account_code,
                account_name=e.account_name,
                side="debit" if e.amount_cents > 0 else "credit",
                amount_cents=e.amount_cents,
                currency=e.currency,
            )
        )
    items = [
        TransactionOut(
            id=t.id,
            description=t.description,
            source_type=t.source_type,
            source_id=t.source_id,
            occurred_at=t.occurred_at,
            created_at=t.created_at,
            entries=entries.get(t.id, []),
        )
        for t in page
    ]
    return Page[TransactionOut](items=items, next_cursor=encode_cursor(page[-1].id) if more else None)
