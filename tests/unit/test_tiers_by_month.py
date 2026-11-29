"""domain/tiers: pricing usage month by month (each month gets its own tiers), and late
events priced at their month's position after what was already billed for it."""

import pytest

from app.domain.tiers import (
    MonthUsage,
    Period,
    TierError,
    UsageTotals,
    combine,
    parse_tiers,
    price_increment,
    price_tiers,
    price_usage,
)

STANDARD = parse_tiers(
    [{"up_to": 1000, "unit_cents": 0}, {"up_to": 10_000, "unit_cents": 2}, {"up_to": None, "unit_cents": 1}]
)
SEATS = parse_tiers([{"up_to": 5, "unit_cents": 1000}, {"up_to": None, "unit_cents": 500}])
OCT, NOV, DEC = Period(2026, 10), Period(2026, 11), Period(2026, 12)


def summed(total: int, events: int = 1) -> UsageTotals:
    return UsageTotals(total=total, peak=total, events=events)


def test_combine_sums_totals_and_events_and_keeps_the_peak() -> None:
    assert combine(UsageTotals(10, 7, 2), UsageTotals(5, 9, 1)) == UsageTotals(15, 9, 3)
    assert combine(UsageTotals(), UsageTotals(4, 4, 1)) == UsageTotals(4, 4, 1)


@pytest.mark.parametrize(
    ("already", "quantity", "expected"),
    [
        (0, 2020, (2020 - 1000) * 2),  # from the first unit: same as price_tiers
        (5000, 8000, 3000 * 2),  # the free tier is used up already
        (900, 1100, 100 * 2),  # straddles the free boundary
        (9000, 12_000, 1000 * 2 + 2000 * 1),  # straddles the 10k boundary
        (700, 700, 0),  # nothing new
    ],
)
def test_price_increment_prices_only_the_new_units(already: int, quantity: int, expected: int) -> None:
    result = price_increment(STANDARD, already, quantity)
    assert (result.quantity, result.amount_cents) == (quantity - already, expected)
    assert (
        result.amount_cents
        == price_tiers(STANDARD, quantity).amount_cents - price_tiers(STANDARD, already).amount_cents
    )
    assert sum(c.units for c in result.tiers) == quantity - already


def test_price_increment_breaks_down_per_tier() -> None:
    result = price_increment(STANDARD, 900, 10_050)
    assert [(c.from_unit, c.units, c.amount_cents) for c in result.tiers] == [
        (1, 100, 0),
        (1001, 9000, 18_000),
        (10_001, 50, 50),
    ]


@pytest.mark.parametrize(("already", "quantity"), [(-1, 5), (6, 5), (0, -1)])
def test_price_increment_rejects_bad_quantities(already: int, quantity: int) -> None:
    with pytest.raises(TierError) as exc:
        price_increment(STANDARD, already, quantity)
    assert exc.value.code == "quantity_invalid"


def test_each_month_gets_its_own_free_allowance() -> None:
    """The carry-forward case: 1010 calls in October (20c, too small to charge) are billed
    with November's 1010. Two months of 20c each, not 2020 calls in one month (2040c)."""
    charge = price_usage(STANDARD, "sum", [MonthUsage(NOV, summed(1010)), MonthUsage(OCT, summed(1010))])
    assert (charge.quantity, charge.amount_cents, charge.events) == (2020, 40, 2)
    assert [m.period for m in charge.months] == [OCT, NOV]  # oldest first
    assert [m.amount.amount_cents for m in charge.months] == [20, 20]


def test_late_units_are_priced_after_what_their_month_already_billed() -> None:
    """October billed 5000 calls; 3000 more October calls arrive late and are billed with
    November's 500. They cost 2c each (October's free tier is used up): 6000c. November's
    500 are inside November's free tier."""
    charge = price_usage(
        STANDARD,
        "sum",
        [MonthUsage(OCT, summed(3000), billed=summed(5000)), MonthUsage(NOV, summed(500))],
    )
    assert (charge.quantity, charge.amount_cents) == (3500, 6000)
    october, november = charge.months
    assert (october.already_billed, october.amount.quantity, october.amount.amount_cents) == (5000, 3000, 6000)
    assert (november.already_billed, november.amount.amount_cents) == (0, 0)


def test_late_peak_below_the_billed_peak_costs_nothing() -> None:
    charge = price_usage(SEATS, "max", [MonthUsage(OCT, UsageTotals(8, 8, 1), billed=UsageTotals(30, 12, 3))])
    assert (charge.quantity, charge.amount_cents) == (0, 0)


def test_late_peak_above_the_billed_peak_costs_the_difference() -> None:
    charge = price_usage(SEATS, "max", [MonthUsage(OCT, UsageTotals(14, 14, 1), billed=UsageTotals(12, 4, 3))])
    # October was billed for a peak of 4; the late 14 adds seats 5..14: 1 at 1000c, 9 at 500c.
    assert (charge.quantity, charge.amount_cents) == (10, 1000 + 9 * 500)


def test_max_months_are_peaks_of_their_own_month() -> None:
    """A late October peak isn't November's peak: each month bills its own."""
    charge = price_usage(SEATS, "max", [MonthUsage(OCT, UsageTotals(9, 9, 1)), MonthUsage(NOV, UsageTotals(3, 3, 1))])
    assert (charge.quantity, charge.amount_cents) == (12, (5 * 1000 + 4 * 500) + 3 * 1000)


def test_count_meters_price_events_per_month() -> None:
    builds = parse_tiers([{"up_to": 2, "unit_cents": 0}, {"up_to": None, "unit_cents": 25}])
    charge = price_usage(
        builds,
        "count",
        [MonthUsage(OCT, UsageTotals(0, 0, 3), billed=UsageTotals(0, 0, 1)), MonthUsage(NOV, UsageTotals(9, 9, 3))],
    )
    # October: events 2..4 -> one free, two at 25c. November: 3 events -> one at 25c.
    assert (charge.quantity, charge.amount_cents, charge.events) == (6, 75, 6)


def test_a_month_listed_twice_is_merged() -> None:
    charge = price_usage(STANDARD, "sum", [MonthUsage(OCT, summed(600)), MonthUsage(OCT, summed(600))])
    assert len(charge.months) == 1
    assert (charge.quantity, charge.amount_cents, charge.events) == (1200, 400, 2)


def test_no_months_is_zero() -> None:
    charge = price_usage(STANDARD, "sum", [])
    assert (charge.quantity, charge.amount_cents, charge.events, charge.months) == (0, 0, 0, ())


def test_detail_json_keeps_each_months_breakdown() -> None:
    charge = price_usage(
        STANDARD, "sum", [MonthUsage(OCT, summed(3000, 2), billed=summed(5000)), MonthUsage(DEC, summed(1))]
    )
    october, december = charge.detail_json()
    assert {k: v for k, v in october.items() if k != "tiers"} == {
        "period": "2026-10",
        "events": 2,
        "total": 3000,
        "peak": 3000,
        "already_billed": 5000,
        "quantity": 3000,
        "amount_cents": 6000,
    }
    assert october["tiers"] == [
        {"from_unit": 1, "up_to": 1000, "unit_cents": 0, "units": 0, "amount_cents": 0},
        {"from_unit": 1001, "up_to": 10_000, "unit_cents": 2, "units": 3000, "amount_cents": 6000},
        {"from_unit": 10_001, "up_to": None, "unit_cents": 1, "units": 0, "amount_cents": 0},
    ]
    assert december["period"] == "2026-12"


def test_total_amount_overflow_is_rejected() -> None:
    huge = parse_tiers([{"up_to": None, "unit_cents": 2**40}])
    months = [MonthUsage(Period(2026, m), summed(2**22)) for m in (1, 2)]
    with pytest.raises(TierError) as exc:
        price_usage(huge, "sum", months)
    assert exc.value.code == "amount_too_large"
