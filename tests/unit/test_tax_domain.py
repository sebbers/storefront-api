"""Pure tax math and address normalization (app.domain.tax)."""

import hashlib

import pytest

from app.domain.lines import PricedLine
from app.domain.tax import (
    TaxError,
    address_hash,
    line_tax_cents,
    normalize_postal_code,
    normalized_address_key,
    tax_lines,
)


def line(unit: int, qty: int = 1) -> PricedLine:
    return PricedLine(
        price_id=1, product_id=1, product_name="X", price_kind="one_time", unit_amount_cents=unit, quantity=qty
    )


# ---------------------------------------------------------------- rounding


@pytest.mark.parametrize(
    ("subtotal", "discount", "bps", "expected"),
    [
        (10000, 0, 725, 725),  # $100 at 7.25% = $7.25
        (999, 0, 725, 72),  # 72.4275 -> 72
        (1000, 0, 725, 73),  # 72.5 -> 73 (half-up)
        (200, 0, 725, 15),  # 14.5 -> 15 (half-up, not banker's 14)
        (600, 0, 725, 44),  # 43.5 -> 44
        (10000, 1000, 725, 653),  # taxed after the discount: 9000 x 7.25% = 652.5 -> 653
        (10000, 10000, 725, 0),  # fully discounted line: no tax
        (12345, 0, 0, 0),  # zero rate
        (0, 0, 950, 0),
        (4900, 0, 3000, 1470),  # max rate
    ],
)
def test_line_tax_rounds_half_up(subtotal: int, discount: int, bps: int, expected: int) -> None:
    assert line_tax_cents(subtotal, discount, bps) == expected


def test_tax_is_rounded_per_line_not_per_order() -> None:
    # Three $0.10 lines at 7.25%: 0.725 each rounds to 1 cent -> 3 cents. Per order it would be
    # round(2.175) = 2 cents. See docs/decisions/0004-tax-rounding.md.
    lines = [line(10), line(10), line(10)]
    taxes = tax_lines(lines, [0, 0, 0], 725)
    assert taxes.line_tax == [1, 1, 1]
    assert taxes.total_cents == 3
    assert taxes.line_rate_bps == [725, 725, 725]


def test_quantity_is_taxed_on_the_line_total_not_per_unit() -> None:
    # 100 x $0.05 at 7.25%: per unit would be 0; on the line it's 36.25 -> 36.
    assert tax_lines([line(5, 100)], [0], 725).line_tax == [36]


def test_each_line_is_taxed_on_its_own_discount() -> None:
    taxes = tax_lines([line(10000), line(5000, 2)], [1000, 0], 950)
    assert taxes.line_tax == [855, 950]


def test_no_rate_means_no_tax_and_no_rates() -> None:
    taxes = tax_lines([line(100), line(200)], [0, 0], None)
    assert taxes.line_tax == [0, 0]
    assert taxes.line_rate_bps == [None, None]


def test_tax_lines_rejects_mismatched_discounts() -> None:
    with pytest.raises(TaxError):
        tax_lines([line(100)], [0, 0], 725)


@pytest.mark.parametrize(
    ("subtotal", "discount", "bps"),
    [(100, 101, 725), (100, -1, 725), (-1, 0, 725), (100, 0, -1), (100, 0, 3001)],
)
def test_line_tax_rejects_out_of_range_inputs(subtotal: int, discount: int, bps: int) -> None:
    with pytest.raises(TaxError):
        line_tax_cents(subtotal, discount, bps)


def test_line_tax_rejects_floats_and_bools() -> None:
    with pytest.raises(TaxError):
        line_tax_cents(100.0, 0, 725)  # type: ignore[arg-type]
    with pytest.raises(TaxError):
        line_tax_cents(100, 0, True)


# ---------------------------------------------------------------- addresses


def test_address_key_normalizes_case_spacing_and_punctuation() -> None:
    a = normalized_address_key("1  Market St.", "san francisco", "ca", "94102", "us")
    b = normalized_address_key("1 MARKET ST", "San Francisco ", " CA", "94102-1234", "US")
    assert a == b == "1 MARKET ST|SAN FRANCISCO|CA|94102|US"


def test_address_hash_is_sha256_of_the_normalized_key() -> None:
    key = normalized_address_key("1 Market St", "San Francisco", "CA", "94102", "US")
    assert address_hash("1 Market St", "San Francisco", "CA", "94102", "US") == hashlib.sha256(key.encode()).digest()


def test_different_addresses_hash_differently() -> None:
    assert address_hash("1 Market St", "SF", "CA", "94102", "US") != address_hash(
        "2 Market St", "SF", "CA", "94102", "US"
    )


@pytest.mark.parametrize(
    ("country", "postal", "expected"),
    [
        ("US", "94102", "94102"),
        ("US", "94102-1234", "94102"),
        ("US", "941021234", "94102"),
        ("us", " 94102 ", "94102"),
        ("CA", "k1a 0b1", "K1A0B1"),  # non-US postal codes are kept whole
        ("US", "", ""),
    ],
)
def test_postal_code_normalization(country: str, postal: str, expected: str) -> None:
    assert normalize_postal_code(country, postal) == expected
