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

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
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
                "from": c.from_unit,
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


def aggregate(aggregation: Aggregation, quantities: Iterable[int]) -> int:
    """The billable quantity of a period's events. No events = 0 for every aggregation."""
    values = list(quantities)
    if aggregation == "sum":
        return sum(values)
    if aggregation == "max":
        return max(values, default=0)
    if aggregation == "count":
        return len(values)
    raise TierError("aggregation_invalid", f"Unknown aggregation {aggregation!r}")
