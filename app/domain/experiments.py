"""A/B experiments: variant definitions, deterministic assignment, lifecycle and statistics.

Pure functions only. Nothing here touches the database, HTTP or the clock.

Assignment is a hash, not a coin flip: the same (experiment key, visitor id) always lands in
the same bucket, so a visitor sees the same variant on every request, on every API instance,
even before the assignment row is written. The row in `experiment_assignments` is the record
of exposure (who was counted, and when), not the source of randomness.
"""

import hashlib
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

VARIANT_KEY_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
EXPERIMENT_KEY_RE = re.compile(r"^[a-z0-9_-]{1,64}$")
MAX_VARIANTS = 10
MAX_WEIGHT = 10_000

Status = Literal["draft", "running", "stopped"]
Action = Literal["start", "stop"]


class ExperimentError(ValueError):
    """An invalid experiment definition or lifecycle change. `code` is the API error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class Variant:
    key: str
    weight: int


def parse_variants(raw: Sequence[Any]) -> list[Variant]:
    """Validate a variants list (from the API or the jsonb column). The first variant is the
    control: results compare every other variant against it."""
    if len(raw) < 2:
        raise ExperimentError("too_few_variants", "An experiment needs at least two variants")
    if len(raw) > MAX_VARIANTS:
        raise ExperimentError("too_many_variants", f"An experiment has at most {MAX_VARIANTS} variants")
    variants: list[Variant] = []
    seen: set[str] = set()
    for item in raw:
        key: Any
        weight: Any
        if isinstance(item, Variant):
            key, weight = item.key, item.weight
        elif isinstance(item, dict):
            key, weight = item.get("key"), item.get("weight")
        else:
            raise ExperimentError("invalid_variant", "Each variant needs a key and a weight")
        if not isinstance(key, str) or not VARIANT_KEY_RE.match(key):
            raise ExperimentError("invalid_variant_key", "Variant keys are 1-64 chars of a-z, 0-9, _ or -")
        # bool is an int subclass: reject True/False explicitly.
        if isinstance(weight, bool) or not isinstance(weight, int) or not 0 < weight <= MAX_WEIGHT:
            raise ExperimentError("invalid_variant_weight", f"Variant weights are integers from 1 to {MAX_WEIGHT}")
        if key in seen:
            raise ExperimentError("duplicate_variant_key", f"Variant '{key}' appears twice")
        seen.add(key)
        variants.append(Variant(key=key, weight=weight))
    return variants


def bucket(experiment_key: str, visitor_id: str, total_weight: int) -> int:
    """Map (experiment, visitor) to an integer in [0, total_weight).

    SHA-256 of "key:visitor" read as a 256-bit integer, modulo the total weight. Including the
    experiment key decorrelates experiments: a visitor in the first bucket of one experiment is
    not systematically in the first bucket of the next. The modulo bias is about
    total_weight / 2**256, i.e. zero for any practical purpose."""
    if total_weight <= 0:
        raise ValueError("total_weight must be positive")
    digest = hashlib.sha256(f"{experiment_key}:{visitor_id}".encode()).digest()
    return int.from_bytes(digest, "big") % total_weight


def assign_variant(experiment_key: str, visitor_id: str, variants: Sequence[Variant]) -> str:
    """The visitor's variant: walk the cumulative weights until the bucket falls inside one.
    With weights [50, 30, 20] buckets 0-49 are the first variant, 50-79 the second, 80-99 the
    third."""
    if not variants:
        raise ValueError("an experiment needs variants")
    point = bucket(experiment_key, visitor_id, sum(v.weight for v in variants))
    upper = 0
    for variant in variants:
        upper += variant.weight
        if point < upper:
            return variant.key
    raise AssertionError("unreachable: bucket is below the total weight")  # pragma: no cover


# ---------- Lifecycle ----------

_TRANSITIONS: dict[tuple[str, str], Status] = {
    ("draft", "start"): "running",
    ("running", "stop"): "stopped",
}


def next_status(current: str, action: Action) -> Status:
    """draft -> running -> stopped, nothing else. A stopped experiment is not restarted:
    exposures from two separate runs would be pooled into one result. Create a new one."""
    new = _TRANSITIONS.get((current, action))
    if new is None:
        raise ExperimentError("invalid_experiment_transition", f"Can't {action} an experiment that is {current}")
    return new


def can_edit_variants(status: str) -> bool:
    """Variants are frozen once the experiment starts: changing weights mid-run would move
    already-assigned visitors' hash buckets and bias the comparison."""
    return status == "draft"


# ---------- Statistics ----------

Z_95 = 1.959963984540054  # Phi^-1(0.975): two-sided 95% critical value


def normal_cdf(x: float) -> float:
    """Standard normal CDF, Phi(x) = (1 + erf(x / sqrt 2)) / 2."""
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def two_sided_p_value(z: float) -> float:
    """P(|Z| >= |z|) = 2 * (1 - Phi(|z|)) = erfc(|z| / sqrt 2). erfc keeps precision for large
    |z|, where 1 - Phi(|z|) would cancel to 0."""
    return math.erfc(abs(z) / math.sqrt(2.0))


@dataclass(frozen=True)
class ZTest:
    """Treatment vs control. `diff` is treatment rate minus control rate (absolute)."""

    control_rate: float
    treatment_rate: float
    diff: float
    relative_lift: float | None  # diff / control_rate; None when the control rate is 0
    z: float
    p_value: float
    ci_low: float
    ci_high: float

    @property
    def significant(self) -> bool:
        return self.p_value < 0.05


def two_proportion_z_test(
    control_conversions: int,
    control_visitors: int,
    treatment_conversions: int,
    treatment_visitors: int,
) -> ZTest | None:
    """Two-proportion z-test, two-sided, plus a 95% Wald interval for the difference.

    The test statistic uses the pooled standard error (under H0 both groups share one rate);
    the confidence interval uses the unpooled one (it describes the difference we observed, so
    each group keeps its own variance). Returns None when the test is undefined: an empty
    group, or a pooled rate of exactly 0 or 1 (no variance, z is 0/0)."""
    for conv, n in ((control_conversions, control_visitors), (treatment_conversions, treatment_visitors)):
        if n < 0 or conv < 0 or conv > n:
            raise ValueError("conversions must be between 0 and visitors")
    if control_visitors == 0 or treatment_visitors == 0:
        return None
    p1 = control_conversions / control_visitors
    p2 = treatment_conversions / treatment_visitors
    pooled = (control_conversions + treatment_conversions) / (control_visitors + treatment_visitors)
    se_pooled = math.sqrt(pooled * (1 - pooled) * (1 / control_visitors + 1 / treatment_visitors))
    if se_pooled == 0:
        return None
    diff = p2 - p1
    z = diff / se_pooled
    se_unpooled = math.sqrt(p1 * (1 - p1) / control_visitors + p2 * (1 - p2) / treatment_visitors)
    margin = Z_95 * se_unpooled
    return ZTest(
        control_rate=p1,
        treatment_rate=p2,
        diff=diff,
        relative_lift=(diff / p1) if p1 > 0 else None,
        z=z,
        p_value=two_sided_p_value(z),
        ci_low=diff - margin,
        ci_high=diff + margin,
    )


def per_visitor_cents(total_cents: int, visitors: int) -> int:
    """Revenue per visitor in whole cents, rounded half-up with integer arithmetic (no floats
    for money; see docs/decisions/0001-rounding.md). 0 when there are no visitors."""
    if visitors <= 0:
        return 0
    return (2 * total_cents + visitors) // (2 * visitors)


# Below these per-variant counts the normal approximation behind the z-test is poor and the
# result is flagged in the API response. They are guards against reading noise, not a power
# calculation; see docs/decisions/0002-experiment-stats.md.
MIN_VISITORS_PER_VARIANT = 100
MIN_CONVERSIONS_PER_VARIANT = 10


def sample_warnings(visitors: int, conversions: int) -> list[str]:
    warnings: list[str] = []
    if visitors < MIN_VISITORS_PER_VARIANT:
        warnings.append(f"fewer than {MIN_VISITORS_PER_VARIANT} visitors")
    if conversions < MIN_CONVERSIONS_PER_VARIANT:
        warnings.append(f"fewer than {MIN_CONVERSIONS_PER_VARIANT} conversions")
    return warnings


# ---------- Sample ratio mismatch ----------

# Threshold for flagging a sample ratio mismatch. Stricter than 0.05 on purpose: the check runs
# on every results load, and a false alarm on a healthy experiment would teach people to ignore
# it. A real split problem (spoofed or lost exposures, a broken assignment path) shows up as a
# chi-square far beyond this; see docs/decisions/0002-experiment-stats.md.
SRM_ALPHA = 0.001
# The chi-square approximation needs about 5 expected visitors in every arm.
SRM_MIN_EXPECTED = 5


def chi_square_survival(x: float, df: int) -> float:
    """P(X >= x) for X ~ chi-square with `df` degrees of freedom, in closed form (no scipy).

    Even df: exp(-x/2) * sum_{i < df/2} (x/2)^i / i!.
    Odd df:  erfc(sqrt(x/2)) + sqrt(2x/pi) exp(-x/2) * sum_{j=1}^{(df-1)/2} x^(j-1) / (1*3*...*(2j-1)).
    Both are exact for integer df, which is all a variant count can produce."""
    if df < 1:
        raise ValueError("df must be at least 1")
    if x <= 0:
        return 1.0
    if df % 2 == 0:
        term = 1.0
        total = term
        for i in range(1, df // 2):
            term *= (x / 2) / i
            total += term
        return min(1.0, math.exp(-x / 2) * total)
    tail = math.erfc(math.sqrt(x / 2))
    if df == 1:
        return tail
    term = 1.0
    series = term
    for j in range(2, (df - 1) // 2 + 1):
        term *= x / (2 * j - 1)
        series += term
    return min(1.0, tail + math.sqrt(2 * x / math.pi) * math.exp(-x / 2) * series)


@dataclass(frozen=True)
class SampleRatioCheck:
    """Observed visitors per variant against the split the weights promise (Pearson chi-square
    goodness of fit). `mismatch` means the arms are not the random samples the z-test assumes,
    so no comparison should be trusted until the cause is found."""

    expected: tuple[float, ...]
    chi_square: float
    degrees_of_freedom: int
    p_value: float

    @property
    def mismatch(self) -> bool:
        return self.p_value < SRM_ALPHA


def sample_ratio_check(visitors: Sequence[int], weights: Sequence[int]) -> SampleRatioCheck | None:
    """Chi-square test of the per-variant visitor counts against the weights. None when the test
    can't say anything yet: fewer than SRM_MIN_EXPECTED expected visitors in some arm."""
    if len(visitors) != len(weights) or len(weights) < 2:
        raise ValueError("one visitor count per variant, at least two variants")
    if any(n < 0 for n in visitors) or any(w <= 0 for w in weights):
        raise ValueError("visitor counts must be >= 0 and weights > 0")
    total = sum(visitors)
    total_weight = sum(weights)
    expected = tuple(total * w / total_weight for w in weights)
    if min(expected) < SRM_MIN_EXPECTED:
        return None
    chi2 = sum((n - e) ** 2 / e for n, e in zip(visitors, expected, strict=True))
    df = len(weights) - 1
    return SampleRatioCheck(
        expected=expected, chi_square=chi2, degrees_of_freedom=df, p_value=chi_square_survival(chi2, df)
    )


# ---------- Presets ----------

PRICING_PAGE_KEY = "pricing_page"
PRICING_PAGE_DESCRIPTION = "Pricing page: monthly plans first (control) vs annual plans first"
PRICING_PAGE_VARIANTS = (Variant("control", 50), Variant("annual_first", 50))
