import pytest

from app.domain.money import CurrencyMismatch, Money, div_round_half_up


def test_arithmetic_and_formatting() -> None:
    assert Money(999) + Money(1) == Money(1000)
    assert Money(1000) - Money(1) == Money(999)
    assert Money(250) * 3 == Money(750)
    assert str(Money(123456)) == "$1,234.56"
    assert str(Money(-5)) == "-$0.05"


def test_rejects_floats_and_bools() -> None:
    with pytest.raises(TypeError):
        Money(9.99)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        Money(100) * 1.5  # type: ignore[operator]
    with pytest.raises(TypeError):
        Money(True)


def test_currency_mismatch() -> None:
    with pytest.raises(ValueError):
        Money(1, "EUR")
    a = Money(1)
    object.__setattr__(a, "currency", "EUR")
    with pytest.raises(CurrencyMismatch):
        _ = Money(1) + a


@pytest.mark.parametrize(
    ("n", "d", "expected"),
    [(5, 10, 1), (4, 10, 0), (15, 10, 2), (25, 10, 3), (0, 7, 0), (-5, 10, -1)],
)
def test_half_up(n: int, d: int, expected: int) -> None:
    assert div_round_half_up(n, d) == expected


def test_percent_and_bps() -> None:
    assert Money(999).percent(15) == Money(150)  # 149.85 -> 150
    assert Money(1000).bps(725) == Money(73)  # 72.5 -> 73 (half-up)
    assert Money(1999).bps(875) == Money(175)  # 174.9125 -> 175


@pytest.mark.parametrize(
    ("total", "weights"),
    [(100, [1, 1, 1]), (1000, [3333, 3333, 3334]), (7, [5, 0, 5]), (1, [1, 1]), (-100, [1, 2])],
)
def test_allocate_always_sums_to_total(total: int, weights: list[int]) -> None:
    parts = Money(total).allocate(weights)
    assert sum(p.cents for p in parts) == total
    assert len(parts) == len(weights)


def test_allocate_leftover_goes_to_largest_remainder() -> None:
    assert [p.cents for p in Money(100).allocate([1, 1, 1])] == [34, 33, 33]
    assert [p.cents for p in Money(10).allocate([1, 0, 0])] == [10, 0, 0]
