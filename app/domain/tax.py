"""Sales tax math and address normalization. Pure: no database, no HTTP, no clock.

Tax is computed per line on the line's taxable amount (subtotal minus the line's share of the
discount) and rounded half-up to the cent on each line; the order's tax is the sum of the
lines. See docs/decisions/0004-tax-rounding.md for why per line and not per order.
"""

import hashlib
import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass

from app.domain.lines import PricedLine
from app.domain.money import Money

MAX_RATE_BPS = 3000  # 30%: matches the CHECK on tax_rates.rate_bps and tax_lookups.rate_bps


class TaxError(ValueError):
    pass


def line_tax_cents(subtotal_cents: int, discount_cents: int, rate_bps: int) -> int:
    """Tax on one line: (subtotal - discount) x rate, rounded half-up to the cent."""
    for name, value in (("subtotal", subtotal_cents), ("discount", discount_cents), ("rate", rate_bps)):
        if not isinstance(value, int) or isinstance(value, bool):
            raise TaxError(f"{name} must be an int")
    if subtotal_cents < 0:
        raise TaxError("subtotal can't be negative")
    if not 0 <= discount_cents <= subtotal_cents:
        raise TaxError(f"line discount {discount_cents} outside 0..{subtotal_cents}")
    if not 0 <= rate_bps <= MAX_RATE_BPS:
        raise TaxError(f"rate {rate_bps} bps outside 0..{MAX_RATE_BPS}")
    return Money(subtotal_cents - discount_cents).bps(rate_bps).cents


@dataclass(frozen=True)
class LineTaxes:
    line_tax: list[int]
    line_rate_bps: list[int | None]

    @property
    def total_cents(self) -> int:
        return sum(self.line_tax)


def tax_lines(lines: Sequence[PricedLine], line_discounts: Sequence[int], rate_bps: int | None) -> LineTaxes:
    """Per-line tax at one rate. `rate_bps=None` means no tax is collected (rates stay None)."""
    if len(line_discounts) != len(lines):
        raise TaxError(f"{len(line_discounts)} discounts for {len(lines)} lines")
    if rate_bps is None:
        return LineTaxes([0] * len(lines), [None] * len(lines))
    taxes = [
        line_tax_cents(line.subtotal_cents, discount, rate_bps)
        for line, discount in zip(lines, line_discounts, strict=True)
    ]
    return LineTaxes(taxes, [rate_bps] * len(lines))


# ---------------------------------------------------------------- addresses

_SPACES = re.compile(r"\s+")
_PUNCT = re.compile(r"[.,#'\"]")
_US_ZIP = re.compile(r"^(\d{5})(?:-?\d{4})?$")


def _clean(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).upper()
    value = _PUNCT.sub(" ", value)
    return _SPACES.sub(" ", value).strip()


def normalize_country(country: str) -> str:
    return _clean(country).replace(" ", "")


def normalize_region(region: str) -> str:
    return _clean(region)


def normalize_postal_code(country: str, postal_code: str) -> str:
    """Upper case, no spaces; a US ZIP+4 becomes its 5-digit ZIP (rates are keyed by ZIP)."""
    postal = _clean(postal_code).replace(" ", "")
    if normalize_country(country) == "US":
        match = _US_ZIP.match(postal)
        if match:
            return match.group(1)
    return postal


def normalized_address_key(line1: str, city: str, region: str, postal_code: str, country: str) -> str:
    """`LINE1|CITY|REGION|POSTAL|COUNTRY`, normalized so cosmetic differences (case, spacing,
    periods, ZIP+4) map to the same cache entry. line2 (suite, apartment) is left out on
    purpose: it never changes the tax jurisdiction."""
    return "|".join(
        (
            _clean(line1),
            _clean(city),
            normalize_region(region),
            normalize_postal_code(country, postal_code),
            normalize_country(country),
        )
    )


def address_hash(line1: str, city: str, region: str, postal_code: str, country: str) -> bytes:
    """sha256 of the normalized address key: the tax_lookups cache key."""
    return hashlib.sha256(normalized_address_key(line1, city, region, postal_code, country).encode()).digest()
