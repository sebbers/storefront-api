"""Admin ledger: chart of accounts with balances, trial balance, transactions, reconciliation
runs, and the backfill and run-reconciliation actions. Admin only; actions are audited."""

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from app.auth.deps import Admin, actor_id, require_admin
from app.clock import ClockDep
from app.deps import DB
from app.schemas.common import ErrorResponse, Page
from app.schemas.ledger import (
    AccountOut,
    BackfillResult,
    ReconciliationRunIn,
    ReconciliationRunOut,
    ReconciliationStatus,
    TransactionOut,
    TrialBalanceOut,
)
from app.services import ledger as service
from app.services import reconciliation

router = APIRouter(prefix="/admin/ledger", tags=["admin", "ledger"], dependencies=[Depends(require_admin)])

ERRORS: dict[int | str, dict[str, Any]] = {401: {"model": ErrorResponse}, 403: {"model": ErrorResponse}}
INVALID: dict[int | str, dict[str, Any]] = {
    **ERRORS,
    400: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}


@router.get("/accounts", operation_id="listLedgerAccounts", response_model=list[AccountOut], responses=ERRORS)
def list_accounts(db: DB) -> list[AccountOut]:
    """The chart of accounts with each account's debits, credits and balance."""
    return service.list_accounts(db)


@router.get("/trial-balance", operation_id="getTrialBalance", response_model=TrialBalanceOut, responses=INVALID)
def trial_balance(
    db: DB,
    clock: ClockDep,
    as_of: Annotated[
        datetime | None, Query(description="Count transactions that occurred up to this time (default: all, now)")
    ] = None,
    known_at: Annotated[
        datetime | None,
        Query(description="Count only transactions posted by this time; with as_of, reproduces a past report"),
    ] = None,
    currency: Annotated[str, Query(pattern="^[A-Z]{3}$")] = "USD",
) -> TrialBalanceOut:
    """Account balances in debit and credit columns; total debits equal total credits.
    `as_of` is by when the money moved, so a backfill of older history restates past trial
    balances; add `known_at` to see one as it read at that time."""
    return service.trial_balance(db, as_of=as_of, known_at=known_at, now=clock.now(), currency=currency)


@router.get(
    "/transactions",
    operation_id="listLedgerTransactions",
    response_model=Page[TransactionOut],
    responses=INVALID,
)
def list_transactions(
    db: DB,
    source_type: Annotated[str | None, Query(pattern="^[a-z_]+$", description="payment, refund, ...")] = None,
    after: Annotated[str | None, Query(description="Cursor from the previous page's next_cursor")] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[TransactionOut]:
    """Ledger transactions with their entries, newest first."""
    return service.list_transactions(db, source_type=source_type, after=after, limit=limit)


@router.post("/backfill", operation_id="backfillLedger", response_model=BackfillResult, responses=ERRORS)
def backfill(db: DB, user: Admin) -> BackfillResult:
    """Post every succeeded payment and refund that has no ledger transaction yet. Safe to
    repeat: already posted sources are skipped. A source that can't be posted is listed in
    `failed` and the rest are still posted."""
    return service.backfill(db, actor_id=actor_id(user))


@router.get(
    "/reconciliations",
    operation_id="listReconciliationRuns",
    response_model=Page[ReconciliationRunOut],
    responses=INVALID,
)
def list_reconciliations(
    db: DB,
    status: Annotated[ReconciliationStatus | None, Query()] = None,
    after: Annotated[str | None, Query(description="Cursor from the previous page's next_cursor")] = None,
    limit: Annotated[int | None, Query(ge=1, le=100)] = None,
) -> Page[ReconciliationRunOut]:
    """Daily reconciliation runs, latest date first."""
    return reconciliation.list_runs(db, status=status, after=after, limit=limit)


@router.post(
    "/reconciliations/run",
    operation_id="runReconciliation",
    response_model=ReconciliationRunOut,
    responses=INVALID,
)
def run_reconciliation(body: ReconciliationRunIn, db: DB, user: Admin, clock: ClockDep) -> ReconciliationRunOut:
    """Reconcile one UTC day now (replacing any earlier run for that date). 400
    `date_in_future` for a day that hasn't started."""
    return reconciliation.run_now(db, body.date, now=clock.now(), actor_id=actor_id(user))
