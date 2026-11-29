"""domain/tiers: graduated tier validation and math, and meter aggregation."""

from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.domain.tiers import (
    Period,
    Tier,
    TierError,
    UsageTotals,
    aggregate,
    billable_quantity,
    parse_period,
    parse_tiers,
    period_containing,
    price_tiers,
    tiers_to_json,
)

# 1000 free, then 2c up to 10k, then 1c beyond.
STANDARD = [
    {"up_to": 1000, "unit_cents": 0},
    {"up_to": 10_000, "unit_cents": 2},
    {"up_to": None, "unit_cents": 1},
]


def tiers(raw: list[dict[str, object]] = STANDARD) -> tuple[Tier, ...]:
    return parse_tiers(raw)


# ---------------------------------------------------------------- validation


def test_parse_sorts_by_up_to_with_null_as_infinity() -> None:
    parsed = parse_tiers(list(reversed(STANDARD)))
    assert [t.up_to for t in parsed] == [1000, 10_000, None]
    assert [t.unit_cents for t in parsed] == [0, 2, 1]


def test_single_open_ended_tier_is_flat_per_unit() -> None:
    assert parse_tiers([{"up_to": None, "unit_cents": 5}]) == (Tier(None, 5),)


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ([], "tiers_empty"),
        ([{"up_to": 10, "unit_cents": 1}], "tiers_not_open_ended"),
        ([{"up_to": None, "unit_cents": 1}, {"up_to": None, "unit_cents": 2}], "tiers_not_open_ended"),
        (
            [{"up_to": 10, "unit_cents": 1}, {"up_to": 10, "unit_cents": 2}, {"up_to": None, "unit_cents": 1}],
            "tiers_not_ascending",
        ),
        ([{"up_to": 0, "unit_cents": 1}, {"up_to": None, "unit_cents": 1}], "tier_up_to_invalid"),
        ([{"up_to": -5, "unit_cents": 1}, {"up_to": None, "unit_cents": 1}], "tier_up_to_invalid"),
        ([{"up_to": None, "unit_cents": -1}], "tier_unit_cents_invalid"),
        ([{"up_to": None, "unit_cents": 1.5}], "tier_unit_cents_invalid"),
        ([{"up_to": None, "unit_cents": True}], "tier_unit_cents_invalid"),
        ([{"up_to": None, "unit_cents": "2"}], "tier_unit_cents_invalid"),
        ([{"up_to": 1.0, "unit_cents": 1}, {"up_to": None, "unit_cents": 1}], "tier_up_to_invalid"),
        ([{"up_to": None}], "tier_unit_cents_invalid"),
        ([{"unit_cents": 1}], "tier_up_to_missing"),
        ([{"up_to": None, "unit_cents": 1, "flat_cents": 100}], "tier_field_unknown"),
        (["nope"], "tier_invalid"),
    ],
)
def test_invalid_tiers_are_rejected(raw: list[object], code: str) -> None:
    with pytest.raises(TierError) as exc:
        parse_tiers(raw)  # type: ignore[arg-type]
    assert exc.value.code == code


def test_too_many_tiers_rejected() -> None:
    raw: list[dict[str, object]] = [{"up_to": i, "unit_cents": 1} for i in range(1, 60)]
    raw.append({"up_to": None, "unit_cents": 1})
    with pytest.raises(TierError) as exc:
        parse_tiers(raw)
    assert exc.value.code == "tiers_too_many"


def test_round_trip_json() -> None:
    assert tiers_to_json(tiers()) == STANDARD


# ---------------------------------------------------------------- graduated math


@pytest.mark.parametrize(
    ("quantity", "expected"),
    [
        (0, 0),
        (1, 0),
        (999, 0),
        (1000, 0),  # last unit of the free tier
        (1001, 2),  # first unit of the second tier
        (10_000, 9000 * 2),  # exactly at the second boundary
        (10_001, 9000 * 2 + 1),  # first unit of the open-ended tier
        (1_000_000, 9000 * 2 + 990_000 * 1),
    ],
)
def test_graduated_boundaries(quantity: int, expected: int) -> None:
    assert price_tiers(tiers(), quantity).amount_cents == expected


def test_tier_detail_lists_units_and_amount_per_tier() -> None:
    result = price_tiers(tiers(), 12_345)
    assert result.quantity == 12_345
    assert [(c.from_unit, c.up_to, c.units, c.unit_cents, c.amount_cents) for c in result.tiers] == [
        (1, 1000, 1000, 0, 0),
        (1001, 10_000, 9000, 2, 18_000),
        (10_001, None, 2345, 1, 2345),
    ]
    assert result.amount_cents == sum(c.amount_cents for c in result.tiers) == 20_345


def test_unused_tiers_appear_with_zero_units() -> None:
    result = price_tiers(tiers(), 500)
    assert [c.units for c in result.tiers] == [500, 0, 0]
    assert result.detail_json()[1] == {
        "from_unit": 1001,
        "up_to": 10_000,
        "unit_cents": 2,
        "units": 0,
        "amount_cents": 0,
    }


def test_open_ended_only() -> None:
    assert price_tiers(parse_tiers([{"up_to": None, "unit_cents": 3}]), 7).amount_cents == 21


def test_graduated_not_volume() -> None:
    """Graduated: crossing into a cheaper tier only reprices the units above the boundary,
    unlike volume pricing where every unit would get the cheaper rate."""
    cheaper_above = parse_tiers([{"up_to": 100, "unit_cents": 10}, {"up_to": None, "unit_cents": 1}])
    assert price_tiers(cheaper_above, 101).amount_cents == 100 * 10 + 1


def test_amounts_are_ints_even_for_huge_quantities() -> None:
    result = price_tiers(tiers(), 10**12)
    assert isinstance(result.amount_cents, int)
    assert result.amount_cents == 18_000 + (10**12 - 10_000)


def test_negative_quantity_rejected() -> None:
    with pytest.raises(TierError) as exc:
        price_tiers(tiers(), -1)
    assert exc.value.code == "quantity_invalid"


def test_amount_that_overflows_bigint_rejected() -> None:
    with pytest.raises(TierError) as exc:
        price_tiers(parse_tiers([{"up_to": None, "unit_cents": 10**9}]), 10**12)
    assert exc.value.code == "amount_too_large"


# ---------------------------------------------------------------- aggregation


def test_aggregate_sum() -> None:
    assert aggregate("sum", [3, 0, 7]) == 10


def test_aggregate_max() -> None:
    assert aggregate("max", [3, 12, 7]) == 12


def test_aggregate_count_ignores_quantity() -> None:
    assert aggregate("count", [3, 0, 7]) == 3


@pytest.mark.parametrize("agg", ["sum", "max", "count"])
def test_aggregate_nothing_is_zero(agg: str) -> None:
    assert aggregate(agg, []) == 0  # type: ignore[arg-type]


def test_aggregate_unknown_rejected() -> None:
    with pytest.raises(TierError):
        aggregate("avg", [1])  # type: ignore[arg-type]


def test_billable_quantity_from_sql_totals() -> None:
    totals = UsageTotals(total=22, peak=12, events=3)
    assert billable_quantity("sum", totals) == 22
    assert billable_quantity("max", totals) == 12
    assert billable_quantity("count", totals) == 3
    assert billable_quantity("max", UsageTotals()) == 0


# ---------------------------------------------------------------- billing months


def test_period_bounds_are_half_open_calendar_months_in_utc() -> None:
    p = parse_period("2026-02")
    assert p.start == datetime(2026, 2, 1, tzinfo=UTC)
    assert p.end == datetime(2026, 3, 1, tzinfo=UTC)
    assert str(p) == "2026-02"


def test_period_year_rollover() -> None:
    assert parse_period("2026-12").next() == Period(2027, 1)
    assert parse_period("2026-01").previous() == Period(2025, 12)
    assert parse_period("2026-12").end == datetime(2027, 1, 1, tzinfo=UTC)


def test_period_containing_converts_to_utc() -> None:
    # 23:30 on Jan 31 in New York is already February in UTC.
    ny = timezone(timedelta(hours=-5))
    assert period_containing(datetime(2026, 1, 31, 23, 30, tzinfo=ny)) == Period(2026, 2)
    assert period_containing(datetime(2026, 3, 1, 0, 0, tzinfo=UTC)) == Period(2026, 3)
    assert period_containing(datetime(2026, 2, 28, 23, 59, 59, 999999, tzinfo=UTC)) == Period(2026, 2)


@pytest.mark.parametrize("bad", ["2026-13", "2026-00", "2026-1", "26-01", "2026-01-01", "", "1999-12", "abcd-ef"])
def test_parse_period_rejects_malformed(bad: str) -> None:
    with pytest.raises(TierError) as exc:
        parse_period(bad)
    assert exc.value.code == "period_invalid"


def test_period_containing_needs_aware_datetime() -> None:
    with pytest.raises(ValueError):
        period_containing(datetime(2026, 1, 1))
