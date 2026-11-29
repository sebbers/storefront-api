"""Admin ledger and reconciliation shapes. Amounts are integer cents plus a currency; an entry's
`amount_cents` is signed (positive = debit, negative = credit) and `side` says the same thing
in words."""

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field

AccountType = Literal["asset", "liability", "revenue", "expense", "equity"]
Side = Literal["debit", "credit"]
ReconciliationStatus = Literal["balanced", "mismatched"]
MismatchKind = Literal["cash_mismatch", "missing_posting", "orphan_posting", "amount_mismatch", "timing_mismatch"]


class AccountOut(BaseModel):
    id: int
    code: str = Field(examples=["cash:stripe"])
    name: str
    type: AccountType
    normal_side: Side = Field(description="The side the account grows on (contra accounts are flipped)")
    contra: bool
    currency: str
    debits_cents: int = Field(description="Sum of all debits")
    credits_cents: int = Field(description="Sum of all credits, as a positive number")
    balance_cents: int = Field(description="Debits minus credits (positive = debit balance)")
    normal_balance_cents: int = Field(description="The balance on the account's normal side")


class TrialBalanceLine(BaseModel):
    code: str
    name: str
    type: AccountType
    debit_cents: int
    credit_cents: int


class TrialBalanceOut(BaseModel):
    as_of: datetime = Field(description="Transactions that occurred at or before this time are counted")
    known_at: datetime | None = Field(
        default=None, description="If set, only transactions posted at or before this time are counted"
    )
    currency: str
    lines: list[TrialBalanceLine]
    total_debits_cents: int
    total_credits_cents: int
    balanced: bool


class EntryOut(BaseModel):
    id: int
    account_code: str
    account_name: str
    side: Side
    amount_cents: int = Field(description="Signed: positive = debit, negative = credit")
    currency: str


class TransactionOut(BaseModel):
    id: int
    description: str
    source_type: str
    source_id: int
    occurred_at: datetime
    created_at: datetime
    entries: list[EntryOut]


class BackfillFailure(BaseModel):
    source_type: Literal["payment", "refund"]
    source_id: int
    error: str = Field(description="Why this source could not be posted; nothing was posted for it")


class BackfillResult(BaseModel):
    payments_posted: int
    refunds_posted: int
    transaction_ids: list[int]
    failed: list[BackfillFailure] = Field(description="Sources skipped because posting them failed")


class ReconciliationRunIn(BaseModel):
    date: date


class ProviderCash(BaseModel):
    provider: str
    payments_cents: int = Field(description="Succeeded payments that day")
    refunds_cents: int = Field(description="Succeeded refunds that day, as a positive number")
    expected_cents: int = Field(description="payments - refunds")
    ledger_cents: int = Field(description="Net debit to cash:<provider> in the ledger that day")
    difference_cents: int = Field(description="ledger - expected")


class Mismatch(BaseModel):
    kind: MismatchKind
    message: str
    provider: str | None = None
    source_type: str | None = None
    source_id: int | None = None
    transaction_id: int | None = None
    expected_cents: int | None = None
    actual_cents: int | None = None


class ReconciliationCounts(BaseModel):
    payments: int
    refunds: int
    postings: int


class ReconciliationSummary(BaseModel):
    date: date
    window_start: datetime
    window_end: datetime
    ran_at: datetime
    providers: list[ProviderCash]
    counts: ReconciliationCounts
    mismatches: list[Mismatch]


class ReconciliationRunOut(BaseModel):
    id: int
    run_date: date
    status: ReconciliationStatus
    summary: ReconciliationSummary
    created_at: datetime
