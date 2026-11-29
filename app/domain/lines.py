"""Types shared by pricing, discounts and tax. Pure data, no database."""

from dataclasses import dataclass, field
from typing import Literal


@dataclass(frozen=True)
class PricedLine:
    """One cart line, priced from the current active price (never from the client)."""

    price_id: int
    product_id: int
    product_name: str
    price_kind: Literal["one_time", "recurring", "usage"]
    unit_amount_cents: int
    quantity: int
    interval: str | None = None
    interval_count: int = 1
    trial_days: int = 0

    @property
    def subtotal_cents(self) -> int:
        return self.unit_amount_cents * self.quantity


@dataclass(frozen=True)
class DiscountResult:
    discount_id: int
    code: str
    line_discounts: list[int]  # cents per line, same order as the lines; sums to the total

    @property
    def total_cents(self) -> int:
        return sum(self.line_discounts)


@dataclass(frozen=True)
class TaxResult:
    line_tax: list[int]  # cents per line
    line_rate_bps: list[int | None]
    jurisdiction: str | None = None
    detail: dict[str, object] = field(default_factory=dict)

    @property
    def total_cents(self) -> int:
        return sum(self.line_tax)


def no_tax(lines: list[PricedLine]) -> TaxResult:
    return TaxResult([0] * len(lines), [None] * len(lines))
