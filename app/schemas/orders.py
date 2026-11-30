"""Checkout and order shapes. Money is integer cents plus a currency."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.common import Address

OrderStatusName = Literal["pending", "paid", "failed", "canceled", "partially_refunded", "refunded"]
PaymentStatusName = Literal["requires_action", "processing", "succeeded", "failed", "canceled"]
RefundStatusName = Literal["pending", "succeeded", "failed"]


class CheckoutIn(BaseModel):
    billing_address: Address


class CheckoutOut(BaseModel):
    """What the frontend confirms, by `mode`:

    - `payment`: confirm a PaymentIntent with `client_secret` (stripe.confirmPayment). The
      order is paid when the payment_intent.succeeded webhook arrives; poll the order.
    - `setup`: nothing is charged today (the order total is $0 because a subscription starts
      with a free trial), but the card is needed for the first charge when the trial ends.
      Confirm a SetupIntent with `client_secret` (stripe.confirmSetup). The order is paid when
      the setup_intent.succeeded webhook saves the card; poll the order.
    - `none`: a $0 order with nothing to charge later. It is already paid; `client_secret` is
      null.
    """

    order_number: str
    status: OrderStatusName
    mode: Literal["payment", "setup", "none"]
    client_secret: str | None = Field(description="PaymentIntent (mode payment) or SetupIntent (mode setup) secret")
    total_cents: int = Field(description="Charged today; 0 when every recurring line starts with a free trial")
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


class OrderRefundOut(BaseModel):
    """A refund of one of the order's payments, as the customer sees it."""

    amount_cents: int
    currency: str
    status: RefundStatusName
    reason: str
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
    refunds: list[OrderRefundOut]  # oldest first, every status
    license_keys_pending: bool  # paid, but some key-delivering items are still waiting for keys
