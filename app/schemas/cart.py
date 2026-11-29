"""Cart and checkout-quote shapes. Money is integer cents plus a currency."""

from typing import Literal

from pydantic import BaseModel, Field

from app.schemas.common import Address


class CartItemIn(BaseModel):
    price_id: int
    quantity: int = Field(default=1, ge=1, le=100)


class CartItemUpdate(BaseModel):
    quantity: int = Field(ge=1, le=100)


class DiscountCodeIn(BaseModel):
    code: str = Field(min_length=1, max_length=64)


class CartDiscountError(BaseModel):
    """The stored code no longer applies (expired, minimum not met...). It is ignored in the
    totals until the customer removes it or the cart qualifies again."""

    code: str
    message: str


class CartItemOut(BaseModel):
    id: int
    price_id: int
    product_id: int
    product_name: str
    product_slug: str
    price_kind: Literal["one_time", "recurring"]
    interval: Literal["month", "year"] | None
    interval_count: int
    trial_days: int
    quantity: int
    unit_amount_cents: int = Field(description="The catalog unit price (what each period costs after a trial)")
    subtotal_cents: int = Field(description="Due today: unit price x quantity, or 0 for a line in a free trial")
    discount_cents: int
    line_total_cents: int
    available: bool = Field(description="False when the price or product is no longer sold; not in the totals")


class CartOut(BaseModel):
    items: list[CartItemOut]
    item_count: int
    subtotal_cents: int
    discount_cents: int
    total_cents: int
    currency: str
    discount_code: str | None
    discount_error: CartDiscountError | None


class QuoteIn(BaseModel):
    billing_address: Address


class QuoteLineOut(BaseModel):
    price_id: int
    product_id: int
    product_name: str
    quantity: int
    unit_amount_cents: int = Field(description="Charged today per unit: 0 for a recurring line in a free trial")
    trial_days: int = Field(description="> 0: a free trial; the first charge happens when it ends")
    subtotal_cents: int
    discount_cents: int
    tax_cents: int
    tax_rate_bps: int | None
    line_total_cents: int


class QuoteOut(BaseModel):
    lines: list[QuoteLineOut]
    subtotal_cents: int
    discount_cents: int
    tax_cents: int
    total_cents: int
    currency: str
    discount_code: str | None
    tax_jurisdiction: str | None
