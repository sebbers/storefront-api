"""domain/pricing: per-line and order totals, discount and tax slots, validation, trial pricing."""

import pytest

from app.domain.lines import DiscountResult, PricedLine, TaxResult
from app.domain.pricing import PricingError, due_today, price_lines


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


def test_due_today_trial_line_is_free() -> None:
    trial = PricedLine(1, 1, "Pro monthly", "recurring", 1500, 2, interval="month", trial_days=14)
    today = due_today(trial)
    assert today.unit_amount_cents == 0 and today.quantity == 2 and today.trial_days == 14
    totals = price_lines([today, line(1000)])
    assert totals.total_cents == 1000
    assert totals.lines[0].trial_days == 14 and totals.lines[0].line_total_cents == 0


def test_due_today_leaves_other_lines_alone() -> None:
    plain = line(1000)
    recurring = PricedLine(1, 1, "Pro monthly", "recurring", 1500, 1, interval="month")
    assert due_today(plain) is plain
    assert due_today(recurring) is recurring
