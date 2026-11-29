"""Money as integer cents plus a currency. No floats anywhere.

Rounding: half-up (away from zero for positive amounts) on whole cents. See
docs/decisions/0001-rounding.md for why not banker's rounding.
"""

from __future__ import annotations

from dataclasses import dataclass

CURRENCIES = frozenset({"USD"})


class CurrencyMismatch(ValueError):
    pass


def div_round_half_up(numerator: int, denominator: int) -> int:
    """Integer division rounded half-up, for non-negative numerators and positive denominators."""
    if denominator <= 0:
        raise ValueError("denominator must be positive")
    if numerator < 0:
        return -div_round_half_up(-numerator, denominator)
    return (numerator * 2 + denominator) // (denominator * 2)


@dataclass(frozen=True, slots=True)
class Money:
    cents: int
    currency: str = "USD"

    def __post_init__(self) -> None:
        if not isinstance(self.cents, int) or isinstance(self.cents, bool):
            raise TypeError("cents must be an int")
        if self.currency not in CURRENCIES:
            raise ValueError(f"unsupported currency {self.currency!r}")

    @classmethod
    def zero(cls, currency: str = "USD") -> Money:
        return cls(0, currency)

    def _check(self, other: Money) -> None:
        if other.currency != self.currency:
            raise CurrencyMismatch(f"{self.currency} vs {other.currency}")

    def __add__(self, other: Money) -> Money:
        self._check(other)
        return Money(self.cents + other.cents, self.currency)

    def __sub__(self, other: Money) -> Money:
        self._check(other)
        return Money(self.cents - other.cents, self.currency)

    def __mul__(self, quantity: int) -> Money:
        if not isinstance(quantity, int) or isinstance(quantity, bool):
            raise TypeError("can only multiply money by an int quantity")
        return Money(self.cents * quantity, self.currency)

    def __lt__(self, other: Money) -> bool:
        self._check(other)
        return self.cents < other.cents

    def __le__(self, other: Money) -> bool:
        self._check(other)
        return self.cents <= other.cents

    def percent(self, percent: int) -> Money:
        """`percent`% of this amount, rounded half-up to the cent (e.g. 15% of $9.99 = $1.50)."""
        return Money(div_round_half_up(self.cents * percent, 100), self.currency)

    def bps(self, basis_points: int) -> Money:
        """Basis points of this amount (725 bps = 7.25%), rounded half-up to the cent."""
        return Money(div_round_half_up(self.cents * basis_points, 10_000), self.currency)

    def allocate(self, weights: list[int]) -> list[Money]:
        """Split this amount across weights so the parts sum exactly to the total. Leftover
        cents go to the parts with the largest remainders (ties: earliest first)."""
        if not weights or any(w < 0 for w in weights):
            raise ValueError("weights must be non-empty and non-negative")
        total_w = sum(weights)
        if total_w == 0:
            return [Money(self.cents if i == 0 else 0, self.currency) for i in range(len(weights))]
        sign = -1 if self.cents < 0 else 1
        amount = abs(self.cents)
        base = [amount * w // total_w for w in weights]
        remainders = [amount * w % total_w for w in weights]
        leftover = amount - sum(base)
        for i in sorted(range(len(weights)), key=lambda i: (-remainders[i], i))[:leftover]:
            base[i] += 1
        return [Money(sign * b, self.currency) for b in base]

    def __str__(self) -> str:
        sign = "-" if self.cents < 0 else ""
        return f"{sign}${abs(self.cents) // 100:,}.{abs(self.cents) % 100:02d}"
