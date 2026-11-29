"""Request and response shapes for discounts and redeem codes. Money is integer cents plus a
currency; never floats."""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, Field, StringConstraints, model_validator

from app.domain.discounts import MAX_CENTS, MAX_INT

DiscountCode = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
]
Cents = Annotated[int, Field(strict=True, ge=0, le=MAX_CENTS)]
PositiveCents = Annotated[int, Field(strict=True, gt=0, le=MAX_CENTS)]
PositiveInt = Annotated[int, Field(strict=True, gt=0, le=MAX_INT)]
Percent = Annotated[int, Field(strict=True, ge=1, le=100)]
ProductIds = Annotated[list[int], Field(max_length=1000)]
DiscountKind = Literal["percent", "amount"]
DiscountDuration = Literal["once", "repeating", "forever"]


# ---------------------------------------------------------------- discounts


class DiscountCreate(BaseModel):
    code: DiscountCode = Field(description="Case-insensitive; letters, digits, - and _")
    kind: DiscountKind
    percent_off: Percent | None = Field(None, description="Required when kind is percent")
    amount_off_cents: PositiveCents | None = Field(None, description="Required when kind is amount")
    starts_at: AwareDatetime | None = None
    ends_at: AwareDatetime | None = Field(None, description="Exclusive; must be after starts_at")
    max_redemptions: PositiveInt | None = Field(None, description="Global cap; null = unlimited")
    per_customer_limit: PositiveInt | None = None
    min_subtotal_cents: Cents = Field(0, description="Minimum subtotal of the eligible lines")
    duration: DiscountDuration = Field("once", description="For subscriptions: how many periods it applies to")
    duration_periods: PositiveInt | None = Field(None, description="Required when duration is repeating")
    active: bool = True
    product_ids: ProductIds = Field(default_factory=list, description="Empty = applies to every product")


_NOT_NULLABLE = ("code", "kind", "min_subtotal_cents", "duration", "active")


class DiscountUpdate(BaseModel):
    """Only the fields sent change. Send null to clear an optional field."""

    code: DiscountCode | None = None
    kind: DiscountKind | None = None
    percent_off: Percent | None = None
    amount_off_cents: PositiveCents | None = None
    starts_at: AwareDatetime | None = None
    ends_at: AwareDatetime | None = None
    max_redemptions: PositiveInt | None = None
    per_customer_limit: PositiveInt | None = None
    min_subtotal_cents: Cents | None = None
    duration: DiscountDuration | None = None
    duration_periods: PositiveInt | None = None
    active: bool | None = None

    @model_validator(mode="after")
    def _required_fields_not_null(self) -> "DiscountUpdate":
        for name in _NOT_NULLABLE:
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} can't be null")
        return self


class DiscountProductsIn(BaseModel):
    product_ids: ProductIds = Field(description="The full scope; empty = applies to every product")


class DiscountOut(BaseModel):
    id: int
    code: str
    kind: DiscountKind
    percent_off: int | None
    amount_off_cents: int | None
    currency: str = "USD"
    starts_at: datetime | None
    ends_at: datetime | None
    max_redemptions: int | None
    redemption_count: int
    per_customer_limit: int | None
    min_subtotal_cents: int
    duration: DiscountDuration
    duration_periods: int | None
    active: bool
    product_ids: list[int]
    created_at: datetime
    updated_at: datetime


class DiscountRedemptionOut(BaseModel):
    id: int
    user_id: int
    user_email: str
    order_id: int
    order_number: str
    created_at: datetime


# ---------------------------------------------------------------- redeem codes

CODE_FORMAT = (
    "16 Crockford base32 characters (0-9, A-Z without I, L, O, U; 80 random bits) in four groups"
    " of four: ABCD-EFGH-JKMN-PQRS (19 characters with dashes)"
)


class RedeemIn(BaseModel):
    code: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)] = Field(
        description=f"{CODE_FORMAT}. Input is forgiving: case, spaces and dashes are ignored,"
        " O reads as 0, I and L as 1"
    )


class RedeemOut(BaseModel):
    code: str = Field(description=f"The canonical form: {CODE_FORMAT}")
    order_number: str
    order_status: str
    product_id: int
    product_name: str
    price_id: int
    price_kind: Literal["one_time", "recurring", "usage"]
    redeemed_at: datetime


class RedeemBatchIn(BaseModel):
    price_id: int
    count: Annotated[int, Field(strict=True, ge=1, le=10_000)]
    batch: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)] = Field(
        description="A label, e.g. the reseller and date"
    )


class RedeemBatchOut(BaseModel):
    batch: str
    price_id: int
    product_name: str
    count: int
    codes: list[str] = Field(description=f"Each code: {CODE_FORMAT}")


class RedeemCodeOut(BaseModel):
    id: int
    code: str = Field(description=CODE_FORMAT)
    batch: str
    price_id: int
    product_id: int
    product_name: str
    redeemed: bool
    redeemed_by: int | None
    redeemed_by_email: str | None
    redeemed_at: datetime | None
    order_number: str | None
    created_at: datetime
