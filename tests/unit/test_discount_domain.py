"""domain/discounts: eligibility, allocation across lines (leftover cents), definition checks."""

import random
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.domain.discounts import (
    DefinitionError,
    DiscountDefinition,
    DiscountIneligible,
    DiscountRule,
    allocate,
    check_definition,
    check_eligibility,
    discount_total,
    eligible_subtotal,
    evaluate,
)
from app.domain.lines import PricedLine

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def line(unit: int, qty: int = 1, product_id: int = 1, price_id: int | None = None) -> PricedLine:
    return PricedLine(
        price_id=price_id or product_id * 10,
        product_id=product_id,
        product_name=f"P{product_id}",
        price_kind="one_time",
        unit_amount_cents=unit,
        quantity=qty,
    )


def percent(p: int, **kw: object) -> DiscountRule:
    return DiscountRule(id=1, code="PCT", kind="percent", percent_off=p, amount_off_cents=None, **kw)  # type: ignore[arg-type]


def amount(cents: int, **kw: object) -> DiscountRule:
    return DiscountRule(id=2, code="AMT", kind="amount", percent_off=None, amount_off_cents=cents, **kw)  # type: ignore[arg-type]


def reason(rule: DiscountRule, lines: list[PricedLine], **kw: object) -> str:
    with pytest.raises(DiscountIneligible) as exc:
        check_eligibility(rule, lines, now=kw.pop("now", NOW), **kw)  # type: ignore[arg-type]
    return exc.value.reason


# ---------------------------------------------------------------- eligibility


def test_active_undated_unlimited_discount_is_eligible() -> None:
    check_eligibility(percent(10), [line(1000)], now=NOW)


def test_inactive() -> None:
    assert reason(percent(10, active=False), [line(1000)]) == "inactive"


def test_inactive_wins_over_expired() -> None:
    rule = percent(10, active=False, ends_at=NOW - timedelta(days=1))
    assert reason(rule, [line(1000)]) == "inactive"


def test_not_started_until_starts_at() -> None:
    rule = percent(10, starts_at=NOW + timedelta(seconds=1))
    assert reason(rule, [line(1000)]) == "not_started"
    check_eligibility(rule, [line(1000)], now=NOW + timedelta(seconds=1))  # starts_at is inclusive


def test_expired_at_ends_at() -> None:
    rule = percent(10, ends_at=NOW)
    assert reason(rule, [line(1000)]) == "expired"  # ends_at is exclusive
    check_eligibility(rule, [line(1000)], now=NOW - timedelta(microseconds=1))


def test_within_window() -> None:
    rule = percent(10, starts_at=NOW - timedelta(days=1), ends_at=NOW + timedelta(days=1))
    check_eligibility(rule, [line(1000)], now=NOW)


def test_no_lines_is_not_applicable() -> None:
    assert reason(percent(10), []) == "not_applicable"


def test_product_scope_no_matching_line_is_not_applicable() -> None:
    rule = percent(10, product_ids=frozenset({7}))
    assert reason(rule, [line(1000, product_id=1), line(500, product_id=2)]) == "not_applicable"


def test_empty_scope_applies_to_everything() -> None:
    rule = percent(10)
    assert eligible_subtotal(rule, [line(1000, product_id=1), line(500, 2, product_id=2)]) == 2000


def test_minimum_counts_only_eligible_lines() -> None:
    rule = amount(500, min_subtotal_cents=2000, product_ids=frozenset({1}))
    lines = [line(1500, product_id=1), line(5000, product_id=2)]
    assert reason(rule, lines) == "minimum_not_met"
    check_eligibility(rule, [line(1000, 2, product_id=1), line(5000, product_id=2)], now=NOW)


def test_minimum_is_inclusive() -> None:
    check_eligibility(amount(100, min_subtotal_cents=1000), [line(1000)], now=NOW)
    assert reason(amount(100, min_subtotal_cents=1001), [line(1000)]) == "minimum_not_met"


def test_global_cap() -> None:
    assert reason(percent(10, max_redemptions=3, redemption_count=3), [line(1000)]) == "limit_reached"
    check_eligibility(percent(10, max_redemptions=3, redemption_count=2), [line(1000)], now=NOW)


def test_per_customer_limit() -> None:
    rule = percent(10, per_customer_limit=2)
    check_eligibility(rule, [line(1000)], now=NOW, customer_redemptions=1)
    assert reason(rule, [line(1000)], customer_redemptions=2) == "customer_limit_reached"


def test_global_cap_reported_before_customer_limit() -> None:
    rule = percent(10, max_redemptions=1, redemption_count=1, per_customer_limit=1)
    assert reason(rule, [line(1000)], customer_redemptions=1) == "limit_reached"


# ---------------------------------------------------------------- totals


@pytest.mark.parametrize(
    ("rule", "subtotal", "expected"),
    [
        (percent(10), 1000, 100),
        (percent(15), 999, 150),  # 149.85 rounds half-up
        (percent(50), 1, 1),  # 0.5 rounds up
        (percent(33), 1, 0),
        (percent(100), 12345, 12345),
        (amount(500), 1000, 500),
        (amount(500), 300, 300),  # never more than the eligible subtotal
        (amount(500), 0, 0),
    ],
)
def test_discount_total(rule: DiscountRule, subtotal: int, expected: int) -> None:
    assert discount_total(rule, subtotal) == expected


# ---------------------------------------------------------------- allocation


def test_single_line_gets_everything() -> None:
    assert allocate(amount(500), [line(1000)]) == [500]


def test_amount_spread_proportionally_by_line_subtotal() -> None:
    assert allocate(amount(600), [line(1000), line(2000, product_id=2)]) == [200, 400]


def test_three_equal_lines_leftover_cent_goes_first() -> None:
    # $1.00 over three $10 lines: 33.33 each, the leftover cent to the earliest.
    assert allocate(amount(100), [line(1000), line(1000, product_id=2), line(1000, product_id=3)]) == [34, 33, 33]


def test_two_leftover_cents_go_to_largest_remainders() -> None:
    # 200 over weights 1,1,1: 66.67 each -> 67, 67, 66
    lines = [line(100, product_id=i) for i in (1, 2, 3)]
    assert allocate(amount(200), lines) == [67, 67, 66]


def test_leftover_goes_to_largest_remainder_not_largest_line() -> None:
    # 10 cents over 7 and 3 of a $1.00 total: 10*30/100=3.0, 10*70/100=7.0 exact.
    # 11 cents over 70/30: 7.7 and 3.3 -> 8, 3 (remainder .7 beats .3).
    assert allocate(amount(11), [line(70), line(30, product_id=2)]) == [8, 3]
    # 11 cents over 30/70: 3.3 and 7.7 -> 3, 8.
    assert allocate(amount(11), [line(30), line(70, product_id=2)]) == [3, 8]


def test_one_cent_over_many_lines() -> None:
    lines = [line(999, product_id=i) for i in range(1, 6)]
    assert allocate(amount(1), lines) == [1, 0, 0, 0, 0]


def test_percent_is_computed_on_the_eligible_total_then_allocated() -> None:
    # 15% of 3 x $0.33 = 14.85 -> 15 cents total (per-line rounding would give 5+5+5=15 too,
    # but 10% of 3 x $0.05 = 1.5 -> 2 total where per-line would give 1+1+1=3).
    lines = [line(5, product_id=i) for i in (1, 2, 3)]
    assert sum(allocate(percent(10), lines)) == 2
    assert allocate(percent(10), lines) == [1, 1, 0]


def test_ineligible_lines_get_zero() -> None:
    rule = amount(300, product_ids=frozenset({2}))
    lines = [line(1000, product_id=1), line(500, product_id=2), line(500, product_id=3)]
    assert allocate(rule, lines) == [0, 300, 0]


def test_percent_with_scope() -> None:
    rule = percent(20, product_ids=frozenset({1, 3}))
    lines = [line(1000, product_id=1), line(500, product_id=2), line(250, 2, product_id=3)]
    assert allocate(rule, lines) == [200, 0, 100]


def test_fixed_amount_capped_at_eligible_subtotal() -> None:
    rule = amount(10_000, product_ids=frozenset({1}))
    assert allocate(rule, [line(300, product_id=1), line(500, product_id=2)]) == [300, 0]


def test_full_discount_never_exceeds_any_line() -> None:
    lines = [line(1, product_id=1), line(2, product_id=2), line(3, product_id=3)]
    assert allocate(percent(100), lines) == [1, 2, 3]


def test_quantity_counts_in_the_weight() -> None:
    assert allocate(amount(300), [line(100, 2), line(100, product_id=2)]) == [200, 100]


def test_free_lines_get_nothing() -> None:
    assert allocate(amount(100), [line(0), line(500, product_id=2)]) == [0, 100]


def test_all_free_lines_allocate_zero() -> None:
    assert allocate(amount(100), [line(0), line(0, product_id=2)]) == [0, 0]


def test_no_lines_allocates_nothing() -> None:
    assert allocate(amount(100), []) == []


def test_allocation_property_random() -> None:
    rng = random.Random(20261129)
    for _ in range(3000):
        n = rng.randint(1, 8)
        lines = [
            line(rng.choice([0, 1, 3, 7, 99, 333, 1000, 4999, rng.randint(0, 100_000)]), rng.randint(1, 5), i)
            for i in range(1, n + 1)
        ]
        scope = frozenset(i for i in range(1, n + 1) if rng.random() < 0.6)
        if rng.random() < 0.5:
            rule = percent(rng.randint(1, 100), product_ids=scope)
        else:
            rule = amount(rng.randint(1, 200_000), product_ids=scope)
        result = allocate(rule, lines)
        eligible = [not scope or ln.product_id in scope for ln in lines]
        assert len(result) == n
        assert sum(result) == discount_total(rule, eligible_subtotal(rule, lines))
        for cents, ln, ok in zip(result, lines, eligible, strict=True):
            assert isinstance(cents, int)
            assert 0 <= cents <= ln.subtotal_cents
            if not ok:
                assert cents == 0
        # Proportional to within one cent of the exact share.
        total = sum(result)
        weight = sum(ln.subtotal_cents for ln, ok in zip(lines, eligible, strict=True) if ok)
        if weight:
            for cents, ln, ok in zip(result, lines, eligible, strict=True):
                if ok:
                    exact_times_w = total * ln.subtotal_cents
                    assert abs(cents * weight - exact_times_w) < weight


def test_evaluate_checks_then_allocates() -> None:
    assert evaluate(amount(100), [line(1000), line(1000, product_id=2)], now=NOW) == [50, 50]
    with pytest.raises(DiscountIneligible):
        evaluate(amount(100, active=False), [line(1000)], now=NOW)


# ---------------------------------------------------------------- definitions (mirror CHECKs)


def definition(**kw: object) -> DiscountDefinition:
    base = DiscountDefinition(kind="percent", percent_off=10, amount_off_cents=None)
    return replace(base, **kw)  # type: ignore[arg-type]


def bad_field(d: DiscountDefinition) -> str | None:
    with pytest.raises(DefinitionError) as exc:
        check_definition(d)
    return exc.value.field


def test_valid_definitions() -> None:
    check_definition(definition())
    check_definition(definition(kind="amount", percent_off=None, amount_off_cents=500))
    check_definition(definition(duration="repeating", duration_periods=3))
    check_definition(definition(starts_at=NOW, ends_at=NOW + timedelta(days=1)))
    check_definition(definition(max_redemptions=5, redemption_count=5))


@pytest.mark.parametrize(
    ("kw", "field"),
    [
        ({"percent_off": None}, "percent_off"),
        ({"percent_off": 0}, "percent_off"),
        ({"percent_off": 101}, "percent_off"),
        ({"amount_off_cents": 500}, "amount_off_cents"),
        ({"kind": "amount", "percent_off": None, "amount_off_cents": None}, "amount_off_cents"),
        ({"kind": "amount", "percent_off": None, "amount_off_cents": 0}, "amount_off_cents"),
        ({"kind": "amount", "amount_off_cents": 100}, "percent_off"),
        ({"kind": "bogus"}, "kind"),
        ({"duration": "repeating"}, "duration_periods"),
        ({"duration": "repeating", "duration_periods": 0}, "duration_periods"),
        ({"duration": "once", "duration_periods": 2}, "duration_periods"),
        ({"duration": "sometimes"}, "duration"),
        ({"starts_at": NOW, "ends_at": NOW}, "ends_at"),
        ({"starts_at": NOW, "ends_at": NOW - timedelta(seconds=1)}, "ends_at"),
        ({"max_redemptions": 0}, "max_redemptions"),
        ({"max_redemptions": 2, "redemption_count": 3}, "max_redemptions"),
        ({"per_customer_limit": 0}, "per_customer_limit"),
        ({"min_subtotal_cents": -1}, "min_subtotal_cents"),
    ],
)
def test_invalid_definitions(kw: dict[str, object], field: str) -> None:
    assert bad_field(definition(**kw)) == field
