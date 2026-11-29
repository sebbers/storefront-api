"""Subscription and saved-card shapes. Money is integer cents plus a currency."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

SubscriptionStatusName = Literal["incomplete", "trialing", "active", "past_due", "canceled"]
IntervalName = Literal["month", "year"]


class PaymentMethodOut(BaseModel):
    id: int
    brand: str
    last4: str | None
    exp_month: int | None
    exp_year: int | None
    is_default: bool
    created_at: datetime


class PaymentMethodSummary(BaseModel):
    brand: str
    last4: str | None


class PaymentActionOut(BaseModel):
    """An off-session charge waiting for the customer (3D Secure). The frontend passes
    `client_secret` to stripe.confirmCardPayment; the provider's webhook then completes the
    payment, and the next read no longer shows it."""

    type: Literal["requires_action"] = "requires_action"
    client_secret: str
    order_number: str
    amount_cents: int
    currency: str


class SubscriptionOut(BaseModel):
    id: int
    product_id: int
    product_name: str
    price_id: int
    status: SubscriptionStatusName
    quantity: int
    unit_amount_cents: int
    currency: str
    interval: IntervalName
    interval_count: int
    current_period_start: datetime
    current_period_end: datetime
    trial_ends_at: datetime | None = Field(description="Set while trialing: when the first charge happens")
    cancel_at_period_end: bool
    canceled_at: datetime | None
    ended_at: datetime | None
    payment_method_id: int | None
    payment_method: PaymentMethodSummary | None
    has_discount: bool
    discount_periods_remaining: int | None = Field(
        description="Discounted renewals left; null with has_discount means the discount never ends"
    )
    next_charge_at: datetime | None = Field(description="Null when no charge is coming (ended or canceling)")
    next_charge_amount_cents: int | None = Field(description="Before tax")
    created_at: datetime
    payment_action: PaymentActionOut | None = Field(
        default=None,
        description="Set when this period's renewal charge needs the customer to authenticate (3D Secure)",
    )


class AdminSubscriptionOut(SubscriptionOut):
    user_id: int
    user_email: str
    retry_count: int
    next_retry_at: datetime | None
    discount_id: int | None


class SubscriptionEventOut(BaseModel):
    id: int
    from_status: SubscriptionStatusName | None
    to_status: SubscriptionStatusName
    reason: str
    order_id: int | None
    created_at: datetime


class RenewalOrderOut(BaseModel):
    id: int
    number: str
    status: Literal["pending", "paid", "failed", "canceled", "partially_refunded", "refunded"]
    total_cents: int
    currency: str
    period_start: datetime | None
    paid_at: datetime | None
    created_at: datetime


class AdminSubscriptionDetail(AdminSubscriptionOut):
    events: list[SubscriptionEventOut]
    renewal_orders: list[RenewalOrderOut]


class SubscriptionPaymentMethodIn(BaseModel):
    payment_method_id: int


class AdminCancelIn(BaseModel):
    at_period_end: bool


class SetupIntentOut(BaseModel):
    setup_intent_id: str
    client_secret: str


class PaymentMethodIn(BaseModel):
    provider_payment_method_id: str = Field(min_length=1, max_length=255)
