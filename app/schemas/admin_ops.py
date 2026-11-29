"""Admin operations: orders, customers, webhook events, jobs and the audit log.

Money is always `*_cents: int` plus `currency`. Every list is a keyset `Page[T]`.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, JsonValue

OrderStatus = Literal["pending", "paid", "failed", "canceled", "partially_refunded", "refunded"]
OrderKind = Literal["checkout", "renewal", "redemption", "invoice"]
OrderSort = Literal["created_at", "total", "relevance"]
SortDirection = Literal["desc", "asc"]
WebhookStatus = Literal["processed", "failed", "pending"]
JobStatus = Literal["queued", "running", "succeeded", "failed", "dead"]
TimelineSource = Literal["order", "payment", "refund", "webhook", "audit"]

# ---------------------------------------------------------------- orders


class CustomerRef(BaseModel):
    id: int
    email: str
    name: str


class AdminOrderSummary(BaseModel):
    id: int
    number: str
    kind: OrderKind
    status: OrderStatus
    currency: str
    subtotal_cents: int
    discount_cents: int
    tax_cents: int
    total_cents: int
    item_count: int = Field(description="Sum of item quantities")
    customer: CustomerRef
    created_at: datetime
    paid_at: datetime | None


class AdminOrderItem(BaseModel):
    id: int
    product_id: int
    price_id: int | None
    product_name: str = Field(description="Snapshot taken when the order was created")
    price_kind: str
    unit_amount_cents: int
    quantity: int
    discount_cents: int
    tax_cents: int
    tax_rate_bps: int | None
    tax_jurisdiction: str | None
    line_total_cents: int
    delivers_license_key: bool
    download_url: str | None


class AdminPayment(BaseModel):
    id: int
    provider: str
    provider_payment_id: str
    amount_cents: int
    currency: str
    status: str
    failure_code: str | None
    failure_message: str | None
    created_at: datetime
    updated_at: datetime


class AdminRefund(BaseModel):
    id: int
    payment_id: int
    amount_cents: int
    currency: str
    reason: str
    status: str
    provider_refund_id: str | None
    failure_message: str | None
    created_by: int | None
    created_at: datetime
    updated_at: datetime


class AdminLicenseKey(BaseModel):
    id: int
    order_item_id: int
    product_id: int
    key: str
    assigned_at: datetime
    revoked_at: datetime | None


class TimelineEntry(BaseModel):
    at: datetime
    source: TimelineSource
    action: str = Field(description="e.g. order.created, payment.created, an audit action, or a webhook event type")
    entity_type: str
    entity_id: int | None
    actor_id: int | None = None
    actor_email: str | None = None
    detail: dict[str, JsonValue] = Field(default_factory=dict)


class AdminOrderDetail(AdminOrderSummary):
    billing_address: dict[str, JsonValue] | None
    tax_detail: dict[str, JsonValue] | None
    discount_id: int | None
    subscription_id: int | None
    items: list[AdminOrderItem]
    payments: list[AdminPayment]
    refunds: list[AdminRefund]
    license_keys: list[AdminLicenseKey]
    timeline: list[TimelineEntry] = Field(description="Oldest first")


# ---------------------------------------------------------------- customers


class AdminCustomerSummary(BaseModel):
    id: int
    email: str
    name: str
    role: Literal["customer", "admin"]
    email_verified: bool
    created_at: datetime
    orders_count: int = Field(description="Orders in any status")
    total_spent_cents: int = Field(description="Totals of paid orders (incl. refunded ones) minus succeeded refunds")
    currency: str


class AdminSession(BaseModel):
    id: int
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime
    ip: str | None
    user_agent: str | None


class AdminSubscription(BaseModel):
    id: int
    product_id: int
    product_name: str
    price_id: int
    quantity: int
    status: str
    current_period_start: datetime
    current_period_end: datetime
    cancel_at_period_end: bool
    canceled_at: datetime | None
    ended_at: datetime | None
    created_at: datetime


class AdminPaymentMethod(BaseModel):
    id: int
    provider: str
    brand: str
    last4: str | None
    exp_month: int | None
    exp_year: int | None
    is_default: bool
    created_at: datetime


class AdminCustomerDetail(AdminCustomerSummary):
    stripe_customer_id: str | None
    recent_orders: list[AdminOrderSummary] = Field(
        description="The 20 newest orders; page through the rest with GET /admin/orders?customer_id="
    )
    subscriptions: list[AdminSubscription]
    active_sessions: list[AdminSession]
    payment_methods: list[AdminPaymentMethod]


class SessionsRevoked(BaseModel):
    revoked: int = Field(description="How many live sessions were revoked")


class GrantIn(BaseModel):
    price_id: int


# ---------------------------------------------------------------- webhook events


class AdminWebhookEvent(BaseModel):
    id: int
    provider: str
    event_id: str
    type: str
    status: WebhookStatus
    object_id: str | None = Field(description="payload.data.object.id, e.g. the PaymentIntent id")
    received_at: datetime
    processed_at: datetime | None
    attempts: int
    last_error: str | None = Field(description="The last failure, or the review note of a processed event")


class AdminWebhookEventDetail(AdminWebhookEvent):
    payload: dict[str, JsonValue]
    replays: int = Field(description="How many times an admin has replayed this event")


class WebhookReplay(BaseModel):
    webhook_event_id: int
    job_id: int
    replay: int = Field(description="1 for the first replay of this event, 2 for the second, ...")
    dedupe_key: str


# ---------------------------------------------------------------- jobs


class AdminJob(BaseModel):
    id: int
    kind: str
    status: JobStatus
    dedupe_key: str | None
    run_at: datetime
    attempts: int
    max_attempts: int
    locked_by: str | None
    locked_until: datetime | None
    last_error: str | None
    request_id: str | None
    created_at: datetime
    updated_at: datetime
    finished_at: datetime | None


class AdminJobDetail(AdminJob):
    payload: dict[str, JsonValue] = Field(
        description="The job's payload. Secrets are redacted: a send_email job's context url/token/link is"
        " '[redacted]', since reset and verification links carry a bearer token"
    )


class JobStatusCounts(BaseModel):
    queued: int = 0
    running: int = 0
    succeeded: int = 0
    failed: int = 0
    dead: int = 0


class JobKindCounts(BaseModel):
    kind: str
    total: int
    counts: JobStatusCounts


class JobStats(BaseModel):
    total: int
    by_status: JobStatusCounts
    by_kind: list[JobKindCounts] = Field(description="Sorted by kind")
    oldest_queued_job_id: int | None = Field(description="The queued job that has been due the longest")
    oldest_queued_age_seconds: int | None = Field(description="How long it has been due (now - run_at)")


# ---------------------------------------------------------------- audit log


class AdminAuditEntry(BaseModel):
    id: int
    actor_id: int | None = Field(description="NULL for the system (jobs, webhooks, the admin MCP server)")
    actor_email: str | None
    action: str
    entity_type: str
    entity_id: int | None
    before: JsonValue
    after: JsonValue
    request_id: str | None
    created_at: datetime
