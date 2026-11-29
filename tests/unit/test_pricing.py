"""domain/pricing: per-line and order totals, discount and tax slots, validation, unit split."""

import pytest

from app.domain.lines import DiscountResult, PricedLine, TaxResult
from app.domain.pricing import PricingError, price_lines, split_units


def line(unit: int, qty: int = 1, price_id: int = 1, kind: str = "one_time") -> PricedLine:
    return PricedLine(
        price_id=price_id,
        product_id=price_id * 10,
        product_name=f"P{price_id}",
        price_kind=kind,  # type: ignore[arg-type]
        unit_amount_cents=unit,
        quantity=qty,
    )


def test_empty_cart_is_zero() -> None:
    totals = price_lines([])
    assert (totals.subtotal_cents, totals.discount_cents, totals.tax_cents, totals.total_cents) == (0, 0, 0, 0)
    assert totals.lines == ()


def test_subtotal_per_line_and_order() -> None:
    totals = price_lines([line(4900, 2, 1), line(999, 3, 2)])
    assert [lt.subtotal_cents for lt in totals.lines] == [9800, 2997]
    assert [lt.line_total_cents for lt in totals.lines] == [9800, 2997]
    assert totals.subtotal_cents == 12797
    assert totals.total_cents == 12797


def test_discount_and_tax_slots() -> None:
    lines = [line(4900, 2, 1), line(999, 3, 2)]
    discount = DiscountResult(discount_id=7, code="SAVE", line_discounts=[980, 300])
    tax = TaxResult(line_tax=[635, 200], line_rate_bps=[725, 725], jurisdiction="CA")
    totals = price_lines(lines, discount, tax)
    first, second = totals.lines
    assert (first.discount_cents, first.tax_cents, first.tax_rate_bps) == (980, 635, 725)
    assert first.line_total_cents == 4900 * 2 - 980 + 635
    assert second.line_total_cents == 999 * 3 - 300 + 200
    assert totals.discount_cents == 1280
    assert totals.tax_cents == 835
    assert totals.total_cents == totals.subtotal_cents - totals.discount_cents + totals.tax_cents
    assert totals.total_cents == sum(lt.line_total_cents for lt in totals.lines)


def test_full_discount_gives_zero_total() -> None:
    totals = price_lines([line(500)], DiscountResult(1, "FREE", [500]))
    assert totals.total_cents == 0


def test_free_price_is_allowed() -> None:
    assert price_lines([line(0)]).total_cents == 0


def test_has_recurring() -> None:
    assert not price_lines([line(100)]).has_recurring
    assert price_lines([line(100), line(900, kind="recurring", price_id=2)]).has_recurring


@pytest.mark.parametrize(
    ("lines", "discount", "tax"),
    [
        ([line(100)], DiscountResult(1, "X", [101]), None),  # more than the line
        ([line(100)], DiscountResult(1, "X", [-1]), None),
        ([line(100)], DiscountResult(1, "X", [1, 2]), None),  # wrong number of lines
        ([line(100)], None, TaxResult([1, 1], [None, None])),
        ([line(100)], None, TaxResult([-5], [None])),
        ([line(100, 0)], None, None),
        ([line(-1)], None, None),
        ([line(100)], DiscountResult(1, "X", [1.5]), None),  # type: ignore[list-item]
    ],
)
def test_invalid_inputs_raise(lines: list[PricedLine], discount: DiscountResult | None, tax: TaxResult | None) -> None:
    with pytest.raises(PricingError):
        price_lines(lines, discount, tax)


def test_float_unit_amount_rejected() -> None:
    bad = PricedLine(1, 1, "P", "one_time", 9.99, 1)  # type: ignore[arg-type]
    with pytest.raises(PricingError):
        price_lines([bad])


def test_split_units_preserves_totals() -> None:
    totals = price_lines([line(1000, 3)], DiscountResult(1, "X", [100]), TaxResult([73], [725]))
    parts = split_units(totals.lines[0])
    assert [p.quantity for p in parts] == [1, 1, 1]
    assert sum(p.discount_cents for p in parts) == 100
    assert sum(p.tax_cents for p in parts) == 73
    assert [p.discount_cents for p in parts] == [34, 33, 33]
    for p in parts:
        assert p.line_total_cents == p.unit_amount_cents * p.quantity - p.discount_cents + p.tax_cents
        assert p.tax_rate_bps == 725
    assert sum(p.line_total_cents for p in parts) == totals.lines[0].line_total_cents


def test_split_units_single_is_identity() -> None:
    lt = price_lines([line(1000)]).lines[0]
    assert split_units(lt) == [lt]
