"""Graduated tiered pricing for usage meters, and how a meter aggregates its events. Pure.

A meter's tiers are stored as JSON, e.g. 1,000 free calls, then 2 cents each up to 10,000,
then 1 cent each beyond:

    [{"up_to": 1000, "unit_cents": 0}, {"up_to": 10000, "unit_cents": 2}, {"up_to": null, "unit_cents": 1}]

Graduated (not volume) pricing: each unit is charged at the rate of the tier it falls in, so
the amount for N units is the sum over tiers of (units of N inside the tier) x unit_cents.
Crossing a boundary never reprices the units below it, which keeps the charge monotonic
(one more unit never makes the bill smaller).

Rules a valid tier list follows (checked by `parse_tiers`):
- at least one tier, at most MAX_TIERS;
- `up_to` is a positive integer or null (infinity); sorted ascending they must be strictly
  increasing, and exactly one tier, the last, is open-ended, so every quantity is priced;
- `unit_cents` is a non-negative integer (integer cents, never floats).

Aggregation turns a period's events into the quantity the tiers price:
- sum:   total of the quantities (API calls, GB transferred);
- max:   the largest single reported quantity (peak seats, peak storage);
- count: the number of events, whatever their quantity.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise
from typing import Final, Literal

Aggregation = Literal["sum", "max", "count"]
AGGREGATIONS: Final[tuple[Aggregation, ...]] = ("sum", "max", "count")

MAX_TIERS: Final = 50
# Postgres bigint: amounts are stored in bigint columns.
MAX_CENTS: Final = 2**63 - 1

_FIELDS: Final = frozenset({"up_to", "unit_cents"})


class TierError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True, slots=True)
class Tier:
    up_to: int | None  # inclusive upper bound on the cumulative quantity; None = no bound
    unit_cents: int


@dataclass(frozen=True, slots=True)
class TierCharge:
    """How many units fell into one tier and what they cost."""

    from_unit: int  # first unit (1-based) of this tier
    up_to: int | None
    unit_cents: int
    units: int
    amount_cents: int


@dataclass(frozen=True, slots=True)
class TieredAmount:
    quantity: int
    amount_cents: int
    tiers: tuple[TierCharge, ...]

    def detail_json(self) -> list[dict[str, int | None]]:
        """The breakdown stored on invoice_lines.tier_detail."""
        return [
            {
                "from_unit": c.from_unit,
                "up_to": c.up_to,
                "unit_cents": c.unit_cents,
                "units": c.units,
                "amount_cents": c.amount_cents,
            }
            for c in self.tiers
        ]


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def parse_tiers(raw: Sequence[Mapping[str, object]]) -> tuple[Tier, ...]:
    """Validate a tier list and return it sorted by up_to (open-ended last)."""
    if not raw:
        raise TierError("tiers_empty", "A meter needs at least one tier")
    if len(raw) > MAX_TIERS:
        raise TierError("tiers_too_many", f"A meter can have at most {MAX_TIERS} tiers")
    parsed: list[Tier] = []
    for i, item in enumerate(raw):
        if not isinstance(item, Mapping):
            raise TierError("tier_invalid", f"Tier {i + 1} must be an object with up_to and unit_cents")
        unknown = set(item) - _FIELDS
        if unknown:
            raise TierError("tier_field_unknown", f"Tier {i + 1} has unknown field(s): {', '.join(sorted(unknown))}")
        if "up_to" not in item:
            raise TierError("tier_up_to_missing", f"Tier {i + 1} needs up_to (null for the open-ended last tier)")
        up_to = item["up_to"]
        if up_to is not None and (not _is_int(up_to) or not isinstance(up_to, int) or up_to <= 0):
            raise TierError("tier_up_to_invalid", f"Tier {i + 1}: up_to must be a positive integer or null")
        unit_cents = item.get("unit_cents")
        if not _is_int(unit_cents) or not isinstance(unit_cents, int) or unit_cents < 0:
            raise TierError("tier_unit_cents_invalid", f"Tier {i + 1}: unit_cents must be a non-negative integer")
        parsed.append(Tier(up_to, unit_cents))

    open_ended = [t for t in parsed if t.up_to is None]
    if len(open_ended) != 1:
        raise TierError("tiers_not_open_ended", "Exactly one tier, the last, must have up_to null")
    bounded = sorted(t.up_to for t in parsed if t.up_to is not None)
    if any(a >= b for a, b in pairwise(bounded)):
        raise TierError("tiers_not_ascending", "Tier up_to values must be strictly ascending")
    return tuple(sorted(parsed, key=lambda t: (t.up_to is None, t.up_to or 0)))


def tiers_to_json(tiers: Sequence[Tier]) -> list[dict[str, int | None]]:
    return [{"up_to": t.up_to, "unit_cents": t.unit_cents} for t in tiers]


def price_tiers(tiers: Sequence[Tier], quantity: int) -> TieredAmount:
    """Graduated amount for `quantity` units. `tiers` must come from parse_tiers."""
    if not _is_int(quantity) or quantity < 0:
        raise TierError("quantity_invalid", "Quantity must be a non-negative integer")
    charges: list[TierCharge] = []
    lower = 0  # units already priced by earlier tiers
    for tier in tiers:
        upper = quantity if tier.up_to is None else min(quantity, tier.up_to)
        units = max(upper - lower, 0)
        charges.append(TierCharge(lower + 1, tier.up_to, tier.unit_cents, units, units * tier.unit_cents))
        if tier.up_to is not None:
            lower = max(lower, tier.up_to)
    amount = sum(c.amount_cents for c in charges)
    if amount > MAX_CENTS:
        raise TierError("amount_too_large", "The amount for this quantity is too large to bill")
    return TieredAmount(quantity, amount, tuple(charges))


@dataclass(frozen=True, slots=True)
class UsageTotals:
    """A period's events for one meter, summarised (in SQL: sum, max and count)."""

    total: int = 0
    peak: int = 0
    events: int = 0


def billable_quantity(aggregation: Aggregation, totals: UsageTotals) -> int:
    """The quantity the tiers price. No events = 0 for every aggregation."""
    if aggregation == "sum":
        return totals.total
    if aggregation == "max":
        return totals.peak
    if aggregation == "count":
        return totals.events
    raise TierError("aggregation_invalid", f"Unknown aggregation {aggregation!r}")


def aggregate(aggregation: Aggregation, quantities: Iterable[int]) -> int:
    """billable_quantity over raw event quantities (the in-memory twin of the SQL summary)."""
    values = list(quantities)
    return billable_quantity(aggregation, UsageTotals(sum(values), max(values, default=0), len(values)))


# ---------------------------------------------------------------- billing months
#
# A usage billing period is a calendar month in UTC: [first instant of the month, first
# instant of the next). Half-open, so an event at exactly midnight on the 1st belongs to the
# new month and no instant belongs to two periods.

_PERIOD_RE: Final = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")


@dataclass(frozen=True, slots=True, order=True)
class Period:
    year: int
    month: int

    @property
    def start(self) -> datetime:
        return datetime(self.year, self.month, 1, tzinfo=UTC)

    @property
    def end(self) -> datetime:
        return self.next().start

    def next(self) -> "Period":
        return Period(self.year + 1, 1) if self.month == 12 else Period(self.year, self.month + 1)

    def previous(self) -> "Period":
        return Period(self.year - 1, 12) if self.month == 1 else Period(self.year, self.month - 1)

    def label(self) -> str:
        return f"{self.year:04d}-{self.month:02d}"

    def __str__(self) -> str:
        return self.label()


def parse_period(value: str) -> Period:
    """'YYYY-MM' -> Period."""
    match = _PERIOD_RE.match(value)
    if match is None or int(match.group(1)) < 2000:
        raise TierError("period_invalid", "Period must look like YYYY-MM")
    return Period(int(match.group(1)), int(match.group(2)))


def period_containing(at: datetime) -> Period:
    if at.tzinfo is None:
        raise ValueError("period_containing needs an aware datetime")
    utc = at.astimezone(UTC)
    return Period(utc.year, utc.month)


# ---------------------------------------------------------------- pricing usage month by month
#
# Tiers price ONE month's usage: the free allowance and every tier boundary are per calendar
# month. An invoice can hold events from more than one month (a total too small to charge
# carried forward, or a late event for a month that was already invoiced), so each month is
# priced on its own and the line is the sum of the months.
#
# A late event's month may already be billed. Its units are priced where they fall in that
# month: after the units already billed for it, not from the first unit again. So the charge
# for a month is price(already billed + new) - price(already billed), which with graduated
# tiers is exactly the price of the new units at that month's position in the tiers.
# For `max` meters "already billed + new" is the larger of the two peaks: a late report
# below the billed peak costs nothing, one above it costs the difference.


def combine(a: UsageTotals, b: UsageTotals) -> UsageTotals:
    """The summary of two disjoint sets of events."""
    return UsageTotals(a.total + b.total, max(a.peak, b.peak), a.events + b.events)


def price_increment(tiers: Sequence[Tier], already: int, quantity: int) -> TieredAmount:
    """Graduated amount for the units `already + 1 .. quantity` (the units of `quantity` not
    priced before). `tiers` must come from parse_tiers; requires 0 <= already <= quantity."""
    if not _is_int(already) or already < 0 or not _is_int(quantity) or quantity < already:
        raise TierError("quantity_invalid", "Quantities must be non-negative and not below what was already billed")
    upto = price_tiers(tiers, quantity)
    before = price_tiers(tiers, already)
    charges = tuple(
        TierCharge(a.from_unit, a.up_to, a.unit_cents, a.units - b.units, a.amount_cents - b.amount_cents)
        for a, b in zip(upto.tiers, before.tiers, strict=True)
    )
    return TieredAmount(quantity - already, upto.amount_cents - before.amount_cents, charges)


@dataclass(frozen=True, slots=True)
class MonthUsage:
    """One meter's events in one calendar month: the ones being priced now, and those of the
    same month already on an earlier invoice."""

    period: Period
    usage: UsageTotals
    billed: UsageTotals = UsageTotals()


@dataclass(frozen=True, slots=True)
class MonthCharge:
    period: Period
    usage: UsageTotals
    already_billed: int  # billable quantity of the month's earlier invoices
    amount: TieredAmount  # amount.quantity = billable units these events add to the month

    def detail_json(self) -> dict[str, object]:
        return {
            "period": self.period.label(),
            "events": self.usage.events,
            "total": self.usage.total,
            "peak": self.usage.peak,
            "already_billed": self.already_billed,
            "quantity": self.amount.quantity,
            "amount_cents": self.amount.amount_cents,
            "tiers": self.amount.detail_json(),
        }


@dataclass(frozen=True, slots=True)
class MeterCharge:
    """A meter's line: the sum of its months."""

    quantity: int
    amount_cents: int
    events: int
    months: tuple[MonthCharge, ...]

    def detail_json(self) -> list[dict[str, object]]:
        """The breakdown stored on invoice_lines.tier_detail, one entry per month."""
        return [m.detail_json() for m in self.months]


def price_usage(tiers: Sequence[Tier], aggregation: Aggregation, months: Iterable[MonthUsage]) -> MeterCharge:
    """Price a meter's usage month by month (oldest first) against `tiers` (from parse_tiers).
    A month appearing twice is merged."""
    merged: dict[Period, MonthUsage] = {}
    for m in months:
        prev = merged.get(m.period)
        merged[m.period] = (
            m if prev is None else MonthUsage(m.period, combine(prev.usage, m.usage), combine(prev.billed, m.billed))
        )
    charges: list[MonthCharge] = []
    for period in sorted(merged):
        m = merged[period]
        already = billable_quantity(aggregation, m.billed)
        upto = billable_quantity(aggregation, combine(m.billed, m.usage))
        charges.append(MonthCharge(period, m.usage, already, price_increment(tiers, already, upto)))
    amount = sum(c.amount.amount_cents for c in charges)
    if amount > MAX_CENTS:
        raise TierError("amount_too_large", "The amount for this quantity is too large to bill")
    return MeterCharge(
        quantity=sum(c.amount.quantity for c in charges),
        amount_cents=amount,
        events=sum(c.usage.events for c in charges),
        months=tuple(charges),
    )
