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


# Full US state (and DC and territory) names, normalized like `_clean`, to USPS codes. Our rate
# tables key US regions by the two-letter code, so "California" must find the "CA" row.
US_REGION_CODES: dict[str, str] = {
    "ALABAMA": "AL", "ALASKA": "AK", "ARIZONA": "AZ", "ARKANSAS": "AR", "CALIFORNIA": "CA",
    "COLORADO": "CO", "CONNECTICUT": "CT", "DELAWARE": "DE", "DISTRICT OF COLUMBIA": "DC",
    "FLORIDA": "FL", "GEORGIA": "GA", "HAWAII": "HI", "IDAHO": "ID", "ILLINOIS": "IL",
    "INDIANA": "IN", "IOWA": "IA", "KANSAS": "KS", "KENTUCKY": "KY", "LOUISIANA": "LA",
    "MAINE": "ME", "MARYLAND": "MD", "MASSACHUSETTS": "MA", "MICHIGAN": "MI", "MINNESOTA": "MN",
    "MISSISSIPPI": "MS", "MISSOURI": "MO", "MONTANA": "MT", "NEBRASKA": "NE", "NEVADA": "NV",
    "NEW HAMPSHIRE": "NH", "NEW JERSEY": "NJ", "NEW MEXICO": "NM", "NEW YORK": "NY",
    "NORTH CAROLINA": "NC", "NORTH DAKOTA": "ND", "OHIO": "OH", "OKLAHOMA": "OK", "OREGON": "OR",
    "PENNSYLVANIA": "PA", "RHODE ISLAND": "RI", "SOUTH CAROLINA": "SC", "SOUTH DAKOTA": "SD",
    "TENNESSEE": "TN", "TEXAS": "TX", "UTAH": "UT", "VERMONT": "VT", "VIRGINIA": "VA",
    "WASHINGTON": "WA", "WEST VIRGINIA": "WV", "WISCONSIN": "WI", "WYOMING": "WY",
    "PUERTO RICO": "PR", "GUAM": "GU", "US VIRGIN ISLANDS": "VI", "VIRGIN ISLANDS": "VI",
    "AMERICAN SAMOA": "AS", "NORTHERN MARIANA ISLANDS": "MP",
    # Common abbreviations people type instead of the code.
    "CALIF": "CA", "CAL": "CA", "WASH": "WA", "MASS": "MA", "PENN": "PA", "TENN": "TN",
    "WASHINGTON DC": "DC", "WASHINGTON D C": "DC",
}  # fmt: skip


def normalize_region(region: str, country: str | None = None) -> str:
    """Upper case, punctuation and spacing cleaned. For the US (or when the country is not
    given), a full state name or common abbreviation becomes its USPS code."""
    cleaned = _clean(region)
    if country is None or normalize_country(country) == "US":
        return US_REGION_CODES.get(cleaned, cleaned)
    return cleaned


# The time zone whose calendar decides which rate is in force and which month a sale is
# reported in. States spanning two zones use the zone most of their population lives in.
# Anything not listed falls back to UTC.
_US_ZONES: dict[str, tuple[str, ...]] = {
    "America/New_York": (
        "CT", "DE", "DC", "FL", "GA", "IN", "KY", "ME", "MD", "MA", "MI", "NH", "NJ", "NY", "NC",
        "OH", "PA", "RI", "SC", "VT", "VA", "WV",
    ),
    "America/Chicago": (
        "AL", "AR", "IL", "IA", "KS", "LA", "MN", "MS", "MO", "NE", "ND", "OK", "SD", "TN", "TX", "WI",
    ),
    "America/Denver": ("CO", "ID", "MT", "NM", "UT", "WY"),
    "America/Phoenix": ("AZ",),
    "America/Los_Angeles": ("CA", "NV", "OR", "WA"),
    "America/Anchorage": ("AK",),
    "Pacific/Honolulu": ("HI",),
    "America/Puerto_Rico": ("PR", "VI"),
    "Pacific/Guam": ("GU", "MP"),
    "Pacific/Pago_Pago": ("AS",),
}  # fmt: skip
REGION_TZ: dict[tuple[str, str], str] = {("US", code): zone for zone, codes in _US_ZONES.items() for code in codes}
DEFAULT_TZ = "UTC"
TAX_ZONES: frozenset[str] = frozenset(REGION_TZ.values()) | {DEFAULT_TZ}


def tax_zone(country: str, region: str) -> str:
    """IANA zone of the jurisdiction for (country, region); UTC when we don't know it."""
    return REGION_TZ.get((normalize_country(country), normalize_region(region, country)), DEFAULT_TZ)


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
            normalize_region(region, country),
            normalize_postal_code(country, postal_code),
            normalize_country(country),
        )
    )


def address_hash(line1: str, city: str, region: str, postal_code: str, country: str) -> bytes:
    """sha256 of the normalized address key: the tax_lookups cache key."""
    return hashlib.sha256(normalized_address_key(line1, city, region, postal_code, country).encode()).digest()
