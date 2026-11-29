"""Admin refund shapes. Money is integer cents plus a currency."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

RefundStatusName = Literal["pending", "succeeded", "failed"]


class RefundIn(BaseModel):
    amount_cents: int = Field(gt=0, description="How much to refund; at most what is left of the payment")
    reason: str = Field(default="", max_length=500)


class RefundOut(BaseModel):
    """`pending` means the provider accepted it but hasn't confirmed it yet (its webhook will);
    the amount already counts against what is left."""

    id: int
    order_id: int
    payment_id: int
    amount_cents: int
    currency: str
    reason: str
    status: RefundStatusName
    provider_refund_id: str | None
    failure_message: str | None
    created_by: int | None = Field(description="The admin who issued it; null for refunds made at the provider")
    created_at: datetime
    updated_at: datetime


class OrderRefundsOut(BaseModel):
    order_id: int
    order_number: str
    order_status: Literal["pending", "paid", "failed", "canceled", "partially_refunded", "refunded"]
    currency: str
    paid_cents: int = Field(description="What the order's payment collected (0 if nothing was charged)")
    refunded_cents: int = Field(description="Succeeded refunds")
    pending_cents: int = Field(description="Refunds the provider has yet to confirm")
    remaining_cents: int = Field(description="What can still be refunded")
    items: list[RefundOut]
