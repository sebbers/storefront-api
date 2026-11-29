"""Discount rules: eligibility and allocation across cart lines. Pure, no database, no clock.

Eligibility, checked in this order (the first failure is the reason reported):

  inactive                the discount is switched off
  not_started             now < starts_at (starts_at is inclusive)
  expired                 now >= ends_at (ends_at is exclusive)
  not_applicable          no line is in the discount's product scope (no scope = every product)
  minimum_not_met         the eligible lines' subtotal is below min_subtotal_cents
  limit_reached           redemption_count has reached max_redemptions
  customer_limit_reached  this customer has used it per_customer_limit times

Allocation: the discount total is computed once on the eligible subtotal (percent off rounded
half-up, or a fixed amount capped at the eligible subtotal), then spread across the eligible
lines by line subtotal with Money.allocate (largest remainder), so the per-line cents always
add up to exactly the total and no line is discounted below zero.
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal, get_args

from app.domain.lines import PricedLine
from app.domain.money import Money

Kind = Literal["percent", "amount"]
Duration = Literal["once", "repeating", "forever"]
Reason = Literal[
    "inactive",
    "not_started",
    "expired",
    "not_applicable",
    "minimum_not_met",
    "limit_reached",
    "customer_limit_reached",
]

# Column limits (int and bigint) so a valid definition never fails in Postgres.
MAX_INT = 2_147_483_647
MAX_CENTS = 100_000_000_00  # $100M: far above any sane discount, far below bigint


class DiscountIneligible(Exception):
    def __init__(self, reason: Reason):
        super().__init__(reason)
        self.reason: Reason = reason


@dataclass(frozen=True)
class DiscountRule:
    id: int
    code: str
    kind: Kind
    percent_off: int | None
    amount_off_cents: int | None
    active: bool = True
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    min_subtotal_cents: int = 0
    product_ids: frozenset[int] = field(default_factory=frozenset)  # empty = every product
    max_redemptions: int | None = None
    redemption_count: int = 0
    per_customer_limit: int | None = None


def applies_to(rule: DiscountRule, line: PricedLine) -> bool:
    return not rule.product_ids or line.product_id in rule.product_ids


def eligible_subtotal(rule: DiscountRule, lines: list[PricedLine]) -> int:
    return sum(line.subtotal_cents for line in lines if applies_to(rule, line))


def check_eligibility(
    rule: DiscountRule, lines: list[PricedLine], *, now: datetime, customer_redemptions: int = 0
) -> None:
    """Raise DiscountIneligible with the first reason the discount can't be used."""
    if not rule.active:
        raise DiscountIneligible("inactive")
    if rule.starts_at is not None and now < rule.starts_at:
        raise DiscountIneligible("not_started")
    if rule.ends_at is not None and now >= rule.ends_at:
        raise DiscountIneligible("expired")
    if not any(applies_to(rule, line) for line in lines):
        raise DiscountIneligible("not_applicable")
    if eligible_subtotal(rule, lines) < rule.min_subtotal_cents:
        raise DiscountIneligible("minimum_not_met")
    if rule.max_redemptions is not None and rule.redemption_count >= rule.max_redemptions:
        raise DiscountIneligible("limit_reached")
    if rule.per_customer_limit is not None and customer_redemptions >= rule.per_customer_limit:
        raise DiscountIneligible("customer_limit_reached")


def discount_total(rule: DiscountRule, eligible_subtotal_cents: int) -> int:
    """The whole discount for an eligible subtotal: never more than that subtotal."""
    base = Money(eligible_subtotal_cents)
    if rule.kind == "percent":
        assert rule.percent_off is not None
        total = base.percent(rule.percent_off).cents
    else:
        assert rule.amount_off_cents is not None
        total = rule.amount_off_cents
    return max(0, min(total, eligible_subtotal_cents))


def allocate(rule: DiscountRule, lines: list[PricedLine]) -> list[int]:
    """Cents off per line, in line order. Ineligible lines get 0; the parts sum to
    discount_total(eligible subtotal) and each part is within 0..line subtotal."""
    if not lines:
        return []
    eligible = [applies_to(rule, line) for line in lines]
    weights = [line.subtotal_cents if ok else 0 for line, ok in zip(lines, eligible, strict=True)]
    total = discount_total(rule, sum(weights))
    if total == 0:
        return [0] * len(lines)
    parts = [m.cents for m in Money(total).allocate(weights)]
    # Largest-remainder allocation of total <= sum(weights) can't exceed any weight; keep the
    # invariant explicit because pricing (and the order_items CHECK) depend on it.
    if any(p < 0 or p > w for p, w in zip(parts, weights, strict=True)):
        raise AssertionError(f"allocation {parts} exceeds line subtotals {weights}")
    return parts


def evaluate(rule: DiscountRule, lines: list[PricedLine], *, now: datetime, customer_redemptions: int = 0) -> list[int]:
    check_eligibility(rule, lines, now=now, customer_redemptions=customer_redemptions)
    return allocate(rule, lines)


# ---------------------------------------------------------------- definitions


class DefinitionError(ValueError):
    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field
        self.message = message


@dataclass(frozen=True)
class DiscountDefinition:
    """The editable fields of a discount, as they would be stored."""

    kind: str
    percent_off: int | None
    amount_off_cents: int | None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    max_redemptions: int | None = None
    redemption_count: int = 0
    per_customer_limit: int | None = None
    min_subtotal_cents: int = 0
    duration: str = "once"
    duration_periods: int | None = None


def check_definition(d: DiscountDefinition) -> None:
    """Mirror the discounts table's CHECK constraints, naming the offending field."""
    if d.kind not in get_args(Kind):
        raise DefinitionError("kind", "kind must be 'percent' or 'amount'")
    if d.kind == "percent":
        if d.percent_off is None:
            raise DefinitionError("percent_off", "A percent discount needs percent_off")
        if not 1 <= d.percent_off <= 100:
            raise DefinitionError("percent_off", "percent_off must be between 1 and 100")
        if d.amount_off_cents is not None:
            raise DefinitionError("amount_off_cents", "A percent discount can't have amount_off_cents")
    else:
        if d.amount_off_cents is None:
            raise DefinitionError("amount_off_cents", "An amount discount needs amount_off_cents")
        if not 0 < d.amount_off_cents <= MAX_CENTS:
            raise DefinitionError("amount_off_cents", f"amount_off_cents must be between 1 and {MAX_CENTS}")
        if d.percent_off is not None:
            raise DefinitionError("percent_off", "An amount discount can't have percent_off")
    if d.starts_at is not None and d.ends_at is not None and d.ends_at <= d.starts_at:
        raise DefinitionError("ends_at", "ends_at must be after starts_at")
    if d.max_redemptions is not None:
        if not 0 < d.max_redemptions <= MAX_INT:
            raise DefinitionError("max_redemptions", "max_redemptions must be a positive number")
        if d.max_redemptions < d.redemption_count:
            raise DefinitionError(
                "max_redemptions", f"max_redemptions can't be below the {d.redemption_count} redemptions so far"
            )
    if d.per_customer_limit is not None and not 0 < d.per_customer_limit <= MAX_INT:
        raise DefinitionError("per_customer_limit", "per_customer_limit must be a positive number")
    if not 0 <= d.min_subtotal_cents <= MAX_CENTS:
        raise DefinitionError("min_subtotal_cents", "min_subtotal_cents can't be negative")
    if d.duration not in get_args(Duration):
        raise DefinitionError("duration", "duration must be 'once', 'repeating' or 'forever'")
    if d.duration == "repeating":
        if d.duration_periods is None:
            raise DefinitionError("duration_periods", "A repeating discount needs duration_periods")
        if not 0 < d.duration_periods <= MAX_INT:
            raise DefinitionError("duration_periods", "duration_periods must be a positive number")
    elif d.duration_periods is not None:
        raise DefinitionError("duration_periods", "duration_periods only applies to a repeating discount")
