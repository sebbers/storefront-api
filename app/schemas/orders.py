"""Checkout and order shapes. Money is integer cents plus a currency."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from app.schemas.common import Address

OrderStatusName = Literal["pending", "paid", "failed", "canceled", "partially_refunded", "refunded"]
PaymentStatusName = Literal["requires_action", "processing", "succeeded", "failed", "canceled"]


class CheckoutIn(BaseModel):
    billing_address: Address


class CheckoutOut(BaseModel):
    order_number: str
    status: OrderStatusName
    client_secret: str | None  # None for a $0 order, which is paid immediately
    total_cents: int
    currency: str


class OrderStatusOut(BaseModel):
    number: str
    status: OrderStatusName
    total_cents: int
    currency: str
    paid_at: datetime | None


class OrderSummaryOut(BaseModel):
    number: str
    status: OrderStatusName
    total_cents: int
    currency: str
    item_count: int
    created_at: datetime
    paid_at: datetime | None


class OrderItemOut(BaseModel):
    id: int
    product_id: int
    product_name: str
    price_kind: Literal["one_time", "recurring", "usage"]
    unit_amount_cents: int
    quantity: int
    discount_cents: int
    tax_cents: int
    line_total_cents: int
    license_keys: list[str]  # empty unless the order is paid
    download_url: str | None  # None unless the order is paid


class PaymentOut(BaseModel):
    provider: str
    status: PaymentStatusName
    amount_cents: int
    currency: str
    failure_code: str | None
    failure_message: str | None
    created_at: datetime


class OrderDetailOut(BaseModel):
    number: str
    kind: Literal["checkout", "renewal", "redemption", "invoice"]
    status: OrderStatusName
    currency: str
    subtotal_cents: int
    discount_cents: int
    tax_cents: int
    total_cents: int
    billing_address: Address | None
    created_at: datetime
    paid_at: datetime | None
    items: list[OrderItemOut]
    payments: list[PaymentOut]
    license_keys_pending: bool  # paid, but some key-delivering items are still waiting for keys
