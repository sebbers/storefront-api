"""Pure experiment logic: variant parsing, hashing assignment, lifecycle and statistics."""

import math
from collections import Counter

import pytest

from app.domain import experiments as d
from app.domain.experiments import ExperimentError, Variant

AB = [Variant("control", 50), Variant("treatment", 50)]


# ---------- Variants ----------


def test_parse_variants_accepts_dicts_and_keeps_order() -> None:
    parsed = d.parse_variants([{"key": "control", "weight": 1}, {"key": "b", "weight": 3}])
    assert parsed == [Variant("control", 1), Variant("b", 3)]


@pytest.mark.parametrize(
    ("raw", "code"),
    [
        ([{"key": "only", "weight": 1}], "too_few_variants"),
        ([{"key": f"v{i}", "weight": 1} for i in range(11)], "too_many_variants"),
        ([{"key": "a", "weight": 1}, {"key": "a", "weight": 1}], "duplicate_variant_key"),
        ([{"key": "A!", "weight": 1}, {"key": "b", "weight": 1}], "invalid_variant_key"),
        ([{"key": "a", "weight": 0}, {"key": "b", "weight": 1}], "invalid_variant_weight"),
        ([{"key": "a", "weight": 1.5}, {"key": "b", "weight": 1}], "invalid_variant_weight"),
        ([{"key": "a", "weight": True}, {"key": "b", "weight": 1}], "invalid_variant_weight"),
        ([{"key": "a", "weight": 10_001}, {"key": "b", "weight": 1}], "invalid_variant_weight"),
        (["a", "b"], "invalid_variant"),
    ],
)
def test_parse_variants_rejects(raw: list[object], code: str) -> None:
    with pytest.raises(ExperimentError) as err:
        d.parse_variants(raw)
    assert err.value.code == code


# ---------- Assignment ----------


def test_assignment_is_deterministic() -> None:
    first = [d.assign_variant("pricing_page", f"visitor-{i}", AB) for i in range(200)]
    again = [d.assign_variant("pricing_page", f"visitor-{i}", AB) for i in range(200)]
    assert first == again


def test_assignment_matches_a_fixed_sha256_bucket() -> None:
    # Pins the hashing scheme: changing it would silently reshuffle every running experiment.
    import hashlib

    digest = hashlib.sha256(b"pricing_page:abc").digest()
    assert d.bucket("pricing_page", "abc", 100) == int.from_bytes(digest, "big") % 100


def test_bucket_is_within_range() -> None:
    for i in range(1000):
        assert 0 <= d.bucket("k", str(i), 7) < 7
    with pytest.raises(ValueError):
        d.bucket("k", "v", 0)


def test_assignment_uses_cumulative_weights() -> None:
    variants = [Variant("a", 1), Variant("b", 2), Variant("c", 1)]
    total = 4
    for i in range(500):
        point = d.bucket("exp", f"v{i}", total)
        expected = "a" if point < 1 else "b" if point < 3 else "c"
        assert d.assign_variant("exp", f"v{i}", variants) == expected


@pytest.mark.parametrize("weights", [(50, 50), (90, 10), (20, 30, 50)])
def test_weight_distribution_roughly_matches_over_10k_ids(weights: tuple[int, ...]) -> None:
    variants = [Variant(f"v{i}", w) for i, w in enumerate(weights)]
    n = 10_000
    counts = Counter(d.assign_variant("dist-test", f"visitor-{i}", variants) for i in range(n))
    total = sum(weights)
    for v in variants:
        expected = n * v.weight / total
        # 4 standard deviations of a binomial count: fails by chance about once in 15,000 runs,
        # and the ids are fixed, so it's deterministic anyway.
        sd = math.sqrt(n * (v.weight / total) * (1 - v.weight / total))
        assert abs(counts[v.key] - expected) < 4 * sd, (v.key, counts[v.key], expected)


def test_experiments_are_independent() -> None:
    # The experiment key is part of the hash, so control in one test isn't control in another.
    one = [d.assign_variant("exp-one", f"v{i}", AB) for i in range(2000)]
    two = [d.assign_variant("exp-two", f"v{i}", AB) for i in range(2000)]
    same = sum(a == b for a, b in zip(one, two, strict=True))
    assert 900 < same < 1100  # ~50% agreement, as for independent coin flips


# ---------- Lifecycle ----------


def test_lifecycle_arrows() -> None:
    assert d.next_status("draft", "start") == "running"
    assert d.next_status("running", "stop") == "stopped"


@pytest.mark.parametrize(
    ("status", "action"),
    [("draft", "stop"), ("running", "start"), ("stopped", "start"), ("stopped", "stop")],
)
def test_lifecycle_rejects_non_arrows(status: str, action: d.Action) -> None:
    with pytest.raises(ExperimentError) as err:
        d.next_status(status, action)
    assert err.value.code == "invalid_experiment_transition"


def test_variants_editable_only_in_draft() -> None:
    assert d.can_edit_variants("draft")
    assert not d.can_edit_variants("running")
    assert not d.can_edit_variants("stopped")


# ---------- Statistics ----------


@pytest.mark.parametrize(
    ("x", "phi"),
    [
        (0.0, 0.5),
        (1.0, 0.8413447460685429),
        (-1.0, 0.15865525393145707),
        (1.96, 0.9750021048517795),
        (2.5758293035489, 0.995),
    ],
)
def test_normal_cdf_known_values(x: float, phi: float) -> None:
    assert d.normal_cdf(x) == pytest.approx(phi, abs=1e-9)


def test_p_value_known_values_and_precision() -> None:
    assert d.two_sided_p_value(1.959963984540054) == pytest.approx(0.05, abs=1e-12)
    assert d.two_sided_p_value(-1.959963984540054) == pytest.approx(0.05, abs=1e-12)
    assert d.two_sided_p_value(0) == 1.0
    # 1 - Phi(10) cancels to 0 in floating point; erfc doesn't.
    assert 0 < d.two_sided_p_value(10) < 1e-20


def test_z_test_against_textbook_example() -> None:
    # Control 200/1000 = 20%, treatment 250/1000 = 25%.
    # Pooled p = 450/2000 = 0.225; SE = sqrt(0.225 * 0.775 * (1/1000 + 1/1000)) = 0.0186748
    # z = 0.05 / 0.0186748 = 2.6774; p = 2 * (1 - Phi(2.6774)) = 0.00742
    # Unpooled SE = sqrt(0.2*0.8/1000 + 0.25*0.75/1000) = 0.0186414; 95% CI = 0.05 +- 0.0365364
    t = d.two_proportion_z_test(200, 1000, 250, 1000)
    assert t is not None
    assert t.control_rate == 0.2 and t.treatment_rate == 0.25
    assert t.diff == pytest.approx(0.05)
    assert t.relative_lift == pytest.approx(0.25)
    assert t.z == pytest.approx(2.6774, abs=1e-4)
    assert t.p_value == pytest.approx(0.00742, abs=1e-5)
    assert t.ci_low == pytest.approx(0.013464, abs=1e-6)
    assert t.ci_high == pytest.approx(0.086536, abs=1e-6)
    assert t.significant


def test_z_test_not_significant_and_symmetric() -> None:
    t = d.two_proportion_z_test(50, 500, 55, 500)
    assert t is not None and not t.significant
    assert t.ci_low < 0 < t.ci_high
    flipped = d.two_proportion_z_test(55, 500, 50, 500)
    assert flipped is not None
    assert flipped.z == pytest.approx(-t.z)
    assert flipped.p_value == pytest.approx(t.p_value)


def test_z_test_undefined_cases() -> None:
    assert d.two_proportion_z_test(0, 0, 5, 10) is None  # empty control
    assert d.two_proportion_z_test(1, 10, 0, 0) is None  # empty treatment
    assert d.two_proportion_z_test(0, 10, 0, 10) is None  # nobody converted: no variance
    assert d.two_proportion_z_test(10, 10, 10, 10) is None  # everybody converted
    zero_control = d.two_proportion_z_test(0, 10, 3, 10)
    assert zero_control is not None and zero_control.relative_lift is None


def test_z_test_rejects_impossible_counts() -> None:
    with pytest.raises(ValueError):
        d.two_proportion_z_test(11, 10, 1, 10)
    with pytest.raises(ValueError):
        d.two_proportion_z_test(-1, 10, 1, 10)


@pytest.mark.parametrize(
    ("total", "visitors", "expected"),
    [(0, 0, 0), (1000, 0, 0), (1000, 3, 333), (1000, 6, 167), (5, 2, 3), (4900, 4, 1225), (1, 2, 1), (1, 3, 0)],
)
def test_per_visitor_cents_rounds_half_up(total: int, visitors: int, expected: int) -> None:
    assert d.per_visitor_cents(total, visitors) == expected


def test_sample_warnings() -> None:
    assert d.sample_warnings(5000, 300) == []
    assert d.sample_warnings(50, 300) == ["fewer than 100 visitors"]
    assert d.sample_warnings(5000, 3) == ["fewer than 10 conversions"]
