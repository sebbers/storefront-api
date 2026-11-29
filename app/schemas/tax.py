"""Admin tax shapes: rates with effective date ranges, the lookup cache, the tax report.

Effective ranges are `effective_from` (inclusive) and `effective_to` (exclusive; null means
open-ended), the same half-open `[from, to)` range Postgres stores, so a rate ending on
2026-07-01 and the next one starting on 2026-07-01 are adjacent, not overlapping.
Money is integer cents plus a currency.
"""

from datetime import date, datetime
from typing import Annotated, Literal, Self

from pydantic import BaseModel, Field, StringConstraints, model_validator

from app.domain.tax import MAX_RATE_BPS

Country = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z]{2}$")]
Region = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Jurisdiction = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
PostalCode = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=20)]
RateBps = Annotated[int, Field(ge=0, le=MAX_RATE_BPS, description="Basis points: 7.25% = 725")]
LookupSource = Literal["service", "postal_fallback", "table"]


class TaxRateCreate(BaseModel):
    country: Country = "US"
    region: Region = Field(description="State or region code, e.g. CA")
    jurisdiction: Jurisdiction = Field(description="Free text, e.g. a city or district")
    postal_code: PostalCode | None = Field(None, description="Set for a ZIP-level (postal fallback) rate")
    rate_bps: RateBps
    effective_from: date = Field(description="First day the rate applies (inclusive)")
    effective_to: date | None = Field(None, description="First day it no longer applies (exclusive); null = open")

    @model_validator(mode="after")
    def _range(self) -> Self:
        if self.effective_to is not None and self.effective_to <= self.effective_from:
            raise ValueError("effective_to must be after effective_from")
        return self


class TaxRateUpdate(BaseModel):
    """Any subset of fields. Send `effective_to: null` to make a rate open-ended."""

    country: Country | None = None
    region: Region | None = None
    jurisdiction: Jurisdiction | None = None
    postal_code: PostalCode | None = None
    rate_bps: RateBps | None = None
    effective_from: date | None = None
    effective_to: date | None = None


class TaxRateOut(BaseModel):
    id: int
    country: str
    region: str
    jurisdiction: str
    postal_code: str | None
    rate_bps: int
    effective_from: date | None
    effective_to: date | None
    created_at: datetime


class TaxLookupOut(BaseModel):
    id: int
    address_hash: str = Field(description="sha256 of the normalized address, hex")
    jurisdiction: str
    rate_bps: int
    source: LookupSource
    fetched_at: datetime
    expires_at: datetime = Field(description="After this the entry is ignored and looked up again")
    expired: bool


class TaxReportRow(BaseModel):
    month: date = Field(description="First day of the month (UTC) the orders were paid")
    jurisdiction: str
    currency: str
    order_count: int
    taxable_cents: int = Field(description="Line subtotals minus discounts on those lines")
    tax_cents: int = Field(description="Tax collected at sale")
    refunded_tax_cents: int = Field(description="Tax share of succeeded refunds, proportional to the refund")
    net_tax_cents: int


class TaxReport(BaseModel):
    from_date: date
    to_date: date
    rows: list[TaxReportRow]
