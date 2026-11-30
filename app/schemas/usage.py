"""Request and response shapes for usage metering, invoices and meters. Money is integer cents
plus a currency, quantities are integers."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from app.schemas.subscriptions import PaymentActionOut

Aggregation = Literal["sum", "max", "count"]
InvoiceStatus = Literal["draft", "open", "paid", "void", "uncollectible"]

# One event can't report more than this (bigint headroom for sums over a month).
MAX_EVENT_QUANTITY = 1_000_000_000_000
MAX_BATCH = 500

MeterKey = Annotated[str, Field(min_length=1, max_length=100, pattern=r"^[a-z0-9_.]+$", examples=["api.calls"])]
IdempotencyKey = Annotated[str, Field(min_length=8, max_length=255, examples=["evt_2026-11-29T10:00:00Z_42"])]
Period = Annotated[str, Field(pattern=r"^\d{4}-(0[1-9]|1[0-2])$", examples=["2026-10"])]


# ---------------------------------------------------------------- ingestion


class UsageEventIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    meter_key: MeterKey
    quantity: Annotated[int, Field(ge=0, le=MAX_EVENT_QUANTITY, strict=True)]
    occurred_at: AwareDatetime | None = Field(
        default=None,
        description="When the usage happened (with a timezone). Defaults to now. At most 5 minutes in the future"
        " and 35 days in the past.",
    )
    idempotency_key: IdempotencyKey = Field(
        description="Your unique id for this event. Sending the same key again returns the stored event."
    )


class UsageEventOut(BaseModel):
    id: int
    meter_key: str
    quantity: int
    occurred_at: datetime
    idempotency_key: str
    billed: bool = Field(description="True once the event is on an invoice")
    created_at: datetime


class UsageBatchIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    events: Annotated[list[UsageEventIn], Field(min_length=1, max_length=MAX_BATCH)]


class UsageBatchError(BaseModel):
    code: str
    message: str
    field: str | None = None


class UsageBatchResult(BaseModel):
    index: int = Field(description="Position of the event in the request")
    idempotency_key: str
    status: Literal["created", "duplicate", "rejected"]
    event: UsageEventOut | None = None
    error: UsageBatchError | None = None


class UsageBatchOut(BaseModel):
    created: int
    duplicates: int
    rejected: int
    results: list[UsageBatchResult]


# ---------------------------------------------------------------- account usage


class TierOut(BaseModel):
    up_to: int | None = Field(description="Inclusive upper bound of the tier; null = no bound")
    unit_cents: int


class TierChargeOut(BaseModel):
    from_unit: int
    up_to: int | None
    unit_cents: int
    units: int
    amount_cents: int


class UsageMonthOut(BaseModel):
    """One calendar month (UTC) of a meter's usage, priced with the meter's tiers on its own.
    Usually the billing period itself; earlier months appear for late events and for totals
    too small to charge that were carried forward."""

    period: str = Field(examples=["2026-10"])
    events: int
    total: int = Field(description="Sum of the events' quantities")
    peak: int = Field(description="Largest single quantity")
    already_billed: int = Field(
        description="Billable quantity of this month already on earlier invoices (late events are priced after it)"
    )
    quantity: int = Field(description="Billable units these events add to the month")
    amount_cents: int
    tiers: list[TierChargeOut]


class MeterUsageOut(BaseModel):
    meter_key: str
    meter_name: str
    product_name: str
    unit: str
    aggregation: Aggregation
    quantity: int = Field(description="Billable quantity so far (the meter's aggregation, month by month)")
    events: int
    estimated_cents: int
    tiers: list[TierOut]
    months: list[UsageMonthOut] = Field(description="Per calendar month of the events, oldest first")


class AccountUsageOut(BaseModel):
    period: str
    period_start: datetime
    period_end: datetime
    currency: str
    estimated_cents: int = Field(description="Before tax. Includes late events from earlier periods not yet billed")
    meters: list[MeterUsageOut]


# ---------------------------------------------------------------- admin: meters


class TierIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    up_to: Annotated[int, Field(gt=0, strict=True)] | None
    unit_cents: Annotated[int, Field(ge=0, strict=True)]


class MeterCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product_id: int
    key: MeterKey
    name: Annotated[str, Field(min_length=1, max_length=200)]
    unit: Annotated[str, Field(min_length=1, max_length=50, examples=["call"])]
    aggregation: Aggregation = "sum"
    tiers: Annotated[list[TierIn], Field(min_length=1, max_length=50)]
    active: bool = True


class MeterUpdate(BaseModel):
    """Every field optional. `key` is immutable: it may be sent only unchanged."""

    model_config = ConfigDict(extra="forbid")

    key: str | None = None
    product_id: int | None = None
    name: Annotated[str, Field(min_length=1, max_length=200)] | None = None
    unit: Annotated[str, Field(min_length=1, max_length=50)] | None = None
    aggregation: Aggregation | None = None
    tiers: Annotated[list[TierIn], Field(min_length=1, max_length=50)] | None = None
    active: bool | None = None


class MeterOut(BaseModel):
    id: int
    product_id: int
    product_name: str
    key: str
    name: str
    unit: str
    aggregation: Aggregation
    tiers: list[TierOut]
    active: bool
    created_at: datetime


# ---------------------------------------------------------------- admin: invoices


class InvoiceRunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    period: Period


class InvoiceRunOut(BaseModel):
    period: str
    period_start: datetime
    period_end: datetime
    customers: int = Field(description="Customers with unbilled usage up to the end of the period")
    invoices_created: int
    invoices_existing: int = Field(description="Customers whose invoice for the period already existed")
    zero_amount: int = Field(description="Invoices with nothing to charge, marked paid")
    carried_forward: int = Field(description="Customers whose total is below the card minimum: billed next period")
    charged: int
    payment_failed: int
    processing: int = Field(description="Charges the provider is still processing; its webhook finishes them")
    errors: int = Field(
        description="Customers or charges that failed (provider or unexpected errors); the next run retries them"
    )


class InvoiceSummaryOut(BaseModel):
    id: int
    user_id: int
    user_email: str
    period_start: datetime
    period_end: datetime
    status: InvoiceStatus
    subtotal_cents: int
    tax_cents: int
    total_cents: int
    currency: str
    order_number: str | None
    finalized_at: datetime | None
    created_at: datetime


class InvoiceLineOut(BaseModel):
    id: int
    meter_id: int
    meter_key: str
    meter_name: str
    unit: str
    quantity: int
    amount_cents: int
    events_count: int
    tier_detail: list[UsageMonthOut] = Field(description="Per calendar month of the billed events, oldest first")


class InvoicePaymentOut(BaseModel):
    provider: str
    status: str
    amount_cents: int
    currency: str
    failure_code: str | None
    failure_message: str | None
    created_at: datetime


class InvoiceOrderOut(BaseModel):
    number: str
    status: str
    subtotal_cents: int
    tax_cents: int
    total_cents: int
    currency: str
    paid_at: datetime | None
    payments: list[InvoicePaymentOut]


class InvoiceDetailOut(InvoiceSummaryOut):
    events_count: int
    lines: list[InvoiceLineOut]
    order: InvoiceOrderOut | None


class AccountInvoiceOut(BaseModel):
    """A usage invoice as its customer sees it."""

    id: int
    period: str = Field(description="Calendar month billed, YYYY-MM (UTC)")
    period_start: datetime
    period_end: datetime
    status: Literal["open", "paid", "void", "uncollectible"]
    subtotal_cents: int
    tax_cents: int
    total_cents: int
    currency: str
    order_number: str | None
    finalized_at: datetime | None
    next_retry_at: datetime | None = Field(description="When the next automatic charge attempt is due (open only)")
    payable: bool = Field(description="POST /account/invoices/{id}/pay can charge it (open or uncollectible)")
    payment_action: PaymentActionOut | None = Field(
        default=None, description="Set when the last charge needs the customer to authenticate (3D Secure)"
    )


class PayInvoiceOut(BaseModel):
    outcome: Literal["charged", "payment_failed", "requires_action", "processing"] = Field(
        description="requires_action: confirm `invoice.payment_action.client_secret` with stripe.confirmCardPayment"
    )
    failure_code: str | None
    failure_message: str | None
    invoice: AccountInvoiceOut
