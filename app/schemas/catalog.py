"""Catalog request/response shapes: public storefront and the admin product editor.

Money is always `amount_cents: int` plus `currency`. Slugs follow the same rule as the CHECK
constraint on `products.slug` / `categories.slug`, so a bad slug is a clean 422 here instead
of a constraint error later.
"""

from datetime import datetime
from typing import Annotated, Literal, Self

from pydantic import AfterValidator, BaseModel, Field, StringConstraints, model_validator

SLUG_PATTERN = r"^[a-z0-9]+(-[a-z0-9]+)*$"
SLUG_MAX = 100

ProductStatus = Literal["draft", "active", "archived"]
PriceKind = Literal["one_time", "recurring"]
PriceInterval = Literal["month", "year"]


def _http_url(value: str) -> str:
    if not value.startswith(("https://", "http://")):
        raise ValueError("must be an http(s) URL")
    return value


Slug = Annotated[str, StringConstraints(pattern=SLUG_PATTERN, min_length=1, max_length=SLUG_MAX)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Url = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000), AfterValidator(_http_url)]


# ---------------------------------------------------------------- shared pieces


class PriceOut(BaseModel):
    id: int
    amount_cents: int
    currency: str
    kind: PriceKind
    interval: PriceInterval | None
    interval_count: int
    trial_days: int


class AdminPriceOut(PriceOut):
    product_id: int
    active: bool
    created_at: datetime


class ImageOut(BaseModel):
    id: int
    url: str
    alt: str
    position: int


class CategoryRef(BaseModel):
    id: int
    slug: str
    name: str


# ---------------------------------------------------------------- public catalog


class CategoryOut(BaseModel):
    id: int
    slug: str
    name: str
    position: int
    product_count: int = Field(description="Active products in this category")


class ProductSummary(BaseModel):
    id: int
    slug: str
    name: str
    category: CategoryRef | None
    delivers_license_key: bool
    image: ImageOut | None = Field(description="The first image by position, if any")
    prices: list[PriceOut] = Field(description="Active prices only")


class ProductDetail(BaseModel):
    id: int
    slug: str
    name: str
    description: str = Field(description="Markdown")
    category: CategoryRef | None
    delivers_license_key: bool
    has_download: bool
    images: list[ImageOut]
    prices: list[PriceOut] = Field(description="Active prices only")


# ---------------------------------------------------------------- admin: categories


class AdminCategoryOut(BaseModel):
    id: int
    slug: str
    name: str
    position: int
    product_count: int = Field(description="Products in this category, any status")
    created_at: datetime


class CategoryCreate(BaseModel):
    slug: Slug
    name: Name
    position: int = Field(default=0, ge=0)


class CategoryUpdate(BaseModel):
    slug: Slug | None = None
    name: Name | None = None
    position: int | None = Field(default=None, ge=0)


# ---------------------------------------------------------------- admin: products


class AdminProductSummary(BaseModel):
    id: int
    slug: str
    name: str
    status: ProductStatus
    category: CategoryRef | None
    delivers_license_key: bool
    active_price_count: int
    image: ImageOut | None
    updated_at: datetime


class AdminProductOut(BaseModel):
    id: int
    slug: str
    name: str
    description: str
    status: ProductStatus
    category: CategoryRef | None
    delivers_license_key: bool
    download_url: str | None
    images: list[ImageOut]
    prices: list[AdminPriceOut] = Field(description="Every price, active and inactive, newest first")
    created_at: datetime
    updated_at: datetime


class ProductCreate(BaseModel):
    slug: Slug
    name: Name
    description: str = Field(default="", max_length=50_000)
    status: ProductStatus = "draft"
    category_id: int | None = None
    delivers_license_key: bool = False
    download_url: Url | None = None


class ProductUpdate(BaseModel):
    """Only the fields sent are changed. Send `null` for category_id or download_url to clear it."""

    slug: Slug | None = None
    name: Name | None = None
    description: str | None = Field(default=None, max_length=50_000)
    status: ProductStatus | None = None
    category_id: int | None = None
    delivers_license_key: bool | None = None
    download_url: Url | None = None

    @model_validator(mode="after")
    def _no_null_for_required(self) -> Self:
        for name in ("slug", "name", "description", "status", "delivers_license_key"):
            if name in self.model_fields_set and getattr(self, name) is None:
                raise ValueError(f"{name} can't be null")
        return self


class PriceCreate(BaseModel):
    """A new price. Prices are immutable: to change one, create a new price and deactivate the old."""

    amount_cents: int = Field(ge=0, le=100_000_000, strict=True, description="Integer cents; 4900 is $49.00")
    currency: Literal["USD"] = "USD"
    kind: PriceKind
    interval: PriceInterval | None = None
    interval_count: int = Field(default=1, ge=1, le=12)
    trial_days: int = Field(default=0, ge=0, le=365)

    @model_validator(mode="after")
    def _interval_matches_kind(self) -> Self:
        if self.kind == "recurring" and self.interval is None:
            raise ValueError("recurring prices need an interval")
        if self.kind == "one_time":
            if self.interval is not None:
                raise ValueError("one-time prices have no interval")
            if self.interval_count != 1:
                raise ValueError("one-time prices have no interval_count")
            if self.trial_days:
                raise ValueError("only recurring prices can have a trial")
        return self


class ImageCreate(BaseModel):
    url: Url
    alt: str = Field(default="", max_length=500)
    position: int | None = Field(default=None, ge=0, description="Defaults to after the last image")


# ---------------------------------------------------------------- admin: license keys


class LicenseKeysIn(BaseModel):
    keys: list[str] = Field(max_length=10_000)


class LicenseKeyLoadResult(BaseModel):
    received: int = Field(description="Non-blank keys in the request")
    inserted: int = Field(description="Keys added to the pool")
    duplicates: int = Field(description="Keys skipped: repeated in the request or already loaded (any product)")


class LicenseKeyStats(BaseModel):
    product_id: int
    free: int = Field(description="Unassigned and not revoked: available for the next order")
    assigned: int = Field(description="Assigned to an order item and not revoked")
    revoked: int
    total: int
