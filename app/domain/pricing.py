"""Cart lines -> line totals -> order totals. Pure integer-cent math, no database.

For every line:   line_total = unit_amount * quantity - discount + tax
For the order:    total = subtotal - discount + tax

The same identities are CHECK constraints on `order_items` and `orders`; this module makes sure
we never hand Postgres numbers that would fail them. Discount and tax come in already allocated
per line (DiscountResult.line_discounts, TaxResult.line_tax) from the promotions and tax
extension points; pricing validates and combines them, it doesn't compute them.
"""

from dataclasses import dataclass, replace
from typing import Literal

from app.domain.lines import DiscountResult, PricedLine, TaxResult
from app.domain.money import Money


class PricingError(ValueError):
    pass


@dataclass(frozen=True)
class LineTotal:
    price_id: int
    product_id: int
    product_name: str
    price_kind: Literal["one_time", "recurring", "usage"]
    unit_amount_cents: int
    quantity: int
    subtotal_cents: int
    discount_cents: int
    tax_cents: int
    tax_rate_bps: int | None
    line_total_cents: int


@dataclass(frozen=True)
class OrderTotals:
    lines: tuple[LineTotal, ...]
    subtotal_cents: int
    discount_cents: int
    tax_cents: int
    total_cents: int
    currency: str = "USD"

    @property
    def has_recurring(self) -> bool:
        return any(line.price_kind == "recurring" for line in self.lines)


def price_lines(
    lines: list[PricedLine],
    discount: DiscountResult | None = None,
    tax: TaxResult | None = None,
    currency: str = "USD",
) -> OrderTotals:
    """Combine priced lines with an optional discount and tax into order totals."""
    n = len(lines)
    line_discounts = discount.line_discounts if discount is not None else [0] * n
    line_tax = tax.line_tax if tax is not None else [0] * n
    line_rates: list[int | None] = list(tax.line_rate_bps) if tax is not None else [None] * n
    if len(line_discounts) != n:
        raise PricingError(f"discount has {len(line_discounts)} lines, cart has {n}")
    if len(line_tax) != n or len(line_rates) != n:
        raise PricingError(f"tax has {len(line_tax)} lines, cart has {n}")

    totals: list[LineTotal] = []
    for line, line_discount, tax_cents, rate in zip(lines, line_discounts, line_tax, line_rates, strict=True):
        _check_int("unit_amount_cents", line.unit_amount_cents)
        _check_int("quantity", line.quantity)
        _check_int("discount", line_discount)
        _check_int("tax", tax_cents)
        if line.quantity <= 0:
            raise PricingError(f"quantity must be positive, got {line.quantity}")
        if line.unit_amount_cents < 0:
            raise PricingError("unit amount can't be negative")
        subtotal = line.unit_amount_cents * line.quantity
        if not 0 <= line_discount <= subtotal:
            raise PricingError(f"line discount {line_discount} outside 0..{subtotal}")
        if tax_cents < 0:
            raise PricingError("tax can't be negative")
        totals.append(
            LineTotal(
                price_id=line.price_id,
                product_id=line.product_id,
                product_name=line.product_name,
                price_kind=line.price_kind,
                unit_amount_cents=line.unit_amount_cents,
                quantity=line.quantity,
                subtotal_cents=subtotal,
                discount_cents=line_discount,
                tax_cents=tax_cents,
                tax_rate_bps=rate,
                line_total_cents=subtotal - line_discount + tax_cents,
            )
        )
    return _order_totals(tuple(totals), currency)


def split_units(line: LineTotal) -> list[LineTotal]:
    """Split a line of quantity N into N lines of quantity 1, spreading its discount and tax so
    the parts sum exactly to the original (Money.allocate; leftover cents go first).

    Used for products that deliver license keys: the schema allows one key per order item
    (license_keys.order_item_id is UNIQUE), so N seats become N order items."""
    if line.quantity == 1:
        return [line]
    weights = [1] * line.quantity
    discounts = Money(line.discount_cents).allocate(weights)
    taxes = Money(line.tax_cents).allocate(weights)
    parts = []
    for d, t in zip(discounts, taxes, strict=True):
        parts.append(
            replace(
                line,
                quantity=1,
                subtotal_cents=line.unit_amount_cents,
                discount_cents=d.cents,
                tax_cents=t.cents,
                line_total_cents=line.unit_amount_cents - d.cents + t.cents,
            )
        )
    return parts


def _order_totals(lines: tuple[LineTotal, ...], currency: str) -> OrderTotals:
    subtotal = sum(line.subtotal_cents for line in lines)
    discount = sum(line.discount_cents for line in lines)
    tax = sum(line.tax_cents for line in lines)
    return OrderTotals(
        lines=lines,
        subtotal_cents=subtotal,
        discount_cents=discount,
        tax_cents=tax,
        total_cents=subtotal - discount + tax,
        currency=currency,
    )


def _check_int(name: str, value: object) -> None:
    if not isinstance(value, int) or isinstance(value, bool):
        raise PricingError(f"{name} must be integer cents, got {type(value).__name__}")
