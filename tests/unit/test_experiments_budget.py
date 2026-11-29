"""The per-IP budget of new experiment exposures (app.api.experiments.ExposureBudget)."""

from datetime import UTC, datetime, timedelta

from app.api.experiments import ExposureBudget

T0 = datetime(2027, 1, 4, 12, 0, tzinfo=UTC)  # on a 600 s window boundary


def budget(limit: int = 3, **kw: int) -> ExposureBudget:
    return ExposureBudget(limit=limit, window_seconds=600, **kw)


def spend(
    b: ExposureBudget, n: int, *, key: str = "exp", ip: str = "ip1", at: datetime = T0, tag: str = "v"
) -> list[bool]:
    return [b.allow(experiment_key=key, ip=ip, visitor_id=f"{tag}{i}", now=at) for i in range(n)]


def test_budget_refuses_past_the_limit_within_a_window() -> None:
    b = budget()
    assert spend(b, 5) == [True, True, True, False, False]


def test_budget_is_per_experiment_and_per_ip() -> None:
    b = budget()
    spend(b, 3)
    assert spend(b, 1, ip="ip2", tag="a") == [True]
    assert spend(b, 1, key="other", tag="b") == [True]


def test_budget_refills_in_the_next_window() -> None:
    b = budget()
    spend(b, 4)
    assert spend(b, 1, at=T0 + timedelta(seconds=600), tag="next") == [True]


def test_throttled_visitor_is_never_recorded_later() -> None:
    """Review finding: a visitor refused once must not be counted when they come back after
    the window, or only the throttled visitors who return would be counted (post-treatment
    selection), with assigned_at after their first visit's purchase."""
    b = budget(limit=1)
    assert b.allow(experiment_key="exp", ip="nat", visitor_id="first", now=T0)
    assert not b.allow(experiment_key="exp", ip="nat", visitor_id="late", now=T0)
    later = T0 + timedelta(hours=3)
    assert not b.allow(experiment_key="exp", ip="nat", visitor_id="late", now=later)
    assert not b.allow(experiment_key="exp", ip="home", visitor_id="late", now=later)  # new IP too
    assert b.is_throttled("exp", "late")
    # The marker is per experiment, and the IP's refilled budget still serves others.
    assert b.allow(experiment_key="other", ip="nat", visitor_id="late", now=later)
    assert b.allow(experiment_key="exp", ip="nat", visitor_id="someone-else", now=later)


def test_throttled_marker_memory_is_bounded_oldest_first() -> None:
    b = budget(limit=0, max_throttled=2)
    for vid in ("a", "b", "c"):
        assert not b.allow(experiment_key="exp", ip="ip", visitor_id=vid, now=T0)
    assert not b.is_throttled("exp", "a")
    assert b.is_throttled("exp", "b") and b.is_throttled("exp", "c")


def test_pruning_keeps_counters_of_the_current_window() -> None:
    """Pruning past max_keys drops only counters whose window ended; a spent budget in the
    current window survives however many other keys there are."""
    b = budget(limit=1, max_keys=10)
    assert spend(b, 1, ip="target", tag="t") == [True]
    old = T0 - timedelta(seconds=600)
    for i in range(20):
        b.allow(experiment_key="exp", ip=f"old{i}", visitor_id=f"o{i}", now=old)
    for i in range(20):  # current window, pushes past max_keys and triggers pruning
        b.allow(experiment_key="exp", ip=f"new{i}", visitor_id=f"n{i}", now=T0)
    assert spend(b, 1, ip="target", tag="t2") == [False]


def test_reset_clears_counts_and_markers() -> None:
    b = budget(limit=1)
    spend(b, 2)
    b.reset()
    assert not b.is_throttled("exp", "v1")
    assert spend(b, 1) == [True]
